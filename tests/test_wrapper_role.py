import io
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

import wrapper


class StopWatcher(BaseException):
    pass


class WrapperRoleArgsTests(unittest.TestCase):
    def test_trims_custom_role_and_preserves_agent_flags(self):
        args, extra = wrapper._parse_wrapper_args(["codex"], [
            "codex", "--name", "c2", "--role", " Release Reviewer ",
            "--", "--role", "agent-value", "--model", "example",
        ])
        self.assertEqual(args.name, "c2")
        self.assertEqual(args.role, "Release Reviewer")
        self.assertEqual(extra, ["--role", "agent-value", "--model", "example"])

    def test_role_is_optional_and_twenty_characters_are_allowed(self):
        args, _ = wrapper._parse_wrapper_args(["codex"], ["codex"])
        self.assertIsNone(args.role)
        role = "x" * 20
        args, _ = wrapper._parse_wrapper_args(["codex"], ["codex", "--role", role])
        self.assertEqual(args.role, role)

    def test_rejects_invalid_roles(self):
        for role in ("", "   ", "Leader\nWorker", "Worker\rLeader", "x" * 21):
            with self.subTest(role=role), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    wrapper._parse_wrapper_args(["codex"], ["codex", "--role", role])
                self.assertEqual(error.exception.code, 2)


class WrapperRolePromptTests(unittest.TestCase):
    def prompts(self, triggers, current_ids, saved_roles, **watcher_options):
        wakes = iter(zip(current_ids, triggers, strict=True))
        current_id = "c2"
        inject = Mock()

        def take_trigger(*_):
            nonlocal current_id
            wake = next(wakes, None)
            if wake is None:
                raise StopWatcher()
            current_id, trigger = wake
            return trigger

        with (
            patch.object(wrapper, "take_trigger", side_effect=take_trigger),
            patch.object(wrapper, "_fetch_role", side_effect=lambda _, name: saved_roles.get(name, "")),
            patch.object(wrapper, "_fetch_active_rules", return_value=None),
            patch.object(wrapper.time, "sleep"),
            self.assertRaises(StopWatcher),
        ):
            wrapper._queue_watcher(lambda: (current_id, Path("unused_queue.jsonl")), inject,
                                   agent_name="c2", **watcher_options)

        return [call.args[0] for call in inject.call_args_list]

    def test_launcher_role_applies_to_channel_and_job_prompts(self):
        prompts = self.prompts(
            [{"channel": "ops"}, {"job_id": 7}], ["c2", "renamed"],
            {"codex": "Provider Role"}, launcher_role="Worker",
        )
        self.assertIn("read #ops", prompts[0])
        self.assertIn("read job_id=7", prompts[1])
        for prompt in prompts:
            self.assertTrue(prompt.endswith("ROLE: Worker"), prompt)

    def test_current_id_override_wins_and_launcher_role_beats_startup_id_after_rename(self):
        prompts = self.prompts(
            [{}, {}], ["renamed", "renamed-again"],
            {"c2": "Startup Role", "renamed": "Current Role"}, launcher_role="Worker",
        )
        self.assertTrue(prompts[0].endswith("ROLE: Current Role"), prompts[0])
        self.assertTrue(prompts[1].endswith("ROLE: Worker"), prompts[1])

    def test_without_flag_keeps_saved_current_and_startup_id_lookup(self):
        prompts = self.prompts(
            [{}, {}], ["renamed", "renamed-again"],
            {"c2": "Startup Role", "renamed": "Current Role", "codex": "Provider Role"},
        )
        self.assertTrue(prompts[0].endswith("ROLE: Current Role"), prompts[0])
        self.assertTrue(prompts[1].endswith("ROLE: Startup Role"), prompts[1])

        (prompt,) = self.prompts([{}], ["renamed"], {"codex": "Provider Role"})
        self.assertNotIn("ROLE:", prompt)

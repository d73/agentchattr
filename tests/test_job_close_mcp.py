import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

import mcp_bridge as bridge
from config_loader import load_config
from job_lifecycle import ACTIVE, CLOSED, TODO, new_lifecycle, next_lifecycle
from jobs import JobStore, job_leader_approval_status
from registry import RuntimeRegistry


class JobCloseMcpTests(unittest.TestCase):
    def setUp(self):
        workspace = Path(__file__).resolve().parents[2]
        temp = workspace if workspace.name.casefold() == "temp" else workspace / "Temp"
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=temp)))
        self.path = self.root / "jobs.json"
        self.jobs = JobStore(self.path)
        self.registry = RuntimeRegistry(data_dir=str(self.root))
        self.registry.seed({"codex": {}})
        self.leader = self.registry.register("codex", requested_name="leader")
        self.other = self.registry.register("codex", requested_name="other")
        self.worker = self.registry.register("codex", requested_name="worker")
        self.identities = [self.leader["identity_id"], self.other["identity_id"]]
        self.config = {"job_leaders": {"identity_ids": self.identities}}
        for name, value in {"jobs": self.jobs, "registry": self.registry, "config": self.config,
                            "room_settings": {"channels": ["general", "dev"]}}.items():
            self.enterContext(patch.object(bridge, name, value))
        self.enterContext(patch.object(bridge, "_touch_presence"))
        self.events = Mock()
        self.jobs.on_change(self.events)

    @staticmethod
    def context(agent):
        ctx = Mock()
        ctx.request_context.request.headers = {"authorization": f"Bearer {agent['token']}"}
        return ctx

    def assign(self):
        return self.jobs.assign(None, channel="dev", title="Fixture", instructions="Do the work.",
                                assigned_by=self.leader["name"], assigned_by_identity_id=self.leader["identity_id"],
                                assignee_name=self.worker["name"], assignee_identity_id=self.worker["identity_id"])

    def start(self, job=None):
        job = job or self.assign()
        return self.jobs.accept(job["id"], job["assignment"]["assignment_id"],
                                assignee_identity_id=self.worker["identity_id"], channel=job["channel"])

    def close(self, job, agent=None, **kwargs):
        return bridge.job_close(job["id"], job["lifecycle"]["version"],
                                ctx=self.context(agent or self.leader), **kwargs)

    def waiting(self, job, agent, value):
        return bridge.job_set_waiting_on(job["id"], value, ctx=self.context(agent))

    def test_close_commits_lifecycle_note_and_waiting_history_once(self):
        job = self.start()
        self.waiting(job, self.worker, "Derek")
        self.events.reset_mock()
        result = json.loads(self.close(job, note="  Verified.  "))
        self.assertEqual(result, {"job_id": job["id"], "job_uid": job["uid"], "status": CLOSED,
                                  "close_outcome": "completed", "closed_by": "leader", "waiting_on": None})
        stored = JobStore(self.path).get(job["id"])
        self.assertIsNone(stored["waiting_on"])
        self.assertEqual(len(stored["lifecycle_events"]), len(job["lifecycle_events"]) + 1)
        audit = stored["lifecycle_events"][-1]
        op_id = f"close:{job['uid']}:{job['lifecycle']['version']}"
        self.assertEqual((audit["event"], audit["actor_kind"], audit["actor"], audit["actor_name"],
                          audit["operation_id"], audit["reason"]),
                         ("complete", "assigning_agent", self.leader["identity_id"], "leader", op_id, "Verified."))
        self.assertEqual(len(stored["messages"]), len(job["messages"]) + 1)
        note = stored["messages"][-1]
        self.assertEqual((note["uid"], note["sender"], note["sender_identity"], note["text"]),
                         (f"close:{op_id}", "leader", self.leader["identity_id"],
                          "Closed as completed by leader. Verified."))
        clear = stored["waiting_on_events"][-1]
        self.assertEqual((clear["actor_identity_id"], clear["actor_role"], clear["old"], clear["new"]),
                         (self.leader["identity_id"], "assigning_leader", "Derek", None))
        self.assertEqual([call.args[0] for call in self.events.call_args_list], ["update", "message"])

    def test_close_denies_unauthorized_identities_and_fail_closed_config(self):
        job = self.start()
        with patch.object(bridge, "_roles", {self.worker["name"]: "leader"}):
            self.assertIn("job_leaders.identity_ids", self.close(job, self.worker))
            self.assertIn("job_leaders.identity_ids", self.close(job, self.worker, channel="general"))
        for config in ({}, {"job_leaders": {}}, {"job_leaders": {"identity_ids": []}},
                       {"job_leaders": {"identity_ids": [self.other["identity_id"]]}},
                       {"job_leaders": {"identity_ids": self.leader["identity_id"]}}):
            with self.subTest(config=config), patch.object(bridge, "config", config):
                self.assertIn("job_leaders.identity_ids", self.close(job))
                self.assertIn("job_leaders.identity_ids", self.waiting(job, self.leader, "Derek"))
                self.assertIsNone(json.loads(self.waiting(job, self.worker, None))["waiting_on"])
        self.assertEqual(self.jobs.get(job["id"]), job)

    def test_close_denies_manual_todo_pending_and_wrong_channel(self):
        pending = self.assign()
        self.assertIn("without a pending assignment", self.close(pending))
        declined = self.jobs.decline(pending["id"], pending["assignment"]["assignment_id"],
                                     assignee_identity_id=self.worker["identity_id"], channel="dev")
        self.assertIn("Only Active Jobs", self.close(declined))
        manual = self.jobs.create("Manual", "job", "dev", "derek")
        self.assertIn("Only Active Jobs", self.close(manual))
        active = self.start()
        self.assertIn("not found in this channel", self.close(active, channel="general"))

    def test_pending_assignment_blocks_even_if_an_existing_job_is_active(self):
        active = self.start()
        stored = next(job for job in self.jobs._jobs if job["id"] == active["id"])
        stored["assignment"]["state"] = "pending"
        self.assertIn("without a pending assignment", self.close(active, self.other))
        self.assertEqual(self.jobs.get(active["id"])["lifecycle"]["core_id"], ACTIVE)

    def test_close_by_other_leader_uses_actual_audit_actor_and_is_idempotent(self):
        job = self.start()
        self.waiting(job, self.worker, "Derek")
        self.assertIn("ask leader", self.waiting(job, self.other, "leader"))
        self.assertIn("not found in this channel", self.close(job, self.other, channel="general"))
        first = self.close(job, self.other, channel="dev", note="Verified.")
        self.assertEqual(json.loads(first)["closed_by"], "other")

        restored = JobStore(self.path)
        with patch.object(bridge, "jobs", restored), patch.object(restored, "_save") as save:
            self.assertEqual(self.close(job, self.other, note="Retry."), first)
            self.assertEqual(self.close(job), "Error: already closed")
        save.assert_not_called()
        stored = restored.get(job["id"])
        self.assertEqual(stored["assignment"]["assigned_by_identity_id"], self.leader["identity_id"])
        self.assertEqual(len(stored["messages"]), len(job["messages"]) + 1)
        self.assertEqual(stored["messages"][-1]["text"], "Closed as completed by other. Verified.")
        self.assertEqual(stored["messages"][-1]["sender_identity"], self.other["identity_id"])
        audit = stored["lifecycle_events"][-1]
        self.assertEqual((audit["actor_kind"], audit["actor"], audit["actor_name"]),
                         ("job_leader", self.other["identity_id"], "other"))
        clear = stored["waiting_on_events"][-1]
        self.assertEqual((clear["actor_role"], clear["actor_identity_id"], clear["actor_name"],
                          clear["old"], clear["new"]),
                         ("job_leader", self.other["identity_id"], "other", "Derek", None))
        self.assertIsNone(stored["waiting_on"])

    def test_close_browser_created_active_job_validates_version_and_clears_waiting_on(self):
        manual = self.jobs.create("Manual", "job", "dev", "Derek")
        active = self.jobs.update_status(manual["id"], ACTIVE)
        self.jobs.update_waiting_on(active["id"], "Derek")
        self.assertIn("ask Derek", self.waiting(active, self.other, "leader"))
        result = bridge.job_close(active["id"], active["lifecycle"]["version"] - 1,
                                  ctx=self.context(self.other))
        self.assertIn("Job changed since version", result)
        self.assertEqual(self.jobs.get(active["id"])["waiting_on"], "Derek")

        self.assertEqual(json.loads(self.close(active, self.other))["status"], CLOSED)
        stored = JobStore(self.path).get(active["id"])
        self.assertIsNone(stored.get("assignment"))
        self.assertIsNone(stored["waiting_on"])
        self.assertEqual(stored["lifecycle_events"][-1]["actor_kind"], "job_leader")

    def test_close_denies_missing_and_inactive_registration(self):
        active = self.start()
        arguments = (active["id"], active["lifecycle"]["version"])
        self.assertIn("authenticated", bridge.job_close(*arguments))
        pending = dict(self.leader, state="pending")
        with patch.object(self.registry, "resolve_token", return_value=pending):
            self.assertIn("authenticated", self.close(active))
        self.registry.deregister(self.leader["name"])
        self.assertIn("authenticated", self.close(active))

    def test_effective_approvals_follow_restart_reconnect_and_supersession(self):
        leader_id, other_id = self.identities
        job = self.start()
        registry = RuntimeRegistry(self.root)
        registry.seed({"codex": {}})
        with patch.object(bridge, "registry", registry):
            self.assertEqual(job_leader_approval_status(self.config, registry),
                             (set(), {leader_id, other_id}, set()))
            self.assertIsNone(registry.resolve_token("unknown"))
            self.assertEqual(registry.resolve_token(self.leader["token"])["identity_id"], leader_id)
            self.assertEqual(job_leader_approval_status(self.config, registry),
                             ({leader_id}, {other_id}, set()))
            self.assertEqual(json.loads(self.waiting(job, self.leader, "Derek"))["waiting_on"], "Derek")

            registry.deregister(self.leader["name"], reclaimable=True)
            self.assertEqual(job_leader_approval_status(self.config, registry),
                             (set(), {leader_id, other_id}, set()))
            replacement = registry.register("codex", requested_name=self.leader["name"])
            self.assertNotEqual(replacement["identity_id"], leader_id)
            self.assertEqual(job_leader_approval_status(self.config, registry),
                             (set(), {other_id}, {leader_id}))
            self.assertIn("authenticated", self.close(job))
            self.assertIn("authenticated", self.waiting(job, self.leader, None))

            self.assertIn("job_leaders.identity_ids", self.close(job, replacement))
            self.identities.append(replacement["identity_id"])
            self.assertIn("re-registered assigning identity", self.waiting(job, replacement, None))
            self.assertEqual(json.loads(self.close(job, replacement))["status"], CLOSED)
            self.assertEqual(self.jobs.get(job["id"])["lifecycle_events"][-1]["actor_kind"], "job_leader")

    def test_both_tools_recheck_registration_after_authentication(self):
        job = self.start()
        with patch.object(bridge, "_touch_presence",
                          side_effect=lambda name: self.registry.deregister(name, reclaimable=True)):
            self.assertIn("active registration", self.close(job))
            self.assertIn("active registration", self.waiting(job, self.leader, "Derek"))
        self.assertEqual(self.jobs.get(job["id"]), job)
        self.assertEqual(json.loads(self.waiting(job, self.worker, "Derek"))["waiting_on"], "Derek")

    def test_registry_recovery_preserves_local_approvals_and_denies_retired_credentials(self):
        job = self.start()
        path = self.root / "registry.json"
        damaged = b'{"instances":'
        path.write_bytes(damaged)
        (self.root / "config.toml").write_text("", encoding="utf-8")
        local = self.root / "config.local.toml"
        local.write_text(f'[operator]\nidentity = "local-operator"\n[job_leaders]\n'
                         f'identity_ids = ["{self.leader["identity_id"]}"]\n', encoding="utf-8")
        config_before = local.read_bytes()
        with self.assertLogs("atomic_io", "WARNING"):
            registry = RuntimeRegistry(self.root)
        recovered_config = load_config(self.root)
        self.assertEqual(recovered_config["operator"]["identity"], "local-operator")
        self.assertEqual(local.read_bytes(), config_before)
        backup, = path.parent.glob("registry.json.corrupt-*")
        self.assertEqual(backup.read_bytes(), damaged)
        self.assertEqual(job_leader_approval_status(recovered_config, registry),
                         (set(), set(), {self.leader["identity_id"]}))
        with patch.object(bridge, "config", recovered_config), patch.object(bridge, "registry", registry):
            self.assertIn("authenticated", self.close(job))
            self.assertIn("authenticated", self.waiting(job, self.leader, "Derek"))
        self.assertEqual(self.jobs.get(job["id"]), job)

    def test_reassignment_retains_the_original_assigning_leader(self):
        pending = self.assign()
        self.jobs.assign(pending["id"], channel="dev", instructions="Reassigned work.",
                         assigned_by=self.leader["name"], assigned_by_identity_id=self.leader["identity_id"],
                         assignee_name=self.other["name"], assignee_identity_id=self.other["identity_id"])
        assignment = self.jobs.get(pending["id"])["assignment"]
        job = self.jobs.accept(pending["id"], assignment["assignment_id"],
                               assignee_identity_id=self.other["identity_id"], channel="dev")
        self.assertEqual(job["assignment"]["assigned_by_identity_id"], self.leader["identity_id"])
        self.assertEqual(json.loads(self.close(job))["status"], CLOSED)

    def test_close_retry_after_restart_returns_same_result_without_write_or_events(self):
        job = self.start()
        first = self.close(job, note="Original note.")
        restored = JobStore(self.path)
        restored.on_change(self.events)
        self.events.reset_mock()
        with patch.object(bridge, "jobs", restored), patch.object(restored, "_save") as save:
            self.assertEqual(self.close(job, note="Different retry note."), first)
        save.assert_not_called()
        self.events.assert_not_called()
        self.assertEqual(restored.get(job["id"])["messages"][-1]["text"],
                         "Closed as completed by leader. Original note.")

    def test_reopen_after_agent_close_rejects_delayed_retry(self):
        job = self.start()
        self.close(job)
        closed = self.jobs.get(job["id"])
        scope = {"expected_uid": closed["uid"], "expected_version": closed["lifecycle"]["version"]}
        request = self.jobs.request_reopen(job["id"], requester="Derek", reason="Follow-up", **scope)["request"]
        reopened = self.jobs.decide_reopen(job["id"], request["id"], actor="Derek", role="owner",
                                           decision="approve", **scope)["job"]
        self.assertEqual(reopened["lifecycle"]["core_id"], ACTIVE)
        self.assertIn(f"Job changed since version {job['lifecycle']['version']}", self.close(job))
        self.assertEqual(self.jobs.get(job["id"]), reopened)

    def test_concurrent_closes_persist_one_record(self):
        job = self.start()
        start = Barrier(2, timeout=5)
        self.events.reset_mock()

        def close():
            start.wait()
            return self.close(job)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(close), pool.submit(close)
            self.assertEqual(first.result(), second.result())
        stored = self.jobs.get(job["id"])
        self.assertEqual(len(stored["lifecycle_events"]), len(job["lifecycle_events"]) + 1)
        self.assertEqual(len(stored["messages"]), len(job["messages"]) + 1)
        self.assertEqual(self.events.call_count, 2)

    def test_human_close_cannot_be_replayed_as_agent_close(self):
        job = self.start()
        closed = self.jobs.transition_job(job["id"], "complete", actor="Derek", actor_kind="human",
                                          expected_uid=job["uid"], expected_version=job["lifecycle"]["version"],
                                          operation_id="browser-complete")
        self.assertEqual(self.close(job), "Error: already closed")
        self.assertEqual(self.jobs.get(job["id"]), closed)

    def test_save_failure_rolls_back_close_and_retry_succeeds(self):
        job = self.start()
        self.waiting(job, self.worker, "Derek")
        before = self.jobs.get(job["id"])
        self.events.reset_mock()
        with patch.object(self.jobs, "_save", side_effect=OSError("fixture")), self.assertLogs("mcp_bridge", "ERROR"):
            self.assertIn("could not be saved", self.close(job, self.other))
        self.assertEqual(self.jobs.get(job["id"]), before)
        self.assertEqual(JobStore(self.path).get(job["id"]), before)
        self.events.assert_not_called()
        self.assertEqual(json.loads(self.close(job, self.other))["status"], CLOSED)

    def test_waiting_on_active_assignee_and_leader_with_no_op_and_history(self):
        pending = self.assign()
        for agent in (self.worker, self.leader):
            self.assertIn("Active Job", self.waiting(pending, agent, "Derek"))
        job = self.start(pending)
        self.assertEqual(json.loads(self.waiting(job, self.worker, " derek "))["waiting_on"], "Derek")
        self.assertEqual(json.loads(self.waiting(job, self.leader, "Other"))["waiting_on"], "other")
        self.events.reset_mock()
        with patch.object(self.jobs, "_save") as save:
            self.assertEqual(json.loads(self.waiting(job, self.leader, "OTHER"))["waiting_on"], "other")
        save.assert_not_called()
        self.events.assert_not_called()
        self.assertIsNone(json.loads(self.waiting(job, self.worker, None))["waiting_on"])
        self.assertEqual(json.loads(self.waiting(job, self.worker, "leader"))["waiting_on"], "leader")
        self.assertIsNone(json.loads(self.waiting(job, self.leader, None))["waiting_on"])
        history = self.jobs.get(job["id"])["waiting_on_events"]
        self.assertEqual([(row["actor_role"], row["actor_name"], row["old"], row["new"]) for row in history],
                         [("assignee", "worker", None, "Derek"), ("assigning_leader", "leader", "Derek", "other"),
                          ("assignee", "worker", "other", None), ("assignee", "worker", None, "leader"),
                          ("assigning_leader", "leader", "leader", None)])
        self.assertEqual(history, JobStore(self.path).get(job["id"])["waiting_on_events"])
        self.close(job)
        for agent in (self.worker, self.leader):
            self.assertIn("Active Job", self.waiting(job, agent, "Derek"))

    def test_waiting_on_denies_role_and_display_name_spoofing(self):
        job = self.start()
        with patch.object(bridge, "_roles", {"other": "leader"}):
            self.assertIn("ask leader", self.waiting(job, self.other, "Derek"))
        for original in (self.leader, self.worker):
            self.registry.deregister(original["name"])
            new = self.registry.register("codex", requested_name=original["name"])
            self.assertNotEqual(new["identity_id"], original["identity_id"])
            self.identities.append(new["identity_id"])
            error = "re-registered assigning identity" if original is self.leader else "ask leader"
            self.assertIn(error, self.waiting(job, new, "Derek"))
        self.assertEqual(self.jobs.get(job["id"]), job)

    def test_leader_only_performs_complete_through_dedicated_store_path(self):
        job = self.start()
        for actor_kind in ("assigning_agent", "job_leader"):
            for state in (TODO, ACTIVE, CLOSED):
                for event in ("start", "return_to_backlog", "set_flags", "cancel", "reopen"):
                    with self.subTest(state=state, event=event, actor_kind=actor_kind):
                        self.assertIsNone(next_lifecycle(new_lifecycle(state), event, actor_kind,
                                                         flags=[], reason="test", approved_reopen=True))
            self.assertIsNone(self.jobs.transition_job(
                job["id"], "complete", actor=self.leader["identity_id"], actor_kind=actor_kind,
                expected_uid=job["uid"], expected_version=job["lifecycle"]["version"], operation_id="spoof",
            ))

    def test_leader_config_is_local_only(self):
        (self.root / "config.toml").write_text('[job_leaders]\nidentity_ids = ["bundled"]\n', encoding="utf-8")
        self.assertNotIn("job_leaders", load_config(self.root))
        (self.root / "config.local.toml").write_text('[job_leaders]\nidentity_ids = ["local"]\n', encoding="utf-8")
        self.assertEqual(load_config(self.root)["job_leaders"]["identity_ids"], ["local"])


class JobCloseToolRegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_both_transports_register_close_with_required_version_and_no_identity_fields(self):
        for server in (bridge.mcp_http, bridge.mcp_sse):
            tools = {tool.name: tool.inputSchema for tool in await server.list_tools()}
            self.assertEqual(set(tools["job_close"]["required"]), {"job_id", "expected_version"})
            self.assertEqual(set(tools["job_close"]["properties"]), {"job_id", "expected_version", "note", "channel"})
            self.assertEqual(set(tools["job_set_waiting_on"]["properties"]), {"job_id", "waiting_on"})

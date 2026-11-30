"""Regression tests for manual Job proposal acceptance and source linking."""
import asyncio
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier
from unittest.mock import AsyncMock, Mock, patch

import app
import archive
import mcp_bridge
from jobs import JobStore
from registry import RuntimeRegistry
from router import Router
from store import MessageStore


class BrowserRequest:
    def __init__(self, payload, headers=None):
        self.payload = payload
        self.headers = headers or {}

    async def json(self):
        return self.payload


class JobProposalAcceptanceTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.stack = stack
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.job_path = root / "jobs.json"
        self.msg_path = root / "messages.jsonl"
        self.jobs = JobStore(str(self.job_path))
        self.messages = MessageStore(str(self.msg_path))
        self.registry = RuntimeRegistry(str(root))
        self.registry.seed({"codex": {}})
        self.writer = self.registry.register("codex", requested_name="writer")
        self.settings = {"channels": ["general", "tools", "notes"], "username": "Derek"}
        stack.enter_context(patch.multiple(app, jobs=self.jobs, store=self.messages,
                                           registry=self.registry, room_settings=self.settings,
                                           _broadcast=AsyncMock()))
        stack.enter_context(patch.multiple(mcp_bridge, store=self.messages, registry=self.registry,
                                           _touch_presence=Mock()))

    def message(self, text="Keep the selected row visible.", channel="tools", **fields):
        return self.messages.add("Derek", text, channel=channel, sender_kind="human", **fields)

    def proposal(self, source):
        result = mcp_bridge.chat_propose_job("visitor", "Keep row visible", channel=source["channel"],
                                             source_msg_id=source["id"])
        self.assertIn("Proposed job", result)
        return self.messages.get_recent(1)[0]

    def accept(self, proposal):
        return asyncio.run(app.create_job(BrowserRequest({
            "title": "Keep row visible", "channel": proposal["channel"], "anchor_msg_id": proposal["id"],
        })))

    def test_manual_conversion_passes_the_original_source_to_its_writer(self):
        source = self.message()
        agents = Mock()
        agents.trigger = AsyncMock()
        with patch.object(app, "agents", agents):
            response = asyncio.run(app.trigger_agent_silent(BrowserRequest({
                "agent": "writer", "channel": source["channel"], "message": "Draft this",
                "source_msg_id": source["id"],
            })))
        self.assertTrue(response["ok"])
        self.assertIn(f"source_msg_id={source['id']}", agents.trigger.await_args.kwargs["prompt"])
        error = mcp_bridge.chat_propose_job("visitor", "Wrong channel", channel="notes",
                                            source_msg_id=source["id"])
        self.assertIn("does not exist in this channel", error)

    def test_proposal_acceptance_assigns_the_verified_writer_after_rename(self):
        source = self.message()
        proposal = self.messages.add(
            "former-name", "Job proposal", msg_type="job_proposal", channel=source["channel"],
            metadata={"status": "pending", "source_msg_id": source["id"]},
            sender_kind="agent", sender_identity=self.writer["identity_id"], sender_base="codex",
        )
        self.registry.register("codex", requested_name="former-name")
        job = self.accept(proposal)
        self.assertEqual(job["lifecycle"]["managed_by"], "manual")
        self.assertEqual(job["assignee"], "writer")
        self.assertEqual(job["proposal_author_identity"], self.writer["identity_id"])

    def test_legacy_explicit_source_is_recovered_without_changing_its_proposal_link(self):
        source = self.message()
        proposal = self.proposal(source)
        legacy = self.jobs.create("Existing", "job", "tools", "Derek",
                                  anchor_msg_id=proposal["id"], from_proposal=True)
        found = self.accept(proposal)
        self.assertEqual(found["uid"], legacy["uid"])
        self.assertEqual(found["anchor_msg_id"], proposal["id"])
        restored = JobStore(str(self.job_path))
        self.assertEqual(restored.get_for_source(source["id"])["uid"], legacy["uid"])

    def test_archive_remaps_the_source_of_an_accepted_proposal(self):
        source = self.message()
        proposal = self.proposal(source)
        original = self.accept(proposal)

        with tempfile.TemporaryDirectory() as directory:
            dest_root = Path(directory)
            dest_messages = MessageStore(str(dest_root / "messages.jsonl"))
            dest_jobs = JobStore(str(dest_root / "jobs.json"))
            dest_messages.add("Derek", "Existing message", channel="tools")
            report = archive.import_archive(
                archive.build_export(self.messages, self.jobs, None, None),
                dest_messages, dest_jobs, None, None, ["general", "tools", "notes"],
            )
            self.assertTrue(report["ok"])
            imported = {message["uid"]: message for message in dest_messages.get_recent()}
            imported_source = imported[source["uid"]]
            self.assertNotEqual(imported_source["id"], source["id"])
            job = dest_jobs.get_for_source(imported_source["id"])
            self.assertEqual(job["uid"], original["uid"])
            self.assertEqual(job["lifecycle"]["managed_by"], "manual")
            self.assertEqual(job["anchor_msg_id"], imported[proposal["uid"]]["id"])
            self.assertEqual(imported[proposal["uid"]]["metadata"]["job_id"], job["id"])
            self.assertEqual(imported[proposal["uid"]]["metadata"]["source_msg_id"], imported_source["id"])

    def test_repeated_acceptance_returns_the_closed_job(self):
        source = self.message()
        proposal = self.proposal(source)
        created = self.accept(proposal)
        closed = self.jobs.update_status(created["id"], "done")
        self.assertIsNotNone(closed)
        with patch.object(app, "jobs", JobStore(str(self.job_path))):
            repeated = self.accept(proposal)
        self.assertEqual(repeated["uid"], closed["uid"])
        self.assertEqual(repeated["lifecycle"], closed["lifecycle"])
        self.assertEqual(repeated["assignee"], closed["assignee"])
        self.assertEqual(sum(row["type"] == "job_created" for row in self.messages.get_recent()), 1)

    def test_concurrent_creates_commit_only_one_job_for_a_source(self):
        source = self.message()
        start = Barrier(2)

        def create(title):
            start.wait(timeout=5)
            return self.jobs.create(title, "job", "tools", "Derek", source_msg_id=source["id"])

        with ThreadPoolExecutor(max_workers=2) as worker:
            first, second = worker.map(create, ("First", "Second"))
        self.assertEqual(first["uid"], second["uid"])
        self.assertEqual(len(JobStore(str(self.job_path)).list_all()), 1)

    def test_manual_job_mentions_keep_the_job_context_over_http_and_mcp(self):
        reviewer = self.registry.register("codex", requested_name="reviewer")
        job = self.jobs.create("Review", "job", "tools", "Derek", assignee=self.writer["name"], status="open")
        router = Router([reviewer["name"]])
        agents = Mock()
        agents.trigger = AsyncMock()
        with (
            patch.multiple(app, router=router, agents=agents),
            patch.multiple(mcp_bridge, jobs=self.jobs, router=router, agents=agents),
        ):
            response = asyncio.run(app.post_job_message(job["id"], BrowserRequest({
                "sender": "Derek", "text": "@reviewer HTTP check",
            })))
            self.assertEqual(response["text"], "@reviewer HTTP check")
            agents.trigger.assert_awaited_once_with(
                "reviewer", message="Derek: @reviewer HTTP check", channel="tools", job_id=job["id"],
            )

            ctx = Mock()
            ctx.request_context.request.headers = {"authorization": f"Bearer {self.writer['token']}"}
            options = {"job_id": job["id"], "job_uid": job["uid"], "ctx": ctx}
            rejected = mcp_bridge.chat_send("writer", "@reviewer Wrong scope", job_channel="notes", **options)
            self.assertIn("outside this sender's scope", rejected)
            agents.trigger_sync.assert_not_called()

            sent = mcp_bridge.chat_send("writer", "@reviewer MCP check", job_channel="tools", **options)
            self.assertTrue(sent.startswith("Sent to job"), sent)
            agents.trigger_sync.assert_called_once_with(
                "reviewer", message="writer: @reviewer MCP check", channel="tools", job_id=job["id"],
            )


if __name__ == "__main__":
    unittest.main()

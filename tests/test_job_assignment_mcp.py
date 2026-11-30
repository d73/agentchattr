import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import mcp_bridge as bridge
from agents import AgentTrigger, take_trigger
from jobs import JobStore
from registry import RuntimeRegistry


class JobAssignmentMcpTests(unittest.TestCase):
    def setUp(self):
        workspace = Path(__file__).resolve().parents[2]
        temp = workspace if workspace.name.casefold() == "temp" else workspace / "Temp"
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory(dir=temp)))
        self.registry = RuntimeRegistry(data_dir=str(self.data))
        self.registry.seed({"codex": {}})
        self.leader = self.registry.register("codex", requested_name="leader")
        self.worker = self.registry.register("codex", requested_name="worker")
        self.other = self.registry.register("codex", requested_name="other")
        self.path = self.data / "jobs.json"
        self.jobs = JobStore(str(self.path))
        self.agents = AgentTrigger(self.registry, str(self.data))
        for name, value in {
            "registry": self.registry, "jobs": self.jobs, "agents": self.agents,
            "room_settings": {"channels": ["general", "dev"]},
            "_presence": {}, "_activity": {}, "_activity_ts": {}, "_needs_input_ts": {},
            "_last_read_job_id": {}, "_last_read_channel": {},
        }.items():
            self.enterContext(patch.object(bridge, name, value))

    def context(self, agent):
        ctx = Mock()
        ctx.request_context.request.headers = {"authorization": f"Bearer {agent['token']}"}
        return ctx

    def assign(self, actor=None, **scope):
        return json.loads(bridge.job_assign(
            self.worker["name"], "Run the fixture.", ctx=self.context(actor or self.leader), **scope,
        ))

    def take_wake(self, agent):
        return take_trigger(self.data / f"{agent['name']}_queue.jsonl", agent["identity_id"])

    def test_authenticated_agents_create_regardless_of_role_and_reused_name_grants_no_access(self):
        with patch.object(bridge, "_roles", {"leader": "leader", "other": "worker"}):
            self.assertEqual(("leader", "worker"), (bridge.get_role("leader"), bridge.get_role("other")))
            self.assertIn("authenticated", bridge.job_assign("worker", "Work", title="Unverified"))
            first = self.assign(title="Leader created")
            second = self.assign(self.other, title="Worker created")
        self.assertNotEqual(first["job_id"], second["job_id"])
        self.assertTrue(bridge.job_assign(
            "other", "Other agent's Job", job_id=first["job_id"], ctx=self.context(self.other),
        ).startswith("Error"))
        self.registry.deregister("leader")
        replacement = self.registry.register("codex", requested_name="leader")
        self.assertTrue(bridge.job_assign(
            "other", "Reused creator name", job_id=first["job_id"], ctx=self.context(replacement),
        ).startswith("Error"))
        self.registry.deregister("worker")
        replacement = self.registry.register("codex", requested_name="worker")
        self.assertTrue(bridge.job_accept(first["job_id"], first["assignment_id"],
                                          ctx=self.context(replacement)).startswith("Error"))
        self.assertEqual(first["assignment_id"], self.jobs.get(first["job_id"])["assignment"]["assignment_id"])

    def test_bound_invitation_and_retry_after_committed_acceptance(self):
        worker_ctx = self.context(self.worker)
        bridge._touch_presence("worker")
        invited = self.assign(title="Example", channel="dev")
        job_id, assignment_id = invited["job_id"], invited["assignment_id"]
        self.assertEqual("core.todo", invited["status"])
        self.assertEqual("pending", invited["state"])
        wake = self.take_wake(self.worker)
        self.assertEqual((job_id, "dev"), (wake["job_id"], wake["channel"]))
        self.assertIsNone(self.take_wake(self.other))
        header = json.loads(bridge.chat_read(job_id=job_id, ctx=worker_ctx))[0]
        self.assertEqual({"state": "pending", "assignment_id": assignment_id}, header["assignment"])
        self.assertEqual(1, len(json.loads(bridge.chat_read(job_id=job_id, ctx=self.context(self.other)))))
        self.assertTrue(bridge.job_accept(job_id, assignment_id, ctx=self.context(self.other)).startswith("Error"))
        self.assertTrue(bridge.job_accept(job_id, assignment_id, channel="general", ctx=worker_ctx).startswith("Error"))

        committed = bridge.job_accept(job_id, assignment_id, ctx=worker_ctx)
        reloaded = JobStore(str(self.path))
        with patch.object(bridge, "jobs", reloaded):
            retried = bridge.job_accept(job_id, assignment_id, ctx=worker_ctx)
        self.assertEqual(committed, retried)
        accepted = json.loads(retried)
        self.assertEqual("core.active", accepted["status"])
        self.assertEqual("accepted", accepted["state"])
        self.assertEqual("Run the fixture.", accepted["instructions"])
        stored = reloaded.get_messages(job_id)
        self.assertEqual([assignment_id, accepted["dispatch_id"]], [message["uid"] for message in stored])
        self.assertEqual(self.worker["identity_id"], stored[-1]["recipient_identity"])
        self.assertIsNone(self.take_wake(self.worker))

    def test_decline_preserves_todo_and_stale_assignment_is_rejected(self):
        pending = self.assign(title="Example", channel="dev")
        job_id = pending["job_id"]
        worker_ctx = self.context(self.worker)
        decline = json.loads(bridge.job_decline(job_id, pending["assignment_id"], "Busy", ctx=worker_ctx))
        self.assertEqual("core.todo", decline["status"])
        self.assertEqual("declined", decline["state"])
        replacement = self.assign(job_id=job_id)
        self.assertNotEqual(pending["assignment_id"], replacement["assignment_id"])
        self.assertTrue(bridge.job_accept(job_id, pending["assignment_id"], ctx=worker_ctx).startswith("Error"))

    def test_assignment_spec_validation_preserves_legacy_instruction_limits(self):
        leader_ctx = self.context(self.leader)
        for instructions, spec, error in (
            ("x" * 201, "Spec", "200 characters"),
            ("Summary", " \n\t", "nonblank"),
            ("x" * 1001, None, "1000 characters"),
        ):
            with self.subTest(error=error):
                result = bridge.job_assign("worker", instructions, title="Invalid", ctx=leader_ctx, spec=spec)
                self.assertIn(error, result)
        self.assertEqual(self.jobs.list_all(), [])
        assigned = json.loads(bridge.job_assign("worker", "x" * 1000, title="Legacy", ctx=leader_ctx))
        job = self.jobs.get(assigned["job_id"])
        self.assertEqual(job["assignment"]["instructions"], "x" * 1000)
        self.assertEqual(len(job["messages"]), 1)

    def test_reassignment_dispatches_only_when_spec_changes(self):
        bridge._touch_presence("worker")
        assigned = self.assign(title="Original", spec="Original spec")
        job_id = assigned["job_id"]
        self.assertEqual(self.take_wake(self.worker)["job_id"], job_id)

        revised = self.assign(job_id=job_id, spec="Revised spec")
        self.assertNotEqual(assigned["assignment_id"], revised["assignment_id"])
        self.assertEqual(self.take_wake(self.worker)["job_id"], job_id)
        with patch.object(self.jobs, "_save") as save:
            self.assertEqual(self.assign(job_id=job_id, spec="Revised spec"), revised)
        save.assert_not_called()
        self.assertIsNone(self.take_wake(self.worker))

        thread = json.loads(bridge.chat_read(job_id=job_id, ctx=self.context(self.worker)))
        self.assertEqual(len(thread), 5)
        self.assertEqual(thread[0]["spec_message_id"], thread[3]["id"])
        self.assertEqual([thread[1]["text"], thread[3]["text"]], ["Original spec", "Revised spec"])
        self.assertIn(f"message #{thread[3]['id']}", thread[4]["text"])
        self.assertIn("Run the fixture.", thread[4]["text"])

    def test_failed_spec_writes_emit_no_events_or_wakes(self):
        bridge._touch_presence("worker")
        on_change = Mock()
        self.jobs.on_change(on_change)
        leader_ctx = self.context(self.leader)
        with (patch.object(self.jobs, "_save", side_effect=OSError("disk unavailable")),
              self.assertLogs("mcp_bridge", "ERROR")):
            result = bridge.job_assign("worker", "Summary", title="Failed", ctx=leader_ctx, spec="Full spec")
        self.assertIn("could not be saved", result)
        self.assertEqual(self.jobs.list_all(), [])
        self.assertFalse(self.path.exists())
        on_change.assert_not_called()
        self.assertIsNone(self.take_wake(self.worker))

        assigned = self.assign(title="Committed", spec="Original spec")
        self.assertEqual(self.take_wake(self.worker)["job_id"], assigned["job_id"])
        on_change.reset_mock()
        original = self.path.read_bytes()
        with (patch.object(self.jobs, "_save", side_effect=OSError("disk unavailable")),
              self.assertLogs("mcp_bridge", "ERROR")):
            result = bridge.job_assign("worker", "Summary", job_id=assigned["job_id"], ctx=leader_ctx, spec="Revised")
        self.assertIn("could not be saved", result)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.jobs.get(assigned["job_id"]), JobStore(self.path).get(assigned["job_id"]))
        on_change.assert_not_called()
        self.assertIsNone(self.take_wake(self.worker))

    def test_pending_invitation_survives_publish_failure_restart_and_reconnect(self):
        bridge._touch_presence("worker")
        with (patch.object(self.agents, "trigger_sync", side_effect=OSError("test write failure")),
              self.assertLogs("agents", "ERROR")):
            invited = self.assign(title="Deferred")
        self.assertIsNone(self.take_wake(self.worker))
        self.registry.deregister("worker", reclaimable=True)
        reloaded = JobStore(str(self.path))
        replay = AgentTrigger(self.registry, str(self.data))
        replay.dispatch_job_invitations(reloaded)
        self.assertIsNone(self.take_wake(self.worker))
        self.assertEqual(self.worker["identity_id"], self.registry.resolve_token(self.worker["token"])["identity_id"])
        with patch.object(bridge, "is_active", return_value=True):
            replay.dispatch_job_invitations(reloaded)
        self.assertIsNone(self.take_wake(self.worker))
        replay.dispatch_job_invitations(reloaded)
        self.assertEqual(invited["job_id"], self.take_wake(self.worker)["job_id"])
        replay.dispatch_job_invitations(reloaded)
        self.assertIsNone(self.take_wake(self.worker))

    def test_manual_job_changes_remove_actionable_invitation(self):
        for change in (lambda job_id: self.jobs.update_assignee(job_id, "other"),
                       lambda job_id: self.jobs.update_status(job_id, "done")):
            invited = self.assign(title="Manual change")
            job_id, assignment_id = invited["job_id"], invited["assignment_id"]
            change(job_id)
            worker_ctx = self.context(self.worker)
            thread = json.loads(bridge.chat_read(job_id=job_id, ctx=worker_ctx))
            self.assertNotIn("assignment", thread[0])
            self.assertTrue(bridge.job_accept(job_id, assignment_id, ctx=worker_ctx).startswith("Error"))
            self.assertTrue(bridge.job_decline(job_id, assignment_id, ctx=worker_ctx).startswith("Error"))


class JobAssignmentToolRegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_both_transports_register_tools_without_caller_fields(self):
        for server in (bridge.mcp_http, bridge.mcp_sse):
            tools = {tool.name: tool.inputSchema for tool in await server.list_tools()}
            for name in ("job_assign", "job_accept", "job_decline"):
                self.assertIn(name, tools)
                self.assertTrue({"sender", "ctx", "identity_id"}.isdisjoint(tools[name]["properties"]))
            self.assertIn("spec", tools["job_assign"]["properties"])
            self.assertNotIn("spec", tools["job_assign"]["required"])

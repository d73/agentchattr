"""Regression coverage for the message bindings behind conversation-first Orch."""

from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import app
import archive
import mcp_bridge
from jobs import JobStore
from orch_workflow import complete_orch_workflow, history, list_orch_workflow_actions, publish_orch_workflow
from orch_workflow import publish_orch_history_event
from orch_workflow import read_orch_workflow, record_reply, reply_metadata
from plugin_compat import _publish_orch_gate
from store import MessageStore


class OrchWorkflowTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.jobs = JobStore(self.root / "jobs.json")
        self.store = MessageStore(self.root / "messages.jsonl")
        self.job = self.create_job("tools")

    def create_job(self, channel):
        source = self.store.add("owner", "Please work on this", channel=channel, sender_kind="human")
        job = self.jobs.create("Workflow fixture", "job", channel, "owner", source_msg_id=source["id"],
                               managed_by="orch", proposal_writer="orch")
        # The configured coordinator can claim a fresh managed Job when it
        # publishes its first prompt. Attach is only a legacy transition.
        return job

    def transition(self, job, event):
        return self.jobs.transition_job(job["id"], event, actor="orch", actor_kind="orch",
                                        expected_uid=job["uid"], expected_version=job["lifecycle"]["version"],
                                        operation_id=f"{event}:{job['lifecycle']['version']}")

    def publish(self, job=None, **changes):
        if job is None:
            job = self.job
        payload = {"coordinator": "orch", "operation_id": "intake", "kind": "intake",
                   "revision": None, "parent_message_id": None, "text": "Please draft a brief", "recipient": "agy"}
        payload.update(changes)
        return publish_orch_workflow(self.jobs, self.store, job["uid"], **payload)

    def activate(self, job=None):
        return self.jobs.activate_orch_workflow((job or self.job)["uid"], coordinator="orch")

    def reply(self, channel, parent_id, text="Please keep the same scope", *, ask=False):
        metadata = reply_metadata(self.jobs, self.store, channel, parent_id)
        if ask:
            metadata["orch_workflow"]["requires_reply"] = True
        message = self.store.add("agy" if ask else "owner", text, channel=channel, reply_to=parent_id,
                                 sender_kind="agent" if ask else "human", metadata=metadata)
        record_reply(self.jobs, message)
        return message

    def read(self, job, prompt_id, coordinator="orch"):
        return read_orch_workflow(self.jobs, self.store, job["uid"], coordinator=coordinator, prompt_id=prompt_id)

    def status(self, coordinator="orch"):
        return list_orch_workflow_actions(self.jobs, self.store, coordinator=coordinator)

    def test_operation_replay_wrong_coordinator_parent_job_and_channel(self):
        neighbor = self.create_job("tools")
        other = self.create_job("elsewhere")
        self.activate()
        self.activate(neighbor)
        self.assertIsNone(self.publish(parent_message_id=neighbor["source_msg_id"]))
        self.assertIsNone(self.publish(parent_message_id=other["source_msg_id"]))
        prompt = self.publish()
        self.assertIsNone(self.publish(coordinator="other"))
        next_prompt = self.publish(neighbor)
        self.assertEqual(prompt, self.publish())
        with self.assertRaises(ValueError):
            self.publish(text="Changed replay")
        self.assertIsNone(self.read(self.job, prompt["prompt_id"], coordinator="other"))
        self.assertIsNone(self.read(neighbor, prompt["prompt_id"]))
        with self.assertRaises(ValueError):
            self.reply("elsewhere", prompt["prompt_id"])
        reply = self.reply("tools", prompt["prompt_id"])
        self.assertEqual([reply["id"]], [item["id"] for item in self.read(self.job, prompt["prompt_id"])["replies"]])
        self.assertEqual([], self.read(neighbor, next_prompt["prompt_id"])["replies"])
        self.assertEqual(self.job["source_msg_id"], self.store.get_by_id(prompt["prompt_id"])["reply_to"])

    def test_action_tracks_exact_question_and_survives_restart_rename_and_removed_message(self):
        self.activate()
        prompt_id = self.publish()["prompt_id"]
        self.assertEqual([], self.status())
        first = self.reply("tools", prompt_id, "Which checks?", ask=True)
        second = self.reply("tools", prompt_id, "Which branch?", ask=True)
        self.assertEqual([first["id"], second["id"]], [entry["message_id"] for entry in self.status()])
        self.reply("tools", second["id"])
        self.assertEqual([first["id"]], [entry["message_id"] for entry in self.status()])

        self.jobs.rename_channel("tools", "renamed")
        self.store.rename_channel("tools", "renamed")
        self.jobs = JobStore(self.root / "jobs.json")
        self.store = MessageStore(self.root / "messages.jsonl")
        self.assertEqual("renamed", self.status()[0]["channel"])
        self.assertEqual("renamed", self.publish()["channel"])
        self.assertTrue(self.jobs.get(self.job["id"])["orch_workflow_active"])

        self.store.delete([first["id"]])
        self.assertEqual([], self.status())
        payload = history(self.jobs, self.store, self.job["uid"])
        self.assertIsNone(payload["current_action_message_id"])
        self.assertIn(first["id"], [row["message_id"] for row in payload["entries"]])

    def test_preexisting_gate_stays_valid_after_activation_and_revise_clears_attention(self):
        self.job = self.transition(self.job, "submit_brief")
        first = _publish_orch_gate(self.jobs, self.store, self.job["uid"], coordinator="orch",
                                   gate="brief", revision=1, choices=["Approve", "Revise"],
                                   text="Review the brief", operation_id="brief:1")
        self.assertEqual([first["decision_id"]], [entry["message_id"] for entry in self.status()])
        self.assertFalse(history(self.jobs, self.store, self.job["uid"])["workflow_active"])
        self.assertIsNone(self.jobs.activate_orch_workflow(self.job["uid"], coordinator="unbound"))
        self.assertTrue(self.jobs.activate_orch_workflow(self.job["uid"], coordinator="OrCh")["workflow_active"])
        self.assertEqual("orch", self.jobs.get(self.job["id"])["orch_coordinator"])
        resolved = self.jobs.resolve_orch_gate(self.job["uid"], decision_id=first["decision_id"],
                                              gate="brief", revision=1, choice="Revise", actor="owner")
        self.assertEqual("Revise", resolved["choice"])
        self.assertEqual([], self.status())
        self.job = self.transition(self.job, "revise_brief")
        prompt = self.publish(kind="revise", revision=1, parent_message_id=first["decision_id"])
        self.assertEqual([], self.status())
        self.job = self.transition(self.job, "submit_brief")
        second = _publish_orch_gate(self.jobs, self.store, self.job["uid"], coordinator="orch",
                                    gate="brief", revision=2, choices=["Approve", "Revise"],
                                    text="Review the revised brief", operation_id="brief:2")
        self.assertEqual(prompt["prompt_id"], self.store.get_by_id(second["decision_id"])["reply_to"])
        late = self.reply("tools", prompt["prompt_id"], "Old revision question?", ask=True)
        self.assertTrue(late["metadata"]["orch_workflow"]["closed"])
        self.assertEqual([second["decision_id"]], [entry["message_id"] for entry in self.status()])

    def test_activation_changes_only_the_orch_browser_composer(self):
        manual = self.jobs.create("Manual", "job", "tools", "owner")
        web = FastAPI()
        web.add_api_route("/api/jobs/{job_id}/messages", app.post_job_message, methods=["POST"])
        with patch.multiple(app, app=web, jobs=self.jobs, store=self.store, session_token=None,
                            router=Mock(get_targets=Mock(return_value=[]))):
            app._install_security_middleware("browser-fixture", {})
            with TestClient(web, client=("127.0.0.1", 50000)) as client:
                token = {"X-Session-Token": "browser-fixture"}
                body = {"text": "A reply"}
                legacy = f"/api/jobs/{self.job['id']}/messages"
                self.assertEqual(200, client.post(legacy, headers=token, json=body).status_code)
                self.activate()
                self.assertEqual(409, client.post(legacy, headers=token, json=body).status_code)
                unrelated = f"/api/jobs/{manual['id']}/messages"
                self.assertEqual(200, client.post(unrelated, headers=token, json=body).status_code)

    def test_history_routes_authorize_and_resolve_exact_messages_and_intake_is_suppressed(self):
        other = self.create_job("elsewhere")
        self.activate()
        prompt_id = self.publish()["prompt_id"]
        reply = self.reply("tools", prompt_id, "@orch please keep the same scope")
        web = FastAPI()
        history_path = "/api/jobs/{job_uid}/orch-history"
        web.add_api_route(history_path, app.get_orch_history, methods=["GET"])
        web.add_api_route(history_path + "/{message_id}", app.get_orch_history_context, methods=["GET"])
        with patch.multiple(app, app=web, jobs=self.jobs, store=self.store, session_token=None):
            app._install_security_middleware("browser-fixture", {})
            app._offer_orch_intake(reply)
            self.assertEqual(reply["id"], self.store.last_id)
            with TestClient(web, client=("127.0.0.1", 50000)) as client:
                path = history_path.format(job_uid=self.job["uid"])
                self.assertEqual(403, client.get(path).status_code)
                token = {"X-Session-Token": "browser-fixture"}
                self.assertTrue(client.get(path, headers=token).json()["workflow_active"])
                result = client.get(f"{path}/{reply['id']}", headers=token).json()
                self.assertEqual(reply["id"], result["message"]["id"])
                wrong = history_path.format(job_uid=other["uid"])
                self.assertEqual(404, client.get(f"{wrong}/{reply['id']}", headers=token).status_code)
                self.store.delete([reply["id"]])
                self.assertEqual(404, client.get(f"{path}/{reply['id']}", headers=token).status_code)

    def test_event_link_scope_rename_and_legacy_projection(self):
        self.activate()
        uid = self.job["uid"]
        state = dict(v=1, kind="deadline_missed", revision=6, attempt="a" * 32,
                     operation_id="one", time=1795856180, reason_code="evidence_deadline")
        publish = lambda **changes: publish_orch_history_event(
            self.jobs, uid, coordinator="orch", payload={**state, **changes})
        event_id = publish()["event_id"]
        self.assertEqual(event_id, publish()["event_id"])
        with self.assertRaises(ValueError):
            publish(time=1795856190)
        with self.assertRaises(ValueError):
            publish(reason_code="raw worker evidence")
        with self.assertRaises(ValueError):
            publish(commit="a" * 40)
        self.assertIsNone(publish_orch_history_event(self.jobs, uid, coordinator="outsider", payload=state))
        prompt = self.publish(kind="blocker", operation_id="blocker", revision=6, event_id=event_id)
        notice = self.store.get_by_id(prompt["prompt_id"])["text"]
        self.assertIn(f"[View event](#job/{uid}/event/{event_id})", notice)
        unavailable = self.publish(operation_id="missing", event_id="orch:" + "0" * 32)
        self.assertNotIn("View event", self.store.get_by_id(unavailable["prompt_id"])["text"])

        neighbor = self.create_job("tools")
        self.activate(neighbor)
        self.jobs.rename_channel("tools", "renamed")
        self.store.rename_channel("tools", "renamed")
        records_path = self.root / "jobs.json"
        import json
        records = json.loads(records_path.read_text(encoding="utf-8"))
        records[0]["lifecycle_events"] = [
            {"event": "set_flags", "actor": "orch", "operation_id": "legacy:1", "flags": ["attention"],
             "time": 1795856100},
            {"event": "set_flags", "actor": "orch", "operation_id": "current:2", "time": 1795856120,
             "before": {"flags": ["attention"]}, "after": {"flags": ["paused"]}},
            {"event": "future_event", "time": 1795856130},
        ]
        records_path.write_text(json.dumps(records), encoding="utf-8")
        self.jobs = JobStore(records_path)
        self.store = MessageStore(self.root / "messages.jsonl")
        projected = history(self.jobs, self.store, uid)["entries"]
        self.assertEqual(1, sum(row["event_id"] == event_id for row in projected))
        flags = [row for row in projected if row["kind"] == "set_flags"]
        self.assertEqual(["attention"], flags[0]["flags"])
        self.assertNotIn("flags_removed", flags[0])
        self.assertEqual(["attention"], flags[1]["flags_removed"])
        self.assertEqual(["paused"], flags[1]["flags_added"])
        self.assertTrue(any(row["kind"] == "future_event" for row in projected))
        self.assertEqual("renamed", next(row for row in projected if row["event_id"] == event_id)["channel"])
        self.assertEqual("renamed", self.publish(kind="blocker", operation_id="blocker", revision=6,
                                                 event_id=event_id)["channel"])

        web = FastAPI()
        web.add_api_route("/api/jobs/{job_uid}/orch-events/{event_id}", app.get_orch_history_event, methods=["GET"])
        with patch.multiple(app, app=web, jobs=self.jobs, store=self.store, session_token=None):
            app._install_security_middleware("browser-fixture", {})
            with TestClient(web, client=("127.0.0.1", 50000)) as client:
                path = f"/api/jobs/{uid}/orch-events"
                headers = {"X-Session-Token": "browser-fixture"}
                self.assertEqual(403, client.get(f"{path}/{event_id}").status_code)
                self.assertEqual(event_id, client.get(f"{path}/{event_id}", headers=headers).json()["event_id"])
                self.assertIsNone(client.get(f"{path}/invalid", headers=headers).json()["event_id"])
                wrong_path = f"/api/jobs/{neighbor['uid']}/orch-events/{event_id}"
                self.assertIsNone(client.get(wrong_path, headers=headers).json()["event_id"])
                message_id = prompt["prompt_id"]
                self.assertEqual(message_id, client.get(f"{path}/message:{message_id}", headers=headers)
                                 .json()["message_id"])

    def test_browser_created_job_activation_is_an_atomic_coordinator_claim(self):
        source = self.store.add("owner", "A new Job in another channel", channel="notes", sender_kind="human")
        web = FastAPI()
        web.add_api_route("/api/jobs/orch-intake", app.confirm_orch_intake, methods=["POST"])
        with patch.multiple(app, app=web, jobs=self.jobs, store=self.store, session_token=None,
                            room_settings={"channels": ["notes"], "username": "owner"}):
            app._install_security_middleware("browser-fixture", {})
            with TestClient(web, client=("127.0.0.1", 50000)) as client:
                response = client.post("/api/jobs/orch-intake", json={"source_msg_id": source["id"]},
                                       headers={"X-Session-Token": "browser-fixture"})
                self.assertEqual(200, response.status_code)
                job = response.json()["job"]
        self.assertNotIn("orch_coordinator", job)
        self.assertIsNone(self.publish(job))
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(
                lambda writer: self.jobs.activate_orch_workflow(job["uid"], coordinator=writer),
                ["orch", "another"],
            ))
        self.assertEqual(1, sum(result is not None for result in results))
        winner = self.jobs.get(job["id"])["orch_coordinator"]
        self.assertEqual(next(result for result in results if result),
                         self.jobs.activate_orch_workflow(job["uid"], coordinator=winner))
        self.assertEqual("notes", self.publish(job, coordinator=winner)["channel"])
        manual = self.jobs.create("Manual", "job", "notes", "owner")
        self.assertIsNone(self.jobs.activate_orch_workflow(manual["uid"], coordinator=winner))

    def test_agent_question_and_browser_reply_share_the_real_message_paths(self):
        self.activate()
        prompt_id = self.publish()["prompt_id"]
        actor = {"name": "agy", "identity_id": "registered-writer", "base": "gemini"}
        with patch.multiple(mcp_bridge, store=self.store, jobs=self.jobs, registry=None):
            for identity, name in ((None, "visitor"), ({**actor, "name": "another"}, "another")):
                with patch.object(mcp_bridge, "_resolve_tool_actor", return_value=(name, identity, None)):
                    denied = mcp_bridge.chat_send(name, "Untrusted question?", channel="tools",
                                                  reply_to=prompt_id, workflow_requires_reply=True)
                    self.assertTrue(denied.startswith("Error:"), denied)
            with patch.object(mcp_bridge, "_resolve_tool_actor", return_value=("agy", actor, None)):
                sent = mcp_bridge.chat_send("agy", "Keep the prior scope?", channel="tools",
                                            reply_to=prompt_id, workflow_requires_reply=True)
        self.assertTrue(sent.startswith("Sent "), sent)
        question_id = self.store.last_id
        self.assertEqual(question_id, self.status()[0]["message_id"])

        web = FastAPI()
        web.add_api_websocket_route("/ws", app.websocket_endpoint)
        with patch.multiple(app, jobs=self.jobs, store=self.store, session_token="browser-fixture",
                            room_settings={"channels": ["tools"], "username": "owner"},
                            ws_clients=set(), _initialize_websocket=AsyncMock()):
            with TestClient(web, client=("127.0.0.1", 50000)) as client:
                with client.websocket_connect("/ws?token=browser-fixture") as socket:
                    socket.send_json({"type": "message", "channel": "elsewhere", "reply_to": question_id,
                                      "text": "Crossed reply"})
                    self.assertEqual("message_error", socket.receive_json()["type"])
                    socket.send_json({"type": "message", "channel": "tools", "reply_to": question_id,
                                      "sender": "forged-label", "text": "@orch same scope"})
                    socket.send_json({"type": "message", "channel": "elsewhere", "reply_to": question_id,
                                      "text": "Crossed reply"})
                    self.assertEqual("message_error", socket.receive_json()["type"])
        replies = self.read(self.job, prompt_id)["replies"]
        self.assertEqual(["agy", "owner"], [reply["sender"] for reply in replies])
        self.assertEqual("registered-writer", replies[0]["sender_identity"])
        self.assertEqual("@orch same scope", self.store.get_by_id(self.store.last_id)["text"])
        self.assertEqual([], self.status())

    def test_late_question_cannot_restore_attention_after_completion_or_replacement(self):
        self.activate()
        prompt_id = self.publish()["prompt_id"]
        first = self.reply("tools", prompt_id, "Which checks?", ask=True)
        self.assertEqual(first["id"], self.status()[0]["message_id"])
        other = self.create_job("tools")
        self.activate(other)
        self.assertIsNone(complete_orch_workflow(self.jobs, self.store, other["uid"],
                                                coordinator="orch", prompt_id=prompt_id))
        completed = complete_orch_workflow(self.jobs, self.store, self.job["uid"],
                                          coordinator="ORCH", prompt_id=prompt_id)
        self.assertTrue(completed["completed"])
        self.assertEqual(completed, complete_orch_workflow(self.jobs, self.store, self.job["uid"],
                                                           coordinator="orch", prompt_id=prompt_id))
        self.assertEqual([], self.status())
        late = self.reply("tools", prompt_id, "Which branch?", ask=True)
        self.assertTrue(late["metadata"]["orch_workflow"]["closed"])
        self.assertEqual([first["id"]], [row["id"] for row in self.read(self.job, prompt_id)["replies"]])

        # A freshly issued gate also supersedes the previous question root if
        # gate publication lands before an explicit completion can be delivered.
        other_prompt = self.publish(other)["prompt_id"]
        other = self.transition(other, "submit_brief")
        card = _publish_orch_gate(self.jobs, self.store, other["uid"], coordinator="orch",
                                  gate="brief", revision=1, choices=["Approve", "Revise"],
                                  text="Review the brief", operation_id="brief:1")
        self.reply("tools", other_prompt, "Late question for another root?", ask=True)
        self.assertEqual([card["decision_id"]], [row["message_id"] for row in self.status()])

    def test_archive_messages_cannot_inject_active_workflow_replies(self):
        self.activate()
        prompt_id = self.publish()["prompt_id"]
        external = MessageStore(self.root / "external.jsonl")
        external.add("owner", "Untrusted imported reply", channel="tools", sender_kind="human",
                     metadata=reply_metadata(self.jobs, self.store, "tools", prompt_id))
        archive_bytes = archive.build_export(external, None, None, None)
        restored = archive.import_archive(archive_bytes, self.store, self.jobs, None, None, ["tools"])
        self.assertTrue(restored["ok"], restored)
        self.assertEqual("Untrusted imported reply", self.store.get_by_id(self.store.last_id)["text"])
        self.assertEqual([], self.read(self.job, prompt_id)["replies"])

        false_gate = self.store.add("visitor", "Imported gate", channel="tools", msg_type="decision",
                                    metadata={"orch_gate": {"job_uid": self.job["uid"],
                                                            "gate": "brief", "revision": 1}})
        with self.assertRaises(ValueError):
            reply_metadata(self.jobs, self.store, "tools", false_gate["id"])

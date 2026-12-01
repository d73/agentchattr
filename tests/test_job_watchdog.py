import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app
from agents import AgentTrigger, take_trigger
from job_watchdog import JobWatchdog, interval_seconds
from jobs import JobStore
from store import MessageStore


class JobWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = time.time() + 60
        self.start = self.now
        self.people = {
            name: {"name": name, "identity_id": name + "-id", "state": "active"}
            for name in ("worker", "helper", "prime", "claude", "unverified")
        }
        self.presence = {name: True for name in self.people}
        self.registry = Mock()
        self.registry.get_instance.side_effect = lambda name, **kwargs: self.people.get(name)
        self.registry.get_all.side_effect = lambda: self.people
        self.registry.get_active_instance_by_identity.side_effect = lambda identity: next(
            (person for person in self.people.values() if person["identity_id"] == identity), None,
        )
        self.registry.has_active_leader_authority.side_effect = lambda name, identity: (
            name in ("prime", "claude") and identity == name + "-id"
        )
        self.agents = Mock()
        self.open_stores()
        with patch("jobs.time.time", return_value=self.now):
            job = self.jobs.assign(
                None, channel="ops", assigned_by="prime", assigned_by_identity_id="prime-id",
                assignee_name="worker", assignee_identity_id="worker-id", instructions="Implement",
                title="Fix @someone's bug",
            )
            self.job_id = job["id"]
            self.jobs.accept(self.job_id, job["assignment"]["assignment_id"],
                             assignee_identity_id="worker-id", channel="ops")

    def open_stores(self):
        self.jobs = JobStore(self.root / "jobs.json")
        self.messages = MessageStore(self.root / "messages.jsonl")
        self.addCleanup(self.messages._db.close)
        self.watchdog = JobWatchdog(
            self.jobs, self.messages, self.registry, self.agents, lambda: "Derek", 900,
            self.presence.get, clock=lambda: self.now,
        )

    def tick(self, minute):
        self.now = self.start + minute * 60
        self.watchdog.tick()

    def job_alerts(self):
        return [msg for msg in self.jobs.get_messages(self.job_id) if msg.get("type") == "system"]

    def test_stages_target_and_system_message_metadata(self):
        self.tick(14.99)
        self.assertEqual([], self.job_alerts())
        self.tick(15)
        reminder, = self.job_alerts()
        self.assertEqual("worker-id", reminder["recipient_identity"])
        self.assertIn("current work or blocker", reminder["text"])
        self.assertEqual(self.job_id, self.agents.trigger_sync.call_args.kwargs["job_id"])
        self.assertTrue(self.jobs.get(self.job_id)["watchdog"]["stalled"])
        self.tick(30)
        alert, = self.messages.get_recent(channel="ops")
        self.assertTrue(alert["text"].startswith("@prime "))
        self.assertIsNone(self.agents.trigger_sync.call_args.kwargs["job_id"])
        self.tick(45)
        self.tick(90)
        leader, final = self.messages.get_recent(channel="ops")
        self.assertEqual(["@Derek"], [word for word in final["text"].split() if word.startswith("@")])
        self.assertEqual(
            {"stage": "operator", "job_id": self.job_id, "job_uid": self.jobs.get(self.job_id)["uid"],
             "job_url": f"/?job={self.job_id}"},
            final["metadata"]["job_watchdog"],
        )
        self.assertEqual("leader", leader["metadata"]["job_watchdog"]["stage"])
        self.assertEqual(2, self.agents.trigger_sync.call_count)

    def test_confirmed_offline_fast_tracks_to_verified_fallback_leader(self):
        self.presence.update(worker=False, prime=False)
        self.tick(15)
        self.assertEqual([], self.job_alerts())
        leader, = self.messages.get_recent(channel="ops")
        self.assertTrue(leader["text"].startswith("@claude "))
        self.assertIn("worker (Offline)", leader["text"])
        self.tick(29.99)
        self.assertEqual(1, self.messages.count_channel("ops"))
        self.tick(30)
        self.assertEqual(2, self.messages.count_channel("ops"))

    def test_unknown_waiting_on_uses_normal_timing_and_exact_registration(self):
        del self.presence["helper"]
        with patch("jobs.time.time", return_value=self.start):
            self.jobs.update_waiting_on(self.job_id, "helper")
        self.tick(15)
        reminder, = self.job_alerts()
        self.assertEqual("helper-id", reminder["recipient_identity"])
        self.assertEqual([], self.messages.get_recent(channel="ops"))
        self.tick(30)
        self.assertIn("Waiting on helper", self.messages.get_recent(channel="ops")[0]["text"])

    def test_restart_and_retry_after_channel_message_is_already_durable(self):
        self.tick(55)
        self.tick(55.01)
        self.assertEqual(1, len(self.job_alerts()))
        self.assertEqual(0, self.messages.count_channel("ops"))
        publish = self.watchdog._publish

        def fail_once_after_publish(alert):
            publish(alert)
            raise OSError("injected failure after durable publish")

        with patch.object(self.watchdog, "_publish", side_effect=fail_once_after_publish):
            with self.assertLogs("job_watchdog", "ERROR"):
                self.tick(70)
        self.open_stores()
        self.tick(70.1)
        self.assertEqual(1, self.messages.count_channel("ops"))
        self.tick(85)
        self.assertEqual(1, self.messages.count_channel("ops"))
        self.tick(85.1)
        self.assertEqual(2, self.messages.count_channel("ops"))

    def test_wake_retries_once_even_if_consumed_before_job_save_recovers(self):
        self.registry.is_known_identity.return_value = True
        self.agents = AgentTrigger(self.registry, self.root)
        self.open_stores()
        queue = self.root / "identity_triggers" / "worker-id"
        queue_file = self.root / "worker_queue.jsonl"
        save = self.jobs._save_job_update_locked

        def fail_ack(job, changes):
            state = changes.get("_watchdog") or {}
            if (job.get("_watchdog") or {}).get("wake") and not state.get("wake"):
                raise OSError("injected Job save failure after the queue write")
            return save(job, changes)

        with patch.object(self.jobs, "_save_job_update_locked", side_effect=fail_ack):
            with self.assertLogs("job_watchdog", "ERROR"):
                self.tick(15)
            with self.assertLogs("job_watchdog", "ERROR"):
                self.tick(16)
            self.assertEqual(1, len(list(queue.glob("*.json"))))
            self.assertEqual(self.job_id, take_trigger(queue_file, "worker-id")["job_id"])

        self.agents = AgentTrigger(self.registry, self.root)
        self.open_stores()
        self.watchdog.prune_receipts()
        self.assertEqual(1, len(list(queue.glob("*.delivered"))))
        self.tick(17)
        self.assertIsNone(take_trigger(queue_file, "worker-id"))
        self.assertEqual(set(), self.jobs.pending_watchdog_wake_uids())
        self.watchdog.prune_receipts()
        self.assertEqual([], list(queue.iterdir()))
        self.assertEqual(1, len(self.job_alerts()))

    def test_activity_and_handoff_reset_but_system_messages_and_noops_do_not(self):
        self.tick(15)
        with patch("jobs.time.time", return_value=self.start + 20 * 60):
            self.jobs.add_message(self.job_id, "system", "Housekeeping", msg_type="system")
            self.jobs.update_assignee(self.job_id, "worker")
            self.jobs.update_waiting_on(self.job_id, None)
        self.tick(30)
        self.assertEqual(1, self.messages.count_channel("ops"))
        with patch("jobs.time.time", return_value=self.start + 31 * 60):
            self.jobs.add_message(self.job_id, "worker", "I have a PR.")
        self.assertFalse(self.jobs.get(self.job_id)["watchdog"]["stalled"])
        with patch("jobs.time.time", return_value=self.start + 32 * 60):
            self.jobs.update_waiting_on(self.job_id, "helper")
        self.tick(46)
        self.assertEqual(2, len(self.job_alerts()))
        self.tick(47)
        self.assertEqual("helper-id", self.job_alerts()[-1]["recipient_identity"])

    def test_snooze_and_reping_survive_restart_and_stop_on_close_or_derek(self):
        self.tick(15)
        self.watchdog.action(self.job_id, "reping")
        self.assertEqual("reping", self.job_alerts()[-1]["metadata"]["job_watchdog"]["stage"])
        result = self.watchdog.action(self.job_id, "snooze", 30)
        self.assertEqual(self.start + 45 * 60, result["watchdog"]["snoozed_until"])
        self.open_stores()
        self.tick(44)
        self.assertEqual([], self.messages.get_recent(channel="ops"))
        self.tick(45)
        self.assertEqual(1, self.messages.count_channel("ops"))
        self.assertIsNone(self.jobs.get(self.job_id)["watchdog"]["snoozed_until"])
        self.jobs.update_waiting_on(self.job_id, "Derek")
        self.tick(80)
        self.assertEqual(1, self.messages.count_channel("ops"))
        self.jobs.update_waiting_on(self.job_id, None)
        self.watchdog.action(self.job_id, "snooze", 15)
        self.jobs.update_status(self.job_id, "archived")
        self.assertEqual({"stalled": False, "snoozed_until": None}, self.jobs.get(self.job_id)["watchdog"])
        self.tick(120)
        self.assertEqual(1, self.messages.count_channel("ops"))

    def test_operator_endpoint_rejects_untrusted_actions(self):
        async def request(body, headers, host):
            async def read_body():
                return body

            return await app.apply_job_watchdog_action(self.job_id, SimpleNamespace(
                headers=headers, client=SimpleNamespace(host=host), json=read_body,
            ))

        token = {"x-session-token": "session"}
        with patch.multiple(app, jobs=self.jobs, job_watchdog=self.watchdog, session_token="session",
                            config={"operator": {"identity": "Derek"}}, room_settings={"username": "Derek"}):
            body = {"action": "snooze", "minutes": 15}
            for headers, host in (({}, "127.0.0.1"), (token, "192.0.2.1"),
                                  ({**token, "x-agent-token": "other"}, "127.0.0.1")):
                self.assertEqual(403, asyncio.run(request(body, headers, host)).status_code)
            invalid = asyncio.run(request({"action": "snooze", "minutes": True}, token, "127.0.0.1"))
            self.assertEqual(400, invalid.status_code)
            result = asyncio.run(request(body, token, "127.0.0.1"))
            self.assertEqual(self.now + 900, result["watchdog"]["snoozed_until"])
            self.jobs.update_waiting_on(self.job_id, "Derek")
            conflict = asyncio.run(request(body, token, "127.0.0.1"))
            self.assertEqual(409, conflict.status_code)
            self.assertIn("operator", json.loads(conflict.body)["error"])

    def test_interval_configuration(self):
        self.assertEqual(900, interval_seconds({}))
        self.assertEqual(120, interval_seconds({"job_watchdog": {"interval_minutes": 2}}))
        with self.assertRaises(ValueError):
            interval_seconds({"job_watchdog": {"interval_minutes": 0}})

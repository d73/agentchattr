import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import app
import mcp_bridge
import wrapper
from agents import AgentTrigger, take_trigger
from mention_recovery import MentionRecovery
from registry import RuntimeRegistry
from router import Router
from store import MessageStore


class StopWatcher(BaseException):
    pass


class MentionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = MessageStore(str(self.root / "messages.jsonl"))
        self.registry = RuntimeRegistry(data_dir=str(self.root))
        self.registry.seed({"codex": {}})
        self.worker = self.registry.register("codex", requested_name="worker")
        self.other = self.registry.register("codex", requested_name="other")
        self.trigger = AgentTrigger(self.registry, str(self.root))
        self.queue = self.root / "worker_queue.jsonl"
        self.identity = self.worker["identity_id"]
        self.enterContext(patch.multiple(
            app, store=self.store, registry=self.registry, agents=self.trigger,
            router=Router(["worker", "other"], default_mention="worker"), session_engine=None,
            room_settings={"username": "human"}, ws_clients=set(), _event_loop=None,
        ))
        self.enterContext(patch.multiple(
            mcp_bridge, store=self.store, registry=self.registry, agents=self.trigger,
            _cursors={}, _presence={}, _empty_read_count={}, _CURSORS_FILE=None,
            _last_read_channel={}, _last_read_job_id={},
        ))
        self.enterContext(patch.object(mcp_bridge, "is_online", return_value=True))

    def read(self, worker=None, *, resync=False, **kwargs):
        worker = worker or self.worker
        tool = mcp_bridge.chat_resync if resync else mcp_bridge.chat_read
        with patch.object(mcp_bridge, "_extract_agent_token", return_value=worker["token"]):
            raw = tool(worker["name"], **kwargs)
        position = raw.find("[{")
        return [message["id"] for message in json.loads(raw[position:])] if position >= 0 else []

    def send(self, text="@worker work", *, channel="general"):
        message = self.store.add("human", text, channel=channel, sender_kind="human")
        asyncio.run(app._handle_new_message(message))
        return message["id"]

    def resolve_decision(self):
        card = self.store.add("worker", "Approve?", msg_type="decision", sender_kind="agent",
                              sender_identity=self.identity, metadata={"choices": ["Yes"]})
        request = Mock(json=AsyncMock(return_value={"choice": "Yes"}))
        self.assertTrue(asyncio.run(app.resolve_decision(card["id"], request))["ok"])
        decision, = self.store.get_since(card["id"])
        asyncio.run(app._handle_new_message(decision))
        return decision["id"]

    def exchange(self, attempts=(), ready=False, *, worker=None, identity=None, reserved_id=None, include_pending=False):
        worker = worker or self.worker
        request = SimpleNamespace(
            headers={"authorization": f"Bearer {worker['token']}"},
            json=AsyncMock(return_value={"mention_recovery": {
                "identity_id": identity or worker["identity_id"],
                "attempts": list(attempts),
                "ready": ready,
                "reserved_id": reserved_id,
            }}),
        )
        response = asyncio.run(app.heartbeat(worker["name"], request))
        wake = response.get("mention_wake")
        return (wake, response.get("mention_pending", False)) if include_pending else wake

    def take(self):
        return take_trigger(self.queue, self.identity)

    def test_decision_and_same_channel_mentions_coalesce_without_losing_newest_id(self):
        self.send("context")
        self.read(channel="general")
        decision = self.resolve_decision()
        first = self.send("@worker first")
        second = self.send("@worker second")
        self.assertEqual(second, self.take()["mention_id"])
        self.assertIsNone(self.take())
        card = self.store.get_by_id(decision)["reply_to"]
        self.assertEqual([card, decision, first, second], self.read(channel="general"))
        self.assertIsNone(self.exchange([{"message_id": second, "accepted": True}], ready=True))

    def test_decisions_custom_prompts_and_default_routing_are_not_recovered(self):
        decision = self.resolve_decision()
        implicit = self.send("default routing")
        self.trigger.trigger_sync("worker", prompt="Special task", mention_id=implicit)
        self.assertNotIn("mention_id", self.take())
        self.assertEqual("Special task", self.take()["prompt"])
        self.assertIsNone(self.take())
        self.assertIsNone(self.exchange(
            [{"message_id": item, "accepted": False} for item in (decision, implicit)], ready=True,
        ))

    def test_paging_and_other_registration_do_not_ack_unreturned_watermark(self):
        self.send("context")
        self.read(channel="general")
        first = self.send("@worker @other shared")
        second = self.send("@worker next")
        self.assertEqual(second, self.take()["mention_id"])
        self.assertIsNone(self.exchange([{"message_id": second, "accepted": True}]))
        self.assertEqual([first], self.read(channel="general", limit=1))
        self.assertIn(second, self.read(self.other, channel="general"))
        self.assertIsNone(self.exchange(ready=True, worker=self.other, identity=self.identity))
        later = self.send("unaddressed latest")
        self.assertEqual([later], self.read(channel="general", resync=True, limit=1))
        self.assertEqual({"channel": "general", "message_id": second}, self.exchange(ready=True))
        self.assertIn(second, self.read(channel="general", since_id=first))
        self.assertIsNone(self.exchange(ready=True))

    def test_exact_read_before_async_routing_does_not_resurrect_message(self):
        message = self.store.add("human", "@worker first", sender_kind="human")
        self.assertIn(message["id"], self.read(channel="general"))
        asyncio.run(app._handle_new_message(message))
        self.assertEqual(message["id"], self.take()["mention_id"])
        self.assertIsNone(self.exchange([{"message_id": message["id"], "accepted": True}], ready=True))

    def test_attempt_and_once_only_followup_survive_reload_until_delivery(self):
        message_id = self.send()
        self.assertEqual(message_id, self.take()["mention_id"])
        self.assertIsNone(self.exchange(ready=True))
        self.assertIsNone(self.exchange([{"message_id": message_id, "accepted": False}]))
        self.trigger.mentions = MentionRecovery(self.root)
        self.assertEqual({"channel": "general", "message_id": message_id}, self.exchange(ready=True))
        self.assertEqual({"channel": "general", "message_id": message_id},
                         self.exchange(ready=True, reserved_id=message_id))
        self.trigger.mentions = MentionRecovery(self.root)
        self.assertIsNone(self.exchange(ready=True))
        self.assertIn(message_id, self.read(channel="general"))
        self.assertIsNone(self.exchange(ready=True, reserved_id=message_id))
        self.assertEqual([], json.loads((self.root / "mention_recovery.json").read_text()))

    def test_channel_migration_and_stale_registration_cleanup(self):
        message_id = self.send(channel="old")
        self.take()
        self.store.rename_channel("old", "new")
        self.trigger.mentions.rename_channel("old", "new")
        self.assertEqual({"channel": "new", "message_id": message_id}, self.exchange(
            [{"message_id": message_id, "accepted": True}], ready=True,
        ))
        self.trigger.mentions.delete_channel("new")
        deleted = self.send(channel="removed")
        self.take()
        self.store.delete([deleted])
        self.assertIsNone(self.exchange([{"message_id": deleted, "accepted": True}], ready=True))

        self.send()
        self.registry.deregister("worker", reclaimable=True)
        self.trigger.mentions.prune(self.registry.get_identity_ids)
        state = self.root / "mention_recovery.json"
        self.assertEqual(self.identity, json.loads(state.read_text())[0]["identity"])
        self.registry.resolve_token(self.worker["token"])
        self.registry.deregister("worker")
        replacement = self.registry.register("codex", requested_name="worker")
        self.assertIsNone(self.exchange(ready=True, worker=replacement))
        self.trigger.mentions.prune(self.registry.get_identity_ids)
        self.assertEqual([], json.loads(state.read_text()))

    def run_fake_cli(self, queues_busy_input):
        self.send("context")
        self.read(channel="general")
        first = self.send("@worker first")
        second = None
        pending = []
        inputs = []
        reads = []
        polls = 0
        now = 0
        ready = False

        def inject(prompt):
            inputs.append(prompt)
            if len(inputs) == 1:
                reads.extend(self.read(channel="general"))
            elif len(inputs) == 2:
                if queues_busy_input:
                    pending.append(prompt)
            else:
                self.assertTrue(ready)
                self.assertIn(f"message #{second}", prompt)
                reads.extend(self.read(channel="general"))

        def sleep(seconds):
            nonlocal polls, now, second, ready
            now += seconds
            if seconds != 1:
                return
            polls += 1
            if polls == 1:
                second = self.send("@worker second")
            if polls == 8:
                self.assertEqual(2, len(inputs), "unknown/busy input must suppress recovery")
                now += 180
                if pending:
                    reads.extend(self.read(channel="general"))
                ready = True
            if polls == 25:
                raise StopWatcher

        def exchange(_port, _name, _token, identity, attempts, ready, reserved_id):
            return self.exchange(attempts, ready, identity=identity, reserved_id=reserved_id, include_pending=True)

        with (
            patch.object(wrapper, "time", SimpleNamespace(sleep=sleep, monotonic=lambda: now)),
            patch.object(wrapper, "_fetch_role", return_value=""),
            patch.object(wrapper, "_fetch_active_rules", return_value=None),
            patch.object(wrapper, "_exchange_mention_recovery", side_effect=exchange),
            self.assertRaises(StopWatcher),
        ):
            wrapper._queue_watcher(lambda: ("worker", self.queue), inject,
                                   get_identity_id_fn=lambda: self.identity,
                                   get_token_fn=lambda: self.worker["token"], input_ready=lambda: ready)
        self.assertEqual([first, second], reads)
        self.assertEqual(2 if queues_busy_input else 3, len(inputs))

    def test_busy_cli_that_queues_input_needs_no_followup(self):
        self.run_fake_cli(queues_busy_input=True)

    def test_busy_cli_that_discards_input_gets_one_ready_followup(self):
        self.run_fake_cli(queues_busy_input=False)

    def test_idle_wrapper_without_an_attempt_never_polls_recovery(self):
        clock = Mock()
        clock.monotonic.side_effect = range(0, 60, 5)
        clock.sleep.side_effect = [None] * 9 + [StopWatcher()]
        with (
            patch.object(wrapper, "time", clock),
            patch.object(wrapper, "_exchange_mention_recovery") as exchange,
            self.assertRaises(StopWatcher),
        ):
            wrapper._queue_watcher(lambda: ("worker", self.queue), Mock(),
                                   get_identity_id_fn=lambda: self.identity,
                                   get_token_fn=lambda: self.worker["token"], input_ready=lambda: True)
        exchange.assert_not_called()


if __name__ == "__main__":
    unittest.main()

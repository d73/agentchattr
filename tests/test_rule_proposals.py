"""Rules beyond the old caps persist, and proposal cards reflect actual results."""
import asyncio
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
import mcp_bridge
from rules import RuleStore
from store import MessageStore


def proposal(stores):
    rules, messages = stores
    rule = rules.propose('Example rule', 'claude')
    return rule, messages.add('claude', 'Rule proposal', msg_type='rule_proposal',
        metadata={'rule_id': rule['id'], 'text': rule['text'], 'status': 'pending'})


def resolve(message, action):
    request = Mock()
    async def body(): return {'action': action}
    request.json = body
    return asyncio.run(app.resolve_rule_proposal(message['id'], request))


class RuleProposalTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp_path = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        rules = RuleStore(str(self.tmp_path / 'rules.json'))
        messages = MessageStore(str(self.tmp_path / 'messages.jsonl'))
        self.stack.enter_context(patch.object(app, 'rules', rules))
        self.stack.enter_context(patch.object(app, 'store', messages))
        self.stack.enter_context(patch.object(app, 'ws_clients', set()))
        self.stores = rules, messages

    def test_more_than_fifty_rules_activate_and_survive_reload(self):
        rules, messages = self.stores
        for i in range(55):
            rule = rules.propose(f'Rule {i}', 'Ben')
            assert rules.make_draft(rule['id'])['status'] == 'draft'
            assert rules.activate(rule['id'])['status'] == 'active'
        restored = RuleStore(str(self.tmp_path / 'rules.json'))
        assert len(restored.list_all()) == 55
        assert restored.active_list() == rules.active_list()
        assert restored.epoch == 55

    def test_proposal_activates_with_ten_already_active(self):
        rules, messages = self.stores
        for i in range(10):
            rules.activate(rules.propose(f'Rule {i}', 'Ben')['id'])
        rule, message = proposal(self.stores)
        result = resolve(message, 'activate')
        assert result['metadata']['status'] == 'activated'
        assert rules.get(rule['id'])['status'] == 'active'
        assert len(rules.active_list()['rules']) == 11

    def test_missing_rule_cannot_be_marked_successful(self):
        rules, messages = self.stores
        for action in ('activate', 'draft'):
            with self.subTest(action=action):
                rule, message = proposal(self.stores)
                rules.delete(rule['id'])
                result = resolve(message, action)
                assert result.status_code == 409
                assert messages.get_by_id(message['id'])['metadata']['status'] == 'pending'

    def test_obsolete_proposal_can_still_be_dismissed(self):
        rules, messages = self.stores
        for action in ('dismiss', 'demote'):
            with self.subTest(action=action):
                rule, message = proposal(self.stores)
                rules.delete(rule['id'])
                if action == 'dismiss':
                    assert resolve(message, action)['metadata']['status'] == 'dismissed'
                else:
                    result = asyncio.run(app.demote_rule_proposal(message['id']))
                    assert result['type'] == 'chat'
                    assert result['metadata'] == {}

    def test_agent_proposal_can_be_drafted_then_activated(self):
        rules, messages = self.stores
        rule, message = proposal(self.stores)
        assert resolve(message, 'draft')['metadata']['status'] == 'drafted'
        assert rules.get(rule['id'])['status'] == 'draft'
        assert rules.activate(rule['id'])['status'] == 'active'

    def browser_client(self, host="127.0.0.1"):
        api = FastAPI()
        api.add_api_websocket_route("/ws", app.websocket_endpoint)
        self.stack.enter_context(patch.multiple(
            app, session_token="browser-fixture", room_settings={"username": "Derek"},
            _initialize_websocket=AsyncMock(),
        ))
        return self.stack.enter_context(TestClient(api, client=(host, 50000)))

    def test_browser_creates_each_rule_once_in_its_final_state(self):
        rules, messages = self.stores
        on_change = Mock()
        rules.on_change(on_change)
        with self.browser_client().websocket_connect("/ws?token=browser-fixture") as socket:
            for payload in (
                {"type": "rule_propose", "text": "  Immediate  ", "initial_status": "active"},
                {"type": "rule_propose", "text": "Explicit draft", "initial_status": "draft"},
                {"type": "rule_propose", "text": "Default draft"},
                {"type": "decision_propose", "decision": "Legacy draft"},
            ):
                socket.send_json(payload)
            for invalid_status in (None, "pending", "", {}, []):
                socket.send_json({"type": "rule_propose", "text": "Invalid",
                                  "initial_status": invalid_status})
                self.assertEqual("rule_error", socket.receive_json()["type"])

        saved = RuleStore(str(self.tmp_path / "rules.json"))
        expected = [("Immediate", "active"), ("Explicit draft", "draft"),
                    ("Default draft", "draft"), ("Legacy draft", "draft")]
        self.assertEqual(expected, [(rule["text"], rule["status"]) for rule in saved.list_all()])
        self.assertEqual({"epoch": 1, "rules": ["Immediate"]}, saved.active_list())
        self.assertEqual(saved.active_list(), rules.active_list())
        self.assertEqual(
            [("propose", text, status) for text, status in expected],
            [(action, rule["text"], rule["status"]) for (action, rule), _ in on_change.call_args_list],
        )
        self.assertEqual([], messages.get_recent(10, channel="general"))

    def test_browser_agent_proposal_keeps_pending_card_and_cannot_activate(self):
        rules, messages = self.stores
        with self.browser_client().websocket_connect("/ws?token=browser-fixture") as socket:
            socket.send_json({"type": "rule_propose", "text": "Consider this", "author": "claude",
                              "channel": "review"})
            socket.send_json({"type": "rule_propose", "text": "Activate this", "author": "claude",
                              "initial_status": "active"})
            self.assertEqual("rule_error", socket.receive_json()["type"])
        rule, = rules.list_all()
        card, = messages.get_recent(10, channel="review")
        self.assertEqual("pending", rule["status"])
        self.assertEqual("rule_proposal", card["type"])
        self.assertEqual({"rule_id": rule["id"], "text": "Consider this", "status": "pending"},
                         card["metadata"])
        self.assertEqual(0, rules.epoch)

    def test_browser_rule_roles_persist_and_follow_status_changes(self):
        rules_path = self.tmp_path / "rules.json"
        rules_path.write_text(json.dumps([
            {"id": 1, "decision": "Legacy rule", "status": "approved"},
        ]), encoding="utf-8")
        rules = RuleStore(str(rules_path))
        self.stack.enter_context(patch.object(app, "rules", rules))
        on_change = Mock()
        rules.on_change(on_change)

        with self.browser_client().websocket_connect("/ws?token=browser-fixture") as socket:
            for event in (
                {"type": "rule_propose", "text": "Tagged rule",
                 "roles": [" Leader ", "leader", "Reviewer"]},
                {"type": "rule_activate", "id": 2},
                {"type": "rule_edit", "id": 2, "text": "Edited"},
                {"type": "rule_deactivate", "id": 2},
                {"type": "rule_make_draft", "id": 2},
            ):
                socket.send_json(event)
            for invalid in (
                None, "Leader", [1], [" "], [" all "], ["L" * 21],
                ["Lead\ner"], ["Leader\n"], [f"Role {n}" for n in range(21)],
            ):
                for event in ({"type": "rule_propose", "text": "Invalid"},
                              {"type": "rule_edit", "id": 2, "text": "Invalid"}):
                    socket.send_json({**event, "roles": invalid})
                    self.assertEqual("rule_error", socket.receive_json()["type"])

            legacy, saved = RuleStore(str(rules_path)).list_all()
            self.assertNotIn("roles", legacy)
            self.assertEqual("active", legacy["status"])
            self.assertEqual(("Edited", "draft", ["Leader", "Reviewer"]),
                             (saved["text"], saved["status"], saved["roles"]))

            socket.send_json({"type": "rule_edit", "id": 2, "roles": []})
            socket.send_json({"type": "rule_activate", "id": 2})
            socket.send_json({"type": "rule_edit", "id": 2, "roles": None})
            self.assertEqual("rule_error", socket.receive_json()["type"])

        restored = RuleStore(str(rules_path))
        self.assertEqual([], restored.get(2)["roles"])
        self.assertEqual(["Legacy rule", "Edited"], restored.active_list()["rules"])
        self.assertEqual(
            [("propose", ["Leader", "Reviewer"]), ("activate", ["Leader", "Reviewer"]),
             ("edit", ["Leader", "Reviewer"]), ("deactivate", ["Leader", "Reviewer"]),
             ("edit", ["Leader", "Reviewer"]), ("edit", []), ("activate", [])],
            [(action, rule["roles"]) for (action, rule), _ in on_change.call_args_list],
        )

    def test_role_limit_counts_distinct_normalized_labels(self):
        rules, _ = self.stores
        tags = ["L" * 20, *(f"Role {n}" for n in range(19))]
        rule = rules.propose("Tagged rule", "Derek", roles=[*tags, " role 0 "])
        self.assertEqual(tags, rule["roles"])

    def test_role_edit_can_retry_after_failed_save(self):
        rules, _ = self.stores
        rule = rules.propose("Active rule", "Derek", initial_status="active", roles=["Leader"])
        self.assertEqual(["Active rule"], rules.active_list()["rules"])
        on_change = Mock()
        rules.on_change(on_change)
        with patch.object(rules, "_save", side_effect=OSError), self.assertRaises(OSError):
            rules.edit(rule["id"], text="Edited", roles=["Reviewer"])
        self.assertEqual(rule, rules.get(rule["id"]))
        self.assertEqual(1, rules.epoch)
        on_change.assert_not_called()

        updated = rules.edit(rule["id"], text="Edited", roles=["Reviewer"])
        self.assertEqual(["Reviewer"], updated["roles"])
        self.assertEqual(2, rules.epoch)
        on_change.assert_called_once_with("edit", updated)

    def test_remote_client_cannot_reach_rule_creation_with_browser_token(self):
        rules, _ = self.stores
        with self.assertRaises(WebSocketDisconnect) as rejected:
            with self.browser_client("192.0.2.20").websocket_connect("/ws?token=browser-fixture") as socket:
                socket.receive_json()
        self.assertEqual(4003, rejected.exception.code)
        self.assertEqual([], rules.list_all())

    def test_mcp_agent_proposal_keeps_pending_card(self):
        rules, messages = self.stores
        actor = {"name": "claude", "identity_id": "writer", "base": "claude"}
        with patch.multiple(mcp_bridge, rules=rules, store=messages), patch.object(
            mcp_bridge, "_resolve_tool_actor", return_value=("claude", actor, None),
        ):
            result = mcp_bridge.chat_rules("propose", "claude", rule="MCP proposal", channel="review")
        self.assertTrue(result.startswith("Proposed rule #"), result)
        rule, = rules.list_all()
        card, = messages.get_recent(10, channel="review")
        self.assertEqual("pending", rule["status"])
        self.assertEqual("rule_proposal", card["type"])
        self.assertEqual(rule["id"], card["metadata"]["rule_id"])
        self.assertEqual("pending", card["metadata"]["status"])
        self.assertEqual(0, rules.epoch)

    def test_active_creation_can_retry_after_failed_save(self):
        rules, _ = self.stores
        on_change = Mock()
        rules.on_change(on_change)
        with patch.object(rules, "_save", side_effect=OSError), self.assertRaises(OSError):
            rules.propose("Immediate", "Derek", initial_status="active")
        self.assertEqual([], rules.list_all())
        self.assertEqual(0, rules.epoch)
        on_change.assert_not_called()

        rule = rules.propose("Immediate", "Derek", initial_status="active")
        self.assertEqual(1, rule["id"])
        self.assertEqual(1, rules.epoch)
        on_change.assert_called_once_with("propose", rule)


if __name__ == '__main__':
    unittest.main()

import asyncio
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from fastapi import WebSocketDisconnect

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app
from store import MessageStore


class SettingsLoadTests(unittest.TestCase):
    def setUp(self):
        self._saved = copy.deepcopy(app.room_settings)
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "settings.json"
        patcher = mock.patch.object(app, "_settings_path", return_value=self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        app.room_settings.clear()
        app.room_settings.update(self._saved)
        self._tmp.cleanup()

    def corrupt_copies(self):
        return sorted(p.name for p in Path(self._tmp.name).glob("settings.json.corrupt-*"))

    def test_corrupt_file_is_kept_and_defaults_are_used(self):
        self.path.write_text('{"title": "mine", "channels": ["general", "x"', "utf-8")
        with self.assertLogs(app.log, level="WARNING"):
            app._load_settings()
        self.assertEqual(len(self.corrupt_copies()), 1)
        self.assertEqual(self.path.read_text("utf-8"), '{"title": "mine", "channels": ["general", "x"')
        self.assertEqual(app.room_settings["channels"][0], "general")

    def test_non_object_json_is_quarantined(self):
        self.path.write_text("[1, 2]", "utf-8")
        with self.assertLogs(app.log, level="WARNING"):
            app._load_settings()
        self.assertEqual(len(self.corrupt_copies()), 1)

    def test_valid_file_is_loaded_without_a_backup(self):
        self.path.write_text(json.dumps({"title": "mine", "channels": ["general", "b"]}), "utf-8")
        app._load_settings()
        self.assertEqual(app.room_settings["title"], "mine")
        self.assertEqual(self.corrupt_copies(), [])

    def test_chat_font_is_restored_or_migrated(self):
        for value, expected in (
            ("open-sans", "open-sans"),
            ("roboto", "roboto"),
            ("helvetica", "helvetica"),
            ("montserrat", "montserrat"),
            ("avenir", "avenir"),
            ("mono", "mono"),
            ("sans", "open-sans"),
            ("serif", "open-sans"),
            ("unknown", "open-sans"),
            ([], "open-sans"),
            (None, "open-sans"),
        ):
            with self.subTest(value=value):
                self.path.write_text(json.dumps({"font": value}), "utf-8")
                app._load_settings()
                self.assertEqual(app.room_settings["font"], expected)

    def test_toolbar_order_loads_only_a_complete_permutation(self):
        default = list(app.DEFAULT_TOOLBAR_ORDER)
        custom = list(reversed(default))
        for saved, expected in (
            (custom, custom),
            (default[:-1], default),
            ([default[0]] * len(default), default),
            ([None, *default[1:]], default),
            (["unknown", *default[1:]], default),
        ):
            with self.subTest(saved=saved):
                self.path.write_text(json.dumps({"toolbar_order": saved}), "utf-8")
                app._load_settings()
                self.assertEqual(app.room_settings["toolbar_order"], expected)

    def test_chat_font_size_is_restored_or_defaults(self):
        for stored, expected in (
            ({}, 13),
            ({"font_size": 10}, 10),
            ({"font_size": 14}, 14),
            ({"font_size": 18}, 18),
            ({"font_size": 32}, 32),
            ({"font_size": 9}, 13),
            ({"font_size": 33}, 13),
            ({"font_size": "18"}, 13),
            ({"font_size": True}, 13),
        ):
            with self.subTest(stored=stored):
                app.room_settings.pop("font_size", None)
                self.path.write_text(json.dumps(stored), "utf-8")
                app._load_settings()
                self.assertEqual(app.room_settings["font_size"], expected)

    def test_synced_options_are_validated_on_load(self):
        self.path.write_text(json.dumps({
            "agent_colors": {"claude": "#ff0000", "bad": "red", "worse": 5},
            "ui_prefs": {"attention_style": "nope", "sidebar_mode": "sidebar", "user_color": "#12345"},
        }), "utf-8")
        app._load_settings()
        self.assertEqual(app.room_settings["agent_colors"], {"claude": "#ff0000"})
        self.assertEqual(app.room_settings["ui_prefs"], {"sidebar_mode": "sidebar"})

    def test_wrong_typed_synced_options_return_to_uninitialized(self):
        self.path.write_text(json.dumps({"agent_colors": "x", "ui_prefs": []}), "utf-8")
        app._load_settings()
        self.assertNotIn("agent_colors", app.room_settings)
        self.assertNotIn("ui_prefs", app.room_settings)

    def test_attention_modes_survive_save_and_reload(self):
        for mode in ("highlight", "full-highlight", "flash"):
            with self.subTest(mode=mode):
                prefs = {"attention_style": mode, "channel_attention": "off"}
                app.room_settings["ui_prefs"] = app._clean_ui_prefs(prefs)
                app._save_settings()
                app.room_settings.pop("ui_prefs")
                app._load_settings()
                self.assertEqual(app.room_settings["ui_prefs"], prefs)

    def test_per_agent_updates_keep_other_changes_and_ignore_stale_seed(self):
        app.room_settings["agent_colors"] = {"claude": "#333333", "codex": "#222222"}
        colors = app._save_agent_color_changes(
            {"codex": "#444444", "invalid": "red"}, {"claude": "#111111"},
        )
        self.assertEqual(colors, {"claude": "#333333", "codex": "#444444"})
        self.assertEqual(app._save_agent_color_changes({"codex": None}, None), {"claude": "#333333"})
        self.assertEqual(json.loads(self.path.read_text("utf-8"))["agent_colors"], {"claude": "#333333"})

    def test_uninitialized_colors_seed_once_and_apply_pending_reset(self):
        app.room_settings.pop("agent_colors", None)
        self.assertEqual(app._save_agent_color_changes(
            {"codex": None}, {"claude": "#333333", "codex": "#222222"},
        ), {"claude": "#333333"})

    def test_failed_color_write_keeps_previous_settings(self):
        previous = {"codex": "#222222"}
        app.room_settings["agent_colors"] = previous
        with mock.patch.object(app, "_save_settings", side_effect=OSError("fixture")):
            with self.assertRaises(OSError):
                app._save_agent_color_changes({"codex": "#444444"}, None)
        self.assertIs(app.room_settings["agent_colors"], previous)

    def test_theme_is_restored_or_defaults(self):
        for stored, expected in (
            ({}, ("dark", "indigo")),
            ({"theme_mode": "auto", "theme_palette": "green"}, ("auto", "green")),
            ({"theme_mode": ["light"], "theme_palette": "unknown"}, ("dark", "indigo")),
        ):
            with self.subTest(stored=stored):
                room = app.room_settings
                room.pop("theme_mode", None)
                room.pop("theme_palette", None)
                self.path.write_text(json.dumps(stored), "utf-8")
                app._load_settings()
                self.assertEqual((room["theme_mode"], room["theme_palette"]), expected)

    def exchange_settings_frames(self, events):
        frames = []
        incoming = iter(events)

        class Socket:
            query_params = {"token": "test"}
            client = SimpleNamespace(host="127.0.0.1")

            async def accept(self):
                pass

            async def receive_text(self):
                event = next(incoming, None)
                if event is None:
                    raise WebSocketDisconnect()
                return json.dumps(event)

            async def send_text(self, data):
                frames.append(json.loads(data))

        empty = mock.Mock()
        empty.channel_activity.return_value = {}
        empty.list_all.return_value = []
        agents = mock.Mock()
        agents.get_status.return_value = {}
        router = mock.Mock()
        router.is_paused.return_value = False
        with mock.patch.multiple(
            app, session_token="test", ws_clients=set(), registry=None, config={},
            store=MessageStore(str(self.path.with_name("messages.jsonl"))),
            rules=empty, jobs=empty, schedules=empty, agents=agents, router=router,
        ):
            asyncio.run(app.websocket_endpoint(Socket()))

        return frames

    def test_color_delta_is_acknowledged_and_broadcast_over_the_socket(self):
        app.room_settings.clear()
        app.room_settings.update(channels=["general"], agent_colors={"claude": "#333333"})
        frames = self.exchange_settings_frames([
            {"type": "agent_color_changes", "request_id": 1, "changes": {"codex": "#444444"}},
        ])

        expected = {"claude": "#333333", "codex": "#444444"}
        self.assertIn({"type": "agent_colors_saved", "request_id": 1, "data": expected, "revision": 1}, frames)
        latest_settings = [f for f in frames if f["type"] == "settings"][-1]["data"]
        self.assertEqual(latest_settings["agent_colors"], expected)
        self.assertEqual(latest_settings["agent_colors_revision"], 1)

    def test_chat_typography_is_persisted_and_acknowledged_over_the_socket(self):
        frames = self.exchange_settings_frames([
            {"type": "update_settings", "typography_request_id": "1-1", "data": {"font": "mono"}},
            {"type": "update_settings", "typography_request_id": "1-2", "data": {"font_size": 20}},
            {"type": "update_settings", "typography_request_id": "1-3", "data": {"font_size": 99}},
        ])

        responses = [frame for frame in frames if "typography_request_id" in frame]
        self.assertEqual([frame["typography_request_id"] for frame in responses], ["1-1", "1-2", "1-3"])
        self.assertEqual(responses[0]["data"]["font"], "mono")
        self.assertEqual(responses[1]["data"]["font_size"], 20)
        self.assertEqual(responses[2]["data"]["font_size"], 20)
        saved = json.loads(self.path.read_text("utf-8"))
        self.assertEqual((saved["font"], saved["font_size"]), ("mono", 20))

    def test_theme_edits_save_independently_and_reject_invalid_values(self):
        frames = self.exchange_settings_frames([
            {"type": "update_settings", "data": {"theme_mode": "light"}, "typography_request_id": "2-1"},
            {"type": "update_settings", "data": {"theme_palette": "amber"}, "typography_request_id": "2-2"},
            {"type": "update_settings", "data": {"theme_mode": "bad", "theme_palette": []}},
        ])

        responses = [frame for frame in frames if "typography_request_id" in frame]
        self.assertEqual([frame["typography_request_id"] for frame in responses], ["2-1", "2-2"])
        self.assertEqual(responses[0]["data"]["theme_mode"], "light")
        self.assertEqual(responses[1]["data"]["theme_palette"], "amber")
        saved = json.loads(self.path.read_text("utf-8"))
        self.assertEqual((saved["theme_mode"], saved["theme_palette"]), ("light", "amber"))

    def test_toolbar_order_writes_and_validates_without_changing_other_settings(self):
        default = list(app.DEFAULT_TOOLBAR_ORDER)
        custom = list(reversed(default))
        app.room_settings.update(font_size=19, theme_mode="light")
        frames = self.exchange_settings_frames([
            {"type": "update_settings", "data": {"toolbar_order": custom}, "typography_request_id": "toolbar-1"},
            {"type": "update_settings", "data": {"toolbar_order": []}, "typography_request_id": "toolbar-2"},
        ])
        responses = [frame for frame in frames if "typography_request_id" in frame]
        self.assertEqual([frame["data"]["toolbar_order"] for frame in responses], [custom, custom])
        saved = json.loads(self.path.read_text("utf-8"))
        self.assertEqual((saved["toolbar_order"], saved["font_size"], saved["theme_mode"]), (custom, 19, "light"))

    def test_approved_chat_fonts_round_trip_and_invalid_fonts_keep_the_selection(self):
        fonts = ("roboto", "helvetica", "montserrat", "avenir", "mono", "sans", "open-sans", "montserrat")
        frames = self.exchange_settings_frames([
            {"type": "update_settings", "typography_request_id": str(index), "data": {"font": font}}
            for index, font in enumerate((*fonts, "unknown", ["not-a-font"]))
        ])
        choices = [frame["data"]["font"] for frame in frames if "typography_request_id" in frame]
        self.assertEqual(choices, [
            "roboto", "helvetica", "montserrat", "avenir", "mono", "open-sans",
            "open-sans", "montserrat", "montserrat", "montserrat",
        ])
        self.assertEqual(json.loads(self.path.read_text("utf-8"))["font"], "montserrat")
        app.room_settings["font"] = "open-sans"
        app._load_settings()
        self.assertEqual(app.room_settings["font"], "montserrat")

    def test_agent_pill_order_validates_and_persists_stable_ids(self):
        left, right = "a" * 32, "b" * 32
        self.path.write_text(json.dumps({"agent_pill_order": [left, "bad"], "font_size": 19}), "utf-8")
        app._load_settings()
        self.assertEqual(app.room_settings["agent_pill_order"], [])
        frames = self.exchange_settings_frames([
            {"type": "update_settings", "data": {"agent_pill_order": [right, left, right]},
             "typography_request_id": "3-1"},
            {"type": "update_settings", "data": {"agent_pill_order": {"0": left}}},
            {"type": "update_settings", "data": {"agent_pill_order": [left, 7]}},
        ])
        acknowledged = next(frame for frame in frames if frame.get("typography_request_id") == "3-1")
        self.assertEqual(acknowledged["data"]["agent_pill_order"], [right, left])
        saved = json.loads(self.path.read_text("utf-8"))
        self.assertEqual(saved["agent_pill_order"], [right, left])
        self.assertEqual(saved["font_size"], 19)
        app.room_settings.pop("agent_pill_order")
        app._load_settings()
        self.assertEqual(app.room_settings["agent_pill_order"], [right, left])

    def test_load_keeps_agent_pill_order_after_removing_retired_virtual_pills(self):
        left, right = "a" * 32, "b" * 32
        saved = json.dumps({"agent_pill_order": [left, "legacy:helper", right]})
        self.path.write_text(saved, "utf-8")
        app._load_settings()
        self.assertEqual(app.room_settings["agent_pill_order"], [left, right])
        self.assertEqual(self.path.read_text("utf-8"), saved)


if __name__ == "__main__":
    unittest.main()

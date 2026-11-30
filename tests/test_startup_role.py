import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import app
import mcp_bridge
from registry import RuntimeRegistry


class StartupRoleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.root = Path(directory)
        self.registry = RuntimeRegistry(directory)
        self.registry.seed({"codex": {}})
        self.settings = {**app.room_settings, "custom_roles": []}
        self.roles_file = self.root / "roles.json"
        self.settings_file = self.root / "settings.json"
        for owner, key, value in (
            (app, "registry", self.registry),
            (app, "room_settings", self.settings),
            (app, "_event_loop", None),
            (app, "_settings_path", lambda: self.settings_file),
            (mcp_bridge, "_ROLES_FILE", self.roles_file),
            (mcp_bridge, "_roles", {}),
            (mcp_bridge, "_presence", {}),
            (mcp_bridge, "_activity_known", {}),
        ):
            self.enterContext(patch.object(owner, key, value))
        self.broadcast_settings = self.enterContext(patch.object(app, "broadcast_settings"))

    async def register(self, **fields):
        request = SimpleNamespace(json=AsyncMock(return_value={"base": "codex", **fields}))
        response = await app.register_agent(request)
        return response.status_code, json.loads(response.body)

    async def test_explicit_and_allocated_names_store_expected_role(self):
        mcp_bridge.set_role("c1", "Old role")

        status, named = await self.register(name="c1", role="  Team Lead  ")
        self.assertEqual((status, named["name"], named["role"]), (200, "c1", "Team Lead"))

        status, allocated = await self.register(role="team lead")
        self.assertEqual((status, allocated["name"], allocated["role"]), (200, "codex-2", "team lead"))
        self.assertEqual(json.loads(self.roles_file.read_text()), {"c1": "Team Lead", "codex-2": "team lead"})
        self.assertEqual(json.loads(self.settings_file.read_text())["custom_roles"], ["Team Lead"])
        self.broadcast_settings.assert_awaited_once()

    async def test_preset_and_unflagged_registration_do_not_add_custom_roles(self):
        mcp_bridge.set_role("c1", "Existing")
        status, named = await self.register(name="c1")
        self.assertEqual(status, 200)
        self.assertNotIn("role", named)
        self.assertEqual(mcp_bridge.get_role("c1"), "Existing")

        status, allocated = await self.register(role="rEVIEWER")
        self.assertEqual((status, mcp_bridge.get_role(allocated["name"])), (200, "rEVIEWER"))
        self.assertFalse(self.settings_file.exists())
        self.broadcast_settings.assert_not_awaited()

    async def test_invalid_role_does_not_allocate_identity(self):
        for invalid in ("", "one\ntwo", "x" * 21, None, 42):
            with self.subTest(invalid=invalid):
                status, _ = await self.register(name="c1", role=invalid)
                self.assertEqual(status, 400)
        self.assertEqual(self.registry.get_all_names(), [])
        self.assertFalse(self.roles_file.exists())

    async def test_role_write_failure_releases_name_and_restores_custom_roles(self):
        mcp_bridge.set_role("c1", "Existing")
        with patch.object(mcp_bridge, "_commit_roles", side_effect=OSError("locked")), self.assertLogs("app"):
            status, _ = await self.register(name="c1", role="Team Lead")
        self.assertEqual(status, 503)
        self.assertEqual(self.registry.get_all_names(), [])
        self.assertEqual(mcp_bridge.get_role("c1"), "Existing")
        self.assertEqual(json.loads(self.settings_file.read_text())["custom_roles"], [])
        self.broadcast_settings.assert_not_awaited()
        self.assertEqual(RuntimeRegistry(self.root).get_all_names(), [])

        status, _ = await self.register(name="c1", role="Team Lead")
        self.assertEqual(status, 200)
        self.assertEqual(mcp_bridge.get_role("c1"), "Team Lead")

    async def test_custom_roles_use_picker_limit(self):
        self.settings["custom_roles"] = [f"Custom {n}" for n in range(20)]
        status, _ = await self.register(role="Team Lead")
        self.assertEqual(status, 200)
        self.assertEqual(self.settings["custom_roles"], [f"Custom {n}" for n in range(1, 20)] + ["Team Lead"])

    async def test_startup_color_is_normalized_and_does_not_write_picker_preferences(self):
        self.settings["agent_colors"] = {"c1": "#ff0000"}
        status, named = await self.register(name="c1", role="Worker", color="#0022AF")
        self.assertEqual((status, named["role"], named["color"]), (200, "Worker", "#0022af"))
        self.assertEqual(self.registry.get_agent_config()["c1"]["color"], "#0022af")
        self.assertEqual(self.settings["agent_colors"], {"c1": "#ff0000"})

        self.registry.deregister("c1")
        status, fresh = await self.register(name="c1", color="#0000ff")
        self.assertEqual((status, fresh["color"]), (200, "#0000ff"))

        self.registry.deregister("c1")
        status, omitted = await self.register(name="c1")
        self.assertEqual((status, omitted["color"]), (200, "#888"))

    async def test_invalid_color_does_not_allocate_identity_or_save_role(self):
        for invalid in ("#abc", "#00112g", "blue", "＃001122", "#001１２２", None, 42):
            with self.subTest(invalid=invalid):
                status, _ = await self.register(name="c1", role="Worker", color=invalid)
                self.assertEqual(status, 400)
        self.assertEqual(self.registry.get_all_names(), [])
        self.assertFalse(self.roles_file.exists())

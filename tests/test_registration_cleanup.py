import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agents import AgentTrigger
import mcp_bridge
from registry import RuntimeRegistry


class RegistrationCleanupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.registry = RuntimeRegistry(self.root)
        self.registry.seed({"codex": {}, "claude": {}})
        self.agents = AgentTrigger(self.registry, self.root)
        self.roles = self.root / "roles.json"
        self.cursors = self.root / "mcp_cursors.json"
        for name, value in (("_roles", {}), ("_cursors", {}), ("_ROLES_FILE", None), ("_CURSORS_FILE", None)):
            self.enterContext(patch.object(mcp_bridge, name, value))

    def queue(self, identity, *, pending=True):
        folder = self.root / "identity_triggers" / identity
        folder.mkdir(parents=True)
        if pending:
            (folder / "wake.json").write_text('{"job_id": 6}', encoding="utf-8")
        return folder

    def state(self, *names):
        self.roles.write_text(json.dumps(dict.fromkeys(names, "Worker")), encoding="utf-8")
        self.cursors.write_text(json.dumps({name: {"general": 8} for name in names}), encoding="utf-8")

    def assert_names(self, *names):
        self.assertEqual(set(json.loads(self.roles.read_text("utf-8"))), set(names))
        self.assertEqual(set(json.loads(self.cursors.read_text("utf-8"))), set(names))
        self.assertEqual(set(mcp_bridge.get_all_roles()), set(names))
        self.assertEqual(set(mcp_bridge._cursors), set(names))

    def initialize(self):
        mcp_bridge.initialize_registration_storage(self.root, self.registry, self.agents)

    def test_startup_prunes_only_stale_folders_and_entries_and_is_idempotent(self):
        live = self.registry.register("codex", requested_name="live")
        sleeping = self.registry.register("claude", requested_name="sleeping")
        self.registry.deregister("sleeping", reclaimable=True)
        live_queue = self.queue(live["identity_id"])
        sleeping_queue = self.queue(sleeping["identity_id"])
        stale_queue = self.queue("unknown-fixture")
        empty_queue = self.queue("empty-fixture", pending=False)
        self.state("live", "sleeping", "stale")
        config = self.root / "config.local.toml"
        config.write_bytes(b"# operator owned\n")
        registry_file = self.root / "registry.json"
        original_registry = registry_file.read_bytes()

        with self.assertLogs("agents", level="INFO") as log:
            self.initialize()

        self.assertEqual(log.output, [
            "INFO:agents:Removed 2 stale identity trigger folders and dropped 1 trigger files",
        ])
        self.assertFalse(stale_queue.exists())
        self.assertFalse(empty_queue.exists())
        self.assertTrue((live_queue / "wake.json").is_file())
        self.assertTrue((sleeping_queue / "wake.json").is_file())
        self.assert_names("live", "sleeping")
        self.assertEqual(mcp_bridge._cursors["sleeping"], {"general": 8})
        self.assertEqual(mcp_bridge.get_role("sleeping"), "Worker")
        self.assertEqual(config.read_bytes(), b"# operator owned\n")
        self.assertEqual(registry_file.read_bytes(), original_registry)

        restarted = RuntimeRegistry(self.root)
        with patch("mcp_bridge.atomic_write_text") as write:
            mcp_bridge.initialize_registration_storage(self.root, restarted, AgentTrigger(restarted, self.root))
        write.assert_not_called()
        self.assert_names("live", "sleeping")

    def test_reclaimable_session_keeps_state_until_superseded(self):
        original = self.registry.register("codex", requested_name="old-name")
        queue = self.queue(original["identity_id"])
        self.state("old-name")
        self.initialize()

        self.registry.deregister("old-name", reclaimable=True)
        mcp_bridge.purge_identity("old-name")
        self.assertTrue((queue / "wake.json").exists())
        self.assert_names("old-name")

        self.registry.register("codex", requested_name="new-name")
        self.assertFalse(queue.exists())
        self.assert_names()

    def test_deregistration_removes_only_its_state_and_disallows_late_wakes(self):
        first = self.registry.register("codex")
        other = self.registry.register("claude")
        first_queue = self.queue(first["identity_id"])
        other_queue = self.queue(other["identity_id"])
        self.state("codex", "claude")
        self.initialize()
        unrelated = self.queue("unrelated")

        self.registry.deregister("codex")
        self.agents.trigger_sync("codex", identity_id=first["identity_id"])
        with patch.object(mcp_bridge, "registry", self.registry):
            mcp_bridge._update_cursor("codex", [{"id": 9}], "general", first)

        self.assertFalse(first_queue.exists())
        self.assertTrue((other_queue / "wake.json").exists())
        self.assertTrue((unrelated / "wake.json").exists())
        self.assert_names("claude")

    def test_claim_rename_keeps_the_same_identity_queue_and_moves_named_state(self):
        original = self.registry.register("codex")
        queue = self.queue(original["identity_id"])
        self.state("codex")
        self.initialize()
        with (patch.object(mcp_bridge, "registry", self.registry),
              patch.object(mcp_bridge, "_authenticated_instance", return_value=original),
              patch.object(mcp_bridge, "_touch_presence"),
              patch.object(mcp_bridge, "_renamed_from", set())):
            claimed = mcp_bridge.chat_claim("codex", name="renamed")

        self.assertEqual(json.loads(claimed)["confirmed_name"], "renamed")
        self.assertTrue((queue / "wake.json").exists())
        self.assert_names("renamed")

    def test_corruption_skips_cleanup_for_startup_and_later_retirements(self):
        live = self.registry.register("codex")
        living_queue = self.queue(live["identity_id"])
        unknown_queue = self.queue("unknown")
        self.state("codex", "unknown")
        path = self.root / "registry.json"
        data = json.loads(path.read_text("utf-8"))
        data["reclaimable"] = []
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertLogs("atomic_io", level="WARNING"):
            self.registry = RuntimeRegistry(self.root)
        self.agents = AgentTrigger(self.registry, self.root)

        with self.assertLogs("mcp_bridge", level="WARNING") as log:
            self.initialize()
        self.assertEqual(len(log.output), 1)
        self.registry.resolve_token(live["token"])
        self.registry.deregister("codex")

        self.assert_names("codex", "unknown")
        self.assertTrue((living_queue / "wake.json").exists())
        self.assertTrue((unknown_queue / "wake.json").exists())

    def test_unreadable_registry_leaves_all_cleanup_stores_intact(self):
        self.registry.register("codex")
        queue = self.queue("unknown")
        self.state("unknown")
        before = (self.roles.read_bytes(), self.cursors.read_bytes())
        with (patch.object(Path, "read_text", side_effect=PermissionError),
              self.assertLogs("registry", level="WARNING") as log,
              self.assertRaises(PermissionError)):
            RuntimeRegistry(self.root)
        self.assertEqual(len(log.output), 1)
        self.assertEqual(before, (self.roles.read_bytes(), self.cursors.read_bytes()))
        self.assertTrue((queue / "wake.json").exists())

    def test_missing_registry_with_existing_state_skips_cleanup(self):
        queue = self.queue("unknown")
        self.state("unknown")
        with self.assertLogs("mcp_bridge", level="WARNING") as log:
            self.initialize()
        self.assertEqual(len(log.output), 1)
        self.assert_names("unknown")
        self.assertTrue((queue / "wake.json").exists())

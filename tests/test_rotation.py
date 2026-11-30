import asyncio
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import app
from jobs import JobStore
import mcp_bridge
import rotation
from rotation import DAY, SERVER_OUTPUT, RotationLimits, ServerLogStream, maintain_logs
from store import MessageStore


NOW = 1_800_000_000


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.chat_path = self.root / "agentchattr_log.jsonl"
        self.jobs_path = self.root / "jobs.json"
        self.chat = MessageStore(str(self.chat_path))
        self.jobs = JobStore(str(self.jobs_path), message_store=self.chat)

    def add_chat(self, text, age=0, **fields):
        return self.chat.add("tester", text, timestamp=NOW - age * DAY, **fields)

    def job(self, status, age, body=""):
        with patch("jobs.time.time", return_value=NOW - age * DAY):
            return self.jobs.create(status, "job", "general", "tester", status=status, body=body)

    def read_archive(self, path, member):
        with zipfile.ZipFile(path) as archive:
            self.assertEqual(set(archive.namelist()), {member, "manifest.json"})
            manifest = json.loads(archive.read("manifest.json"))
            payload = archive.read(member)
        self.assertEqual(manifest["sha256"], hashlib.sha256(payload).hexdigest())
        return payload

    def test_chat_age_keeps_ids_and_pages_live_history_after_restart(self):
        old = self.add_chat("archive me", age=8)
        kept = [self.add_chat(f"live {idx}", age=idx) for idx in (3, 2, 1)]
        path = self.chat.rotate(RotationLimits(), NOW)
        self.assertRegex(path.name, r"^messages-\d{8}-\d{8}-000001\.zip$")
        self.assertEqual(json.loads(self.read_archive(path, "messages.jsonl")), old)
        self.assertEqual(self.chat.get_before(kept[-1]["id"], 1), ([kept[1]], True))

        chat = MessageStore(str(self.chat_path))
        self.assertEqual(chat.get_before(kept[1]["id"], 1), ([kept[0]], False))
        self.assertEqual(chat.archive_for_id(old["id"]), path)
        self.assertEqual(chat.add("tester", "next")["id"], kept[-1]["id"] + 1)

    def test_chat_size_archives_oldest_until_at_most_half_the_limit(self):
        limits = RotationLimits(max_bytes=1400)
        messages = [self.add_chat("🔧" * 100, age=age) for age in (3, 2, 1, 0)]
        path = self.chat.rotate(limits, NOW)
        archived = [json.loads(line) for line in self.read_archive(path, "messages.jsonl").splitlines()]
        self.assertEqual(archived, messages[:-1])
        self.assertEqual(self.chat.get_recent(), messages[-1:])
        self.assertLessEqual(self.chat_path.stat().st_size, limits.max_bytes // 2)

    def test_both_triggers_archive_old_and_trim_recent_chat(self):
        limits = RotationLimits(max_bytes=1300)
        messages = [self.add_chat("x" * 300, age=age) for age in (9, 4, 3, 2, 1)]
        path = self.chat.rotate(limits, NOW)
        self.assertEqual([json.loads(line) for line in self.read_archive(path, "messages.jsonl").splitlines()],
                         messages[:-1])
        self.assertEqual(self.chat.get_recent(), messages[-1:])

    def test_jobs_apply_both_triggers_and_keep_active_and_todo(self):
        todo = self.job("open", 30)
        active = self.job("done", 30, "a" * 900)
        older = self.job("archived", 8)
        newer = self.job("archived", 1, "x" * 900)
        path = self.jobs.rotate(RotationLimits(max_bytes=1300), NOW)
        records = json.loads(self.read_archive(path, "jobs.json"))
        self.assertEqual([job["id"] for job in records], [older["id"], newer["id"]])
        reloaded = JobStore(str(self.jobs_path))
        self.assertEqual({job["id"] for job in reloaded.list_all()}, {active["id"], todo["id"]})
        self.assertEqual(reloaded.archive_for_id(newer["id"]), path)
        self.assertGreater(reloaded.create("next", "job", "general", "tester")["id"], newer["id"])

    def test_age_uses_last_job_update_and_never_expires_operational_archives(self):
        recent = self.job("archived", 10)
        with patch("jobs.time.time", return_value=NOW):
            self.jobs.add_message(recent["id"], "tester", "fresh update")
        self.assertIsNone(self.jobs.rotate(RotationLimits(), NOW))
        old = self.job("archived", 10)
        job_zip = self.jobs.rotate(RotationLimits(), NOW)
        self.assertEqual(self.jobs.archive_for_id(old["id"]), job_zip)
        self.add_chat("old", age=10)
        chat_zip = self.chat.rotate(RotationLimits(), NOW)
        maintain_logs(self.root, RotationLimits(), NOW + 90 * DAY)
        self.assertTrue(job_zip.is_file())
        self.assertTrue(chat_zip.is_file())

    def test_failed_zip_verification_and_live_replace_leave_live_data_untouched(self):
        msg = self.add_chat("old", age=8)
        job = self.job("archived", 8)
        original_chat = self.chat_path.read_bytes()
        original_jobs = self.jobs_path.read_bytes()

        def bad_zip(path, *_):
            path.write_bytes(b"partial")
            raise zipfile.BadZipFile("fixture")

        with patch("rotation._verified_zip", side_effect=bad_zip):
            for store in (self.chat, self.jobs):
                with self.assertRaises(zipfile.BadZipFile):
                    store.rotate(RotationLimits(), NOW)
        with patch.object(self.chat, "_rewrite", side_effect=OSError("fixture")):
            with self.assertRaises(OSError):
                self.chat.rotate(RotationLimits(), NOW)
        self.assertEqual(self.chat_path.read_bytes(), original_chat)
        self.assertEqual(self.jobs_path.read_bytes(), original_jobs)
        self.assertEqual(self.chat.get_by_id(msg["id"]), msg)
        self.assertEqual(self.jobs.get(job["id"]), job)
        self.assertFalse(list((self.root / "archive").iterdir()))
        self.assertFalse(list(self.root.glob(".*.rotation")))
        self.assertIsNotNone(self.chat.rotate(RotationLimits(), NOW))

    def test_process_interruption_recovers_before_writes(self):
        self.add_chat("old", age=8)
        original = self.chat_path.read_bytes()
        with patch.object(self.chat, "_rewrite", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.chat.rotate(RotationLimits(), NOW)
        self.assertEqual(self.chat_path.read_bytes(), original)
        self.assertEqual(len(list((self.root / "archive").glob("*.zip"))), 1)
        chat = MessageStore(str(self.chat_path))
        self.assertEqual(chat.get_recent()[0]["text"], "old")
        self.assertFalse(list((self.root / "archive").iterdir()))

    def test_lookup_endpoints_and_mcp_name_the_archives(self):
        msg = self.add_chat("old", age=8)
        job = self.job("archived", 8)
        chat_zip = self.chat.rotate(RotationLimits(), NOW)
        job_zip = self.jobs.rotate(RotationLimits(), NOW)
        with patch.object(app, "store", self.chat), patch.object(app, "jobs", self.jobs), \
             patch.object(mcp_bridge, "store", self.chat), patch.object(mcp_bridge, "jobs", self.jobs):
            for response, path in ((asyncio.run(app.get_message(msg["id"])), chat_zip),
                                   (asyncio.run(app.get_job(job["id"])), job_zip)):
                self.assertEqual(response.status_code, 404)
                self.assertIn(path.name, json.loads(response.body)["error"])
            self.assertIn(job_zip.name, mcp_bridge.chat_read(job_id=job["id"]))

    def test_server_log_size_age_expiry_and_new_output(self):
        large = self.root / SERVER_OUTPUT[0]
        old = self.root / SERVER_OUTPUT[1]
        stdout, stderr = ServerLogStream(large), ServerLogStream(old)
        stdout.write("large" * 4)
        stderr.write("old\n")
        marker = old.with_name(f".{old.name}.started")
        os.utime(marker, (NOW - 8 * DAY, NOW - 8 * DAY))
        os.utime(old, (NOW - DAY, NOW - DAY))
        limits = RotationLimits(max_bytes=20)
        maintain_logs(self.root, limits, NOW)
        paths = sorted((self.root / "logs").glob("*.zip"))
        self.assertEqual(len(paths), 2)
        for log, output in ((large, b"large" * 4), (old, b"old")):
            path = next(path for path in paths if path.name.startswith(log.name))
            self.assertEqual(self.read_archive(path, log.name).strip(), output)
            self.assertFalse(log.exists())
        self.assertFalse(marker.exists())
        stdout.write("new")
        self.assertEqual(large.read_text(), "new")

        maintain_logs(self.root, limits, NOW + 30 * DAY)
        self.assertTrue(all(path.is_file() for path in paths))
        maintain_logs(self.root, limits, NOW + 31 * DAY)
        self.assertTrue(all(not path.exists() for path in paths))

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_windows_writer_handle_defers_rotation_without_losing_output(self):
        log = self.root / SERVER_OUTPUT[0]
        limits = RotationLimits(max_bytes=1)
        with log.open("w", encoding="utf-8") as writer:
            writer.write("first")
            writer.flush()
            maintain_logs(self.root, limits, NOW)
            self.assertTrue(log.is_file())
            writer.write(" second")
        maintain_logs(self.root, limits, NOW)
        path, = (self.root / "logs").glob("*.zip")
        self.assertEqual(self.read_archive(path, log.name), b"first second")

    def test_config_overrides_all_three_limits(self):
        config = {"rotation": {"max_bytes": 100, "max_days": 2, "server_retention_days": 5}}
        self.assertEqual(RotationLimits.from_config(config), RotationLimits(100, 2, 5))
        with self.assertRaisesRegex(ValueError, "max_bytes"):
            RotationLimits.from_config({"rotation": {"max_bytes": False}})

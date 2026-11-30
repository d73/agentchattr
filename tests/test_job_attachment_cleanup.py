import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import archive
from jobs import JobStore
from rotation import DAY, RotationLimits, job_expiry_journal
from store import MessageStore


class JobAttachmentCleanupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.chat = MessageStore(str(self.root / "data" / "messages.jsonl"))
        self.chat.upload_dir = self.root / "configured-uploads"
        self.chat.upload_dir.mkdir()
        self.jobs = JobStore(str(self.root / "data" / "jobs.json"), message_store=self.chat)

    def upload(self, name):
        path = self.chat.upload_dir / name
        path.write_bytes(b"fixture")
        return path

    def job(self, title="Job", status="open"):
        return self.jobs.create(title, "job", "general", "tester", status=status)["id"]

    def message(self, job_id, *names):
        return self.jobs.add_message(job_id, "tester", "fixture", attachments=[
            {"url": f"/uploads/{name}"} for name in names
        ])

    def test_permanent_delete_removes_all_unshared_uploads(self):
        first = self.upload("first.png")
        second = self.upload("second.txt")
        job_id = self.job(status="archived")
        self.message(job_id, first.name)
        self.message(job_id, second.name, first.name)

        with patch.object(Path, "unlink", autospec=True, side_effect=Path.unlink) as unlink:
            self.assertIsNotNone(self.jobs.delete(job_id))

        self.assertFalse(first.exists())
        self.assertFalse(second.exists())
        self.assertEqual(sum(call.args[0] == first for call in unlink.call_args_list), 1)

    def test_message_delete_keeps_uploads_shared_with_chat_and_jobs(self):
        unique = self.upload("unique.png")
        chat_shared = self.upload("chat.png")
        job_shared = self.upload("job.png")
        same_job_shared = self.upload("same-job.png")
        job_id = self.job()
        message = self.message(job_id, unique.name, chat_shared.name, job_shared.name, same_job_shared.name)
        self.chat.add("tester", "fixture", attachments=[{"url": f"/uploads/{chat_shared.name}"}])
        self.message(self.job(status="archived"), job_shared.name)
        self.message(job_id, same_job_shared.name)

        self.assertIsNotNone(self.jobs.delete_message(job_id, message["id"]))

        self.assertFalse(unique.exists())
        for path in (chat_shared, job_shared, same_job_shared):
            self.assertTrue(path.exists(), path)

    def test_imported_chat_and_job_messages_keep_shared_uploads(self):
        chat_shared = self.upload("imported-chat.png")
        job_shared = self.upload("imported-job.png")
        local_job = self.job()
        local_message = self.message(local_job, chat_shared.name, job_shared.name)
        source_chat = MessageStore(str(self.root / "source" / "messages.jsonl"))
        source_jobs = JobStore(str(self.root / "source" / "jobs.json"))
        source_chat.add("tester", "imported", attachments=[{"url": f"/uploads/{chat_shared.name}"}])
        source_job = source_jobs.create("Imported", "job", "general", "tester", status="archived")
        source_jobs.add_message(source_job["id"], "tester", "imported",
                                attachments=[{"url": f"/uploads/{job_shared.name}"}])
        exported = archive.build_export(source_chat, source_jobs, None, None)

        self.assertTrue(archive.import_archive(exported, self.chat, self.jobs, None, None, ["general"])["ok"])
        self.jobs.delete_message(local_job, local_message["id"])

        self.assertTrue(chat_shared.exists())
        self.assertTrue(job_shared.exists())

    def test_rotated_chat_and_closed_job_references_keep_shared_uploads(self):
        chat_shared = self.upload("rotated-chat.png")
        job_shared = self.upload("rotated-job.png")
        unique = self.upload("unique.png")
        local = self.job()
        target = self.message(local, chat_shared.name, job_shared.name, unique.name)
        archived = self.job(status="archived")
        self.message(archived, job_shared.name)
        with patch("store.time.time", return_value=1_800_000_000):
            self.chat.add("tester", "old chat", timestamp=1_700_000_000,
                          attachments=[{"url": f"/uploads/{chat_shared.name}"}])
        now = self.jobs.get(archived)["updated_at"] + 8 * DAY
        self.assertIsNotNone(self.chat.rotate(RotationLimits(), now))
        self.assertIsNotNone(self.jobs.rotate(RotationLimits(), now))

        self.assertIsNotNone(self.jobs.delete_message(local, target["id"]))

        self.assertTrue(chat_shared.exists())
        self.assertTrue(job_shared.exists())
        self.assertFalse(unique.exists())

    def test_unreadable_rotation_archive_keeps_uploads(self):
        upload = self.upload("uncertain.png")
        local = self.job()
        target = self.message(local, upload.name)
        archive_dir = self.root / "data" / "archive"
        archive_dir.mkdir()
        (archive_dir / "messages-20200101-20200101-000001.zip").write_bytes(b"broken")

        with self.assertLogs("jobs", "WARNING"):
            self.assertIsNotNone(self.jobs.delete_message(local, target["id"]))

        self.assertTrue(upload.exists())

    def test_save_failure_preserves_upload_and_message_for_retry(self):
        upload = self.upload("retained.png")
        job_id = self.job(status="archived")
        message = self.message(job_id, upload.name)
        with patch.object(self.jobs, "_save", side_effect=OSError("fixture save failure")):
            with self.assertRaises(OSError):
                self.jobs.delete_message(job_id, message["id"])
            with self.assertRaises(OSError):
                self.jobs.delete(job_id)

        self.assertEqual(self.jobs.get_messages(job_id)[0]["attachments"], message["attachments"])
        self.assertTrue(upload.exists())
        self.jobs.delete_message(job_id, message["id"])
        self.assertFalse(upload.exists())

    def test_outside_path_is_refused_and_missing_upload_is_tolerated(self):
        outside = self.root / "outside.png"
        outside.write_bytes(b"fixture")
        job_id = self.job(status="archived")
        self.message(job_id, "../outside.png", "../outside.png", "missing.png")

        with self.assertLogs("jobs", "WARNING") as logs:
            self.assertIsNotNone(self.jobs.delete(job_id))

        self.assertTrue(outside.exists())
        self.assertEqual(len(logs.output), 1)
        self.assertIn("Refused to delete unsafe Job attachment path", logs.output[0])

    def test_unlink_failure_is_logged_once_and_delete_stays_committed(self):
        blocked = self.chat.upload_dir / "blocked.png"
        blocked.mkdir()
        job_id = self.job(status="archived")
        self.message(job_id, blocked.name, blocked.name)

        with self.assertLogs("jobs", "WARNING") as logs:
            self.assertIsNotNone(self.jobs.delete(job_id))

        self.assertEqual(len(logs.output), 1)
        self.assertIn(blocked.name, logs.output[0])
        reopened = JobStore(str(self.root / "data" / "jobs.json"), message_store=self.chat)
        self.assertIsNone(reopened.get(job_id))

    def test_chat_message_delete_still_removes_its_upload(self):
        upload = self.upload("chat.png")
        message = self.chat.add("tester", "fixture", attachments=[{"url": f"/uploads/{upload.name}"}])

        self.assertEqual(self.chat.delete([message["id"]]), [message["id"]])
        self.assertFalse(upload.exists())

    def rotate_closed(self, *paths, written_at=1_800_000_000):
        with patch("jobs.time.time", return_value=written_at - 8 * DAY):
            self.message(self.job(status="archived"), *(path.name for path in paths))
        return self.jobs.rotate(RotationLimits(), written_at)

    def test_expiry_keeps_references_from_live_jobs_chat_and_surviving_zips(self):
        now = 1_800_000_000
        unique, live_job, live_chat, archived_job, archived_chat = (
            self.upload(name + ".png") for name in ("unique", "job", "chat", "job-zip", "chat-zip")
        )
        expired = self.rotate_closed(unique, live_job, live_chat, archived_job, archived_chat)
        surviving = self.rotate_closed(archived_job, written_at=now + DAY)
        self.message(self.job(), live_job.name)
        self.chat.add("tester", "live", timestamp=now,
                      attachments=[{"url": f"/uploads/{live_chat.name}"}])
        self.chat.add("tester", "archived", timestamp=now - 8 * DAY,
                      attachments=[{"url": f"/uploads/{archived_chat.name}"}])
        chat_zip = self.chat.rotate(RotationLimits(), now)

        with self.assertLogs("jobs", "WARNING") as logs:
            self.jobs.expire_archives(now + 30 * DAY)

        self.assertFalse(expired.exists())
        self.assertFalse(unique.exists())
        self.assertFalse(job_expiry_journal(expired).exists())
        self.assertIn("1 uploads removed", logs.output[-1])
        for path in (live_job, live_chat, archived_job, archived_chat, surviving, chat_zip):
            self.assertTrue(path.exists(), path)

    def test_expiry_retries_after_interruption_and_rescans_new_references(self):
        now = 1_800_000_000
        orphan = self.upload("orphan.png")
        shared = self.upload("now-shared.txt")
        archive = self.rotate_closed(orphan, shared)
        journal = job_expiry_journal(archive)
        with patch.object(self.jobs, "_finish_archive_expiry", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.jobs.expire_archives(now + 30 * DAY)
        self.assertFalse(archive.exists())
        self.assertTrue(journal.is_file())
        self.assertTrue(orphan.is_file())
        self.message(self.job(), shared.name)

        reopened = JobStore(str(self.root / "data" / "jobs.json"), message_store=self.chat)
        with self.assertLogs("jobs", "INFO") as logs:
            reopened.expire_archives(now + 30 * DAY)
        self.assertIn("1 uploads removed", logs.output[-1])
        self.assertFalse(journal.exists())
        self.assertFalse(orphan.exists())
        self.assertTrue(shared.is_file())

    def test_uncertain_references_or_unlink_failure_defer_cleanup(self):
        now = 1_800_000_000
        first, second = self.upload("first.png"), self.upload("second.png")
        archive = self.rotate_closed(first, second)
        journal = job_expiry_journal(archive)
        bad_chat_archive = archive.with_name("messages-20200101-20200101-000001.zip")
        bad_chat_archive.write_bytes(b"invalid")

        with self.assertLogs("jobs", "WARNING"):
            self.jobs.expire_archives(now + 30 * DAY)
        self.assertFalse(archive.exists())
        self.assertTrue(all(path.is_file() for path in (first, second, journal)))
        bad_chat_archive.unlink()
        unlink = Path.unlink

        def fail_second(path, *args, **kwargs):
            if path == second:
                raise PermissionError("fixture")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", autospec=True, side_effect=fail_second), self.assertLogs("jobs", "WARNING"):
            self.jobs.expire_archives(now + 30 * DAY)
        self.assertFalse(first.exists())
        self.assertTrue(second.is_file())
        self.assertTrue(journal.is_file())

        self.jobs.expire_archives(now + 30 * DAY)
        self.assertFalse(second.exists())
        self.assertFalse(journal.exists())

    def test_zip_unlink_failure_keeps_upload_until_expiry_succeeds(self):
        now = 1_800_000_000
        upload = self.upload("retained.png")
        archive = self.rotate_closed(upload)
        journal = job_expiry_journal(archive)
        unlink = Path.unlink

        def fail_archive(path, *args, **kwargs):
            if path == archive:
                raise PermissionError("fixture")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", autospec=True, side_effect=fail_archive), self.assertLogs("jobs", "WARNING"):
            self.jobs.expire_archives(now + 30 * DAY)
        self.assertTrue(all(path.is_file() for path in (upload, archive, journal)))

        self.jobs.expire_archives(now + 30 * DAY)
        self.assertFalse(any(path.exists() for path in (upload, archive, journal)))

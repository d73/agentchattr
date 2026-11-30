import asyncio
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import app
import archive
from jobs import JobStore
from store import MessageStore


class JobLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "jobs.json"
        self.jobs = JobStore(self.path)

    def create(self, **fields):
        return self.jobs.create("Work", "job", "general", "operator", **fields)

    def emit(self, job, event, *, actor_kind="human", operation_id=None, **details):
        return self.jobs.transition_job(
            job["id"], event, actor=f"verified-{actor_kind}", actor_kind=actor_kind,
            expected_uid=job["uid"], expected_version=job["lifecycle"]["version"],
            operation_id=operation_id or f"{event}-{job['lifecycle']['version']}", **details,
        )

    def test_migration_preserves_legacy_meaning_and_persisted_order(self):
        records = [
            {"id": 6, "uid": "todo-uid", "status": "open", "sort_order": 3, "messages": []},
            {"id": 7, "uid": "active-uid", "status": "done", "sort_order": 5, "messages": [{"text": "old"}]},
            {"id": 8, "uid": "closed-uid", "status": "archived", "sort_order": 2, "messages": []},
            {"id": 9, "sort_order": 8, "messages": []},
        ]
        original = (json.dumps(records, indent=2).replace("\n", "\r\n") + "\r\n").encode("utf-8")
        self.path.write_bytes(original)
        backup = self.path.with_name("jobs.json.pre-lifecycle")
        with self.assertLogs("jobs", "INFO") as logs:
            self.jobs = JobStore(self.path)
        self.assertIn(str(backup), logs.output[0])
        self.assertEqual(backup.read_bytes(), original)
        expected = [("open", "core.todo"), ("done", "core.active"), ("archived", "core.closed"), ("open", "core.todo")]
        self.assertEqual([(job["status"], job["lifecycle"]["core_id"]) for job in self.jobs.list_all()], expected)
        active = self.jobs.get(7)
        self.assertEqual((active["uid"], active["sort_order"], active["messages"]), ("active-uid", 5, [{"text": "old"}]))
        self.assertIsNone(self.jobs.get(8)["lifecycle"]["close_outcome"])
        self.assertTrue(self.jobs.get(9)["uid"])
        self.assertTrue(all("status" not in job for job in json.loads(self.path.read_text(encoding="utf-8"))))
        with patch("jobs.atomic_write_text") as write:
            self.assertEqual(JobStore(self.path).list_all(), self.jobs.list_all())
        write.assert_not_called()
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(self.create()["id"], 10)

    def test_migration_keeps_original_backup_when_retrying_after_save_failure(self):
        original = b'[{"id": 1, "status": "open"}]\n'
        self.path.write_bytes(original)
        backup = self.path.with_name("jobs.json.pre-lifecycle")
        with patch("jobs.atomic_write_text", side_effect=OSError("save denied")):
            with self.assertRaises(OSError):
                JobStore(self.path)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(backup.read_bytes(), original)
        # Another save of the legacy store must not replace the original rollback point.
        self.path.write_bytes(b'[{"id": 1, "status": "done"}]\n')
        self.assertEqual(JobStore(self.path).get(1)["lifecycle"]["core_id"], "core.active")
        self.assertEqual(backup.read_bytes(), original)

    def test_failed_backup_leaves_legacy_store_unchanged(self):
        original = b'[{"id": 1, "status": "open"}]\n'
        self.path.write_bytes(original)
        with patch("jobs.write_backup_once", side_effect=OSError("backup denied")):
            with self.assertRaises(OSError):
                JobStore(self.path)
        self.assertEqual(self.path.read_bytes(), original)

    def test_migration_does_not_replace_file_with_unknown_status(self):
        original = json.dumps([{"id": 1, "status": "unknown"}])
        self.path.write_text(original, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unknown Job status"):
            JobStore(self.path)
        self.assertEqual(self.path.read_text(encoding="utf-8"), original)

    def test_loads_legacy_workflow_job_as_manual_without_rewriting(self):
        job = self.create(assignee="worker", status="done")
        metadata = {"legacy_provider": {"event": "message-recorded"}}
        self.jobs.add_message(job["id"], "worker", "Historical reply", archived_metadata=metadata)
        records = json.loads(self.path.read_bytes())
        record = records[0]
        record["lifecycle"].update(managed_by="legacy-provider", stage_id="legacy.in_progress",
                                   flags=["attention"], version=9)
        record["_legacy_provider_state"] = {"dispatch": "retired"}
        record["lifecycle_events"] = [{"operation_id": "old-operation", "event": "legacy_event"}]
        original = json.dumps(records).encode()
        self.path.write_bytes(original)

        restored_jobs = JobStore(self.path)
        restored = restored_jobs.list_all()[0]
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual((restored["id"], restored["uid"], restored["assignee"], restored["status"]),
                         (job["id"], job["uid"], "worker", "done"))
        self.assertEqual(restored["lifecycle"], dict(record["lifecycle"], managed_by="manual", stage_id=None))
        self.assertNotIn("_legacy_provider_state", restored)
        self.assertEqual(restored["lifecycle_events"], record["lifecycle_events"])
        self.assertEqual(restored["messages"], record["messages"])
        closed = restored_jobs.update_status(job["id"], "archived")
        self.assertEqual(closed["lifecycle"]["version"], 10)
        self.assertEqual(closed["lifecycle"]["close_outcome"], "completed")

    def test_legacy_workflow_normalization_still_rejects_invalid_core_flags_and_version(self):
        self.create()
        records = json.loads(self.path.read_bytes())
        state = records[0]["lifecycle"]
        for changes, error in (
            ({"core_id": "legacy.invalid"}, "core state"),
            ({"flags": ["attention", "attention"]}, "flags or version"),
            ({"flags": ["unknown"]}, "flags or version"),
            ({"version": True}, "flags or version"),
            ({"version": -1}, "flags or version"),
        ):
            with self.subTest(changes=changes):
                records[0]["lifecycle"] = dict(state, managed_by="legacy-provider",
                                               stage_id="legacy.draft", **changes)
                original = json.dumps(records).encode()
                self.path.write_bytes(original)
                with self.assertRaisesRegex(ValueError, error):
                    JobStore(self.path)
                self.assertEqual(self.path.read_bytes(), original)

    def test_reopen_requires_approval_reason_and_exact_version(self):
        job = self.create()
        started = self.emit(job, "start", actor_kind="human")
        self.assertIsNone(self.emit(job, "cancel", actor_kind="human"))
        closed = self.emit(started, "complete", actor_kind="human")
        self.assertIsNone(self.jobs.update_status(job["id"], "done"))
        self.assertIsNone(self.emit(closed, "reopen", actor_kind="human", reason="Approved scope"))
        self.assertIsNone(self.emit(closed, "reopen", actor_kind="human", approved_reopen=True, reason="  "))
        args = {"actor_kind": "human", "operation_id": "reopen-1", "approved_reopen": True, "reason": "Correct label"}
        reopened = self.emit(closed, "reopen", **args)
        self.assertEqual(reopened["lifecycle"]["core_id"], "core.active")
        self.assertIsNone(reopened["lifecycle"]["close_outcome"])
        self.assertIsNone(self.jobs.delete(job["id"]))
        self.jobs = JobStore(self.path)
        self.assertEqual(self.emit(closed, "reopen", **args), reopened)
        self.assertEqual(self.jobs.get(job["id"])["lifecycle_events"][-1]["reason"], "Correct label")
        with self.assertRaisesRegex(ValueError, "already used"):
            self.emit(closed, "reopen", **dict(args, reason="different request"))
        self.assertIsNone(self.emit(closed, "reopen", **dict(args, operation_id="reopen-2")))

    def test_cancelled_job_cannot_reopen_and_only_closed_can_be_deleted(self):
        job = self.create()
        self.assertIsNone(self.jobs.delete(job["id"]))
        cancelled = self.jobs.update_status(job["id"], "archived")
        self.assertEqual(cancelled["lifecycle"]["close_outcome"], "cancelled")
        self.assertIsNone(self.emit(cancelled, "reopen", actor_kind="human", approved_reopen=True, reason="Retry"))
        self.assertIsNotNone(self.jobs.delete(job["id"]))

    def test_write_failure_preserves_state_and_audit(self):
        job = self.create()
        callback = Mock()
        self.jobs.on_change(callback)
        original = self.path.read_bytes()
        with patch("jobs.atomic_write_text", side_effect=OSError("denied")):
            with self.assertRaises(OSError):
                self.emit(job, "start", actor_kind="human")
        self.assertEqual(self.jobs.get(job["id"]), job)
        self.assertEqual(self.path.read_bytes(), original)
        callback.assert_not_called()
        self.assertIsNotNone(self.emit(job, "start", actor_kind="human"))

    def test_proposal_acceptance_uses_first_message_and_is_idempotent(self):
        messages = MessageStore(self.root / "messages.jsonl")
        proposal = messages.add("proposal-writer", "The draft", "job_proposal", sender_kind="agent",
                                sender_identity="stable-writer")
        request = Mock(json=AsyncMock(return_value={"title": "Job", "anchor_msg_id": proposal["id"]}))
        with patch.multiple(app, jobs=self.jobs, store=messages, _broadcast=AsyncMock()):
            first = asyncio.run(app.create_job(request))
            second = asyncio.run(app.create_job(request))
            self.jobs.update_status(first["id"], "archived")
            self.jobs.delete(first["id"])
            removed = asyncio.run(app.create_job(request))
        self.assertEqual(first, second)
        self.assertIsNone(first["lifecycle"]["stage_id"])
        self.assertEqual(first["proposal_author_identity"], "stable-writer")
        self.assertEqual(first["assignee"], "")
        self.assertEqual(removed.status_code, 409)
        self.assertEqual(self.jobs.list_all(), [])
        self.assertEqual(sum(msg["type"] == "job_created" for msg in messages.get_recent()), 1)

    def test_archive_preserves_proposal_and_audit_without_replaying_operations(self):
        source_messages = MessageStore(self.root / "source.jsonl")
        source = source_messages.add("writer", "Proposal", "job_proposal", sender_kind="agent",
                                     sender_identity="writer-id")
        metadata = {"legacy_provider": {"source_msg_id": source["id"], "event": "decision-recorded"}}
        decision = source_messages.add("writer", "Recorded decision", "decision", metadata=metadata)
        job = self.create(anchor_msg_id=source["id"], from_proposal=True, proposal_author="writer",
                          proposal_author_identity="writer-id", assignee="worker")
        job = self.emit(job, "cancel")
        reply = self.jobs.add_message(job["id"], "worker", "Historical reply", sender_identity="sender-id",
                                      recipient_identity="recipient-id", archived_metadata=metadata)
        blob = archive.build_export(source_messages, self.jobs, None, None)
        legacy_zip = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(blob)) as current, zipfile.ZipFile(legacy_zip, "w") as legacy:
            for filename in current.namelist():
                payload = current.read(filename)
                if filename == "jobs.json":
                    jobs = json.loads(payload)
                    jobs[0]["lifecycle"].update(managed_by="legacy-provider", stage_id="legacy.cancelled")
                    payload = json.dumps(jobs).encode()
                legacy.writestr(filename, payload)

        target_messages = MessageStore(self.root / "target.jsonl")
        target_messages.add("person", "Already here")
        target_jobs = JobStore(self.root / "target-jobs.json")
        report = archive.import_archive(legacy_zip.getvalue(), target_messages, target_jobs, None, None, ["general"])
        imported = target_jobs.list_all()[0]
        self.assertEqual(report["sections"]["jobs"]["created"], 1)
        self.assertEqual(imported["uid"], job["uid"])
        self.assertEqual((imported["status"], imported["assignee"]), ("archived", "worker"))
        self.assertEqual(imported["lifecycle"]["close_outcome"], "cancelled")
        self.assertEqual(imported["lifecycle"]["managed_by"], "manual")
        self.assertIsNone(imported["lifecycle"]["stage_id"])
        self.assertEqual(imported["lifecycle"]["version"], 0)
        self.assertEqual(imported["proposal_author_identity"], "writer-id")
        self.assertEqual(target_messages.get_by_id(imported["anchor_msg_id"])["uid"], source["uid"])
        self.assertNotIn("lifecycle_events", imported)
        self.assertEqual(imported["imported_lifecycle_events"], job["lifecycle_events"])
        restored_decision = next(msg for msg in target_messages.get_recent() if msg["uid"] == decision["uid"])
        self.assertEqual((restored_decision["text"], restored_decision["metadata"]), ("Recorded decision", metadata))
        self.assertEqual(imported["messages"], [{key: value for key, value in reply.items() if key != "job_id"}])

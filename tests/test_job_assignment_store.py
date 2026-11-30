import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from job_lifecycle import ACTIVE, TODO
from jobs import MAX_JOB_BODY_LENGTH, AssignmentConflict, JobStore


class JobAssignmentStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "jobs.json"
        self.jobs = JobStore(self.path)

    def assign(self, job_id=None, *, identity="worker-id", name="worker", **overrides):
        fields = {
            "channel": "team",
            "assigned_by": "leader",
            "assigned_by_identity_id": "leader-id",
            "assignee_identity_id": identity,
            "assignee_name": name,
            "instructions": "Implement the bounded task.",
            "title": "New task" if job_id is None else None,
        }
        return self.jobs.assign(job_id, **(fields | overrides))

    def decide(self, operation, job, *, identity="worker-id", channel="team", **kwargs):
        return operation(job["id"], job["assignment"]["assignment_id"],
                         assignee_identity_id=identity, channel=channel, **kwargs)

    def test_fresh_assignment_and_failed_create_are_single_writes(self):
        with patch.object(self.jobs, "_save", side_effect=OSError("disk unavailable")), self.assertRaises(OSError):
            self.assign()
        self.assertEqual(self.jobs.list_all(), [])
        self.assertFalse(self.path.exists())
        with patch.object(self.jobs, "_save", wraps=self.jobs._save) as save:
            job = self.assign()
        save.assert_called_once_with()
        self.assertEqual(job["id"], 1)
        self.assertEqual(job["assignee"], "worker")
        self.assertEqual(job["lifecycle"]["core_id"], TODO)
        assignment_id = job["assignment"]["assignment_id"]
        invitation = job["messages"][0]
        self.assertEqual(invitation["uid"], assignment_id)
        self.assertEqual(invitation["recipient"], "worker")
        self.assertEqual(invitation["recipient_identity"], "worker-id")
        self.assertEqual(invitation["sender_identity"], "leader-id")
        self.assertEqual(JobStore(self.path).pending_assignment_deliveries(), [
            {"job_id": job["id"], "channel": "team", "recipient_identity": "worker-id", "uid": assignment_id},
        ])

    def test_accept_persists_one_work_message_and_lost_result_can_be_retried(self):
        assigned = self.assign()
        changes = []
        self.jobs.on_change(lambda action, data: changes.append(action))
        with patch.object(self.jobs, "_save", wraps=self.jobs._save) as save:
            accepted = self.decide(self.jobs.accept, assigned)
            replayed = self.decide(self.jobs.accept, assigned)
        save.assert_called_once_with()
        self.assertEqual(changes, ["update", "message"])
        self.assertEqual(accepted, replayed)
        self.assertEqual(accepted["lifecycle"]["core_id"], ACTIVE)
        self.assertEqual(accepted["lifecycle"]["version"], 1)
        dispatch = accepted["assignment"]["dispatch_id"]
        self.assertEqual(accepted["assignment"]["state"], "accepted")
        self.assertEqual(accepted["lifecycle_events"][-1]["operation_id"], dispatch)
        self.assertEqual(accepted["lifecycle_events"][-1]["actor"], "worker-id")
        self.assertEqual([message["uid"] for message in accepted["messages"]],
                         [assigned["assignment"]["assignment_id"], dispatch])
        self.assertEqual(accepted["messages"][1]["text"], accepted["assignment"]["instructions"])
        self.assertEqual(accepted["messages"][1]["recipient"], "worker")
        self.assertEqual(accepted["messages"][1]["recipient_identity"], "worker-id")
        self.jobs = JobStore(self.path)
        self.assertEqual(self.jobs.pending_assignment_deliveries(), [])
        self.assertEqual(self.decide(self.jobs.accept, assigned), accepted)

    def test_accept_write_failure_keeps_invitation_pending(self):
        job = self.assign()
        original = self.path.read_bytes()
        changes = []
        self.jobs.on_change(lambda action, data: changes.append(action))
        with patch.object(self.jobs, "_save", side_effect=OSError("disk unavailable")), self.assertRaises(OSError):
            self.decide(self.jobs.accept, job)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.jobs.get(job["id"]), job)
        self.assertEqual(len(self.jobs.pending_assignment_deliveries()), 1)
        self.assertEqual(changes, [])
        self.assertEqual(self.decide(self.jobs.accept, job)["lifecycle"]["core_id"], ACTIVE)

    def test_only_current_bound_identity_can_decline_then_reassign(self):
        job = self.assign()
        self.assertIsNone(self.decide(self.jobs.accept, job, channel="elsewhere"))
        for decision in (self.jobs.accept, self.jobs.decline):
            with self.assertRaises(AssignmentConflict):
                self.decide(decision, job, identity="reused-worker-display-name")
        declined = self.decide(self.jobs.decline, job, reason="  Busy today  ")
        self.assertEqual(declined["lifecycle"]["core_id"], TODO)
        self.assertEqual(declined["assignment"]["decline_reason"], "Busy today")
        self.assertIsNone(declined["assignment"]["dispatch_id"])
        self.assertEqual(self.jobs.pending_assignment_deliveries(), [])
        self.assertEqual(self.decide(self.jobs.decline, job), declined)
        self.jobs = JobStore(self.path)
        replacement = self.assign(job["id"], identity="next-worker-id")
        self.assertNotEqual(replacement["assignment"]["assignment_id"], job["assignment"]["assignment_id"])
        self.assert_old_invitation_conflicts(job)
        accepted = self.decide(self.jobs.accept, replacement, identity="next-worker-id")
        self.assertEqual(accepted["messages"][-1]["recipient_identity"], "next-worker-id")

    def test_existing_assignment_retry_returns_one_invitation(self):
        manual = self.jobs.create("Task", "job", "team", "operator")
        with self.assertRaises(AssignmentConflict):
            self.assign(manual["id"], assigned_by="operator")
        assigned = self.assign()
        with patch.object(self.jobs, "_save") as save:
            self.assertEqual(self.assign(assigned["id"]), assigned)
        save.assert_not_called()
        self.assertEqual(len(assigned["messages"]), 1)
        self.assertIsNone(self.assign(assigned["id"], channel="elsewhere"))
        with self.assertRaises(ValueError):
            self.assign(assigned["id"], instructions="x" * (MAX_JOB_BODY_LENGTH + 1))

    def test_reassignment_requires_the_original_creator_identity(self):
        job = self.assign()
        self.jobs = JobStore(self.path)
        with self.assertRaises(AssignmentConflict):
            self.assign(job["id"], assigned_by_identity_id="unrelated-agent", assigned_by="leader")
        replacement = self.assign(job["id"], identity="other-worker", assigned_by="renamed-leader")
        self.assertEqual(replacement["assignment"]["assigned_by_identity_id"], "leader-id")
        self.assertEqual(replacement["assignment"]["assigned_by"], "renamed-leader")
        self.assertEqual(len(replacement["messages"]), 2)

    def test_accept_and_decline_race_has_one_winner(self):
        assigned = self.assign()
        ready = Barrier(2)

        def decide(operation):
            ready.wait(timeout=5)
            try:
                return self.decide(operation, assigned)["assignment"]["state"]
            except AssignmentConflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as executor:
            calls = [executor.submit(decide, operation) for operation in (self.jobs.accept, self.jobs.decline)]
            results = [call.result(timeout=5) for call in calls]

        self.assertEqual(results.count("conflict"), 1)
        job = JobStore(self.path).get(assigned["id"])
        accepted = job["assignment"]["state"] == "accepted"
        self.assertIn(job["assignment"]["state"], results)
        self.assertEqual(job["lifecycle"]["core_id"], ACTIVE if accepted else TODO)
        self.assertEqual(len(job["messages"]), 2 if accepted else 1)

    def test_manual_job_controls_remain_usable(self):
        assigned = self.assign()
        self.jobs.update_assignee(assigned["id"], "other")
        self.assertEqual(self.jobs.pending_assignment_deliveries(), [])
        self.jobs.update_assignee(assigned["id"], "worker")
        self.assert_old_invitation_conflicts(assigned)
        moved = self.jobs.update_status(assigned["id"], "done")
        self.assertEqual(moved["lifecycle"]["core_id"], ACTIVE)
        with self.assertRaises(AssignmentConflict):
            self.assign(assigned["id"])

        pending = self.assign()
        started = self.jobs.update_status(pending["id"], "done")
        self.assertEqual(started["assignment"]["state"], "declined")
        self.jobs.update_status(pending["id"], "open")
        self.assertEqual(self.jobs.pending_assignment_deliveries(), [])
        self.jobs = JobStore(self.path)
        self.assert_old_invitation_conflicts(pending)

    def assert_old_invitation_conflicts(self, job):
        for decision in (self.jobs.accept, self.jobs.decline):
            with self.assertRaises(AssignmentConflict):
                self.decide(decision, job)

    def test_concurrent_accepts_return_the_same_dispatch(self):
        assigned = self.assign()
        ready = Barrier(2)

        def accept():
            ready.wait(timeout=5)
            return self.decide(self.jobs.accept, assigned)["assignment"]["dispatch_id"]

        with ThreadPoolExecutor(max_workers=2) as executor:
            calls = [executor.submit(accept) for _ in range(2)]
            dispatch, retry = [call.result(timeout=5) for call in calls]

        self.assertEqual(dispatch, retry)
        job = JobStore(self.path).get(assigned["id"])
        self.assertEqual([message["uid"] for message in job["messages"]],
                         [assigned["assignment"]["assignment_id"], dispatch])

"""Job store — bounded work conversations with threaded messages."""

import json
import logging
import os
import re
import sqlite3
from atomic_io import atomic_write_text, write_backup_once
import time
import threading
import uuid
from copy import deepcopy
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from attachment_storage import upload_references
from job_lifecycle import ACTIVE, AGENT_CLOSE_KINDS, CLOSED, LEGACY_STATUS, TODO, core_status
from job_lifecycle import new_lifecycle, next_lifecycle, read_lifecycle, validate_lifecycle
from job_reopen import ReopenConflict, create_request, record_decision
from job_watchdog import WatchdogConflict, eligible, public_state, reset_state
from rotation import (
    ARCHIVE_READ_ERRORS, DAY, JOB_ARCHIVE_NAME, archive_entries, archive_records,
    archived_attachment_messages, archived_id, check_archive_unchanged, eligible_job_archives,
    job_expiry_journal, open_regular_file, recover_rotation, regular_file, rotation_pending,
)

if TYPE_CHECKING:
    from store import MessageStore

log = logging.getLogger(__name__)

MAX_JOB_BODY_LENGTH = 1000
MAX_ASSIGNMENT_SUMMARY_LENGTH = 200

_PUBLIC_JOB_FIELDS = frozenset({
    "id", "uid", "type", "title", "body", "status", "lifecycle", "channel",
    "created_by", "assignee", "waiting_on", "anchor_msg_id", "source_msg_id", "messages",
    "created_at", "updated_at", "sort_order", "proposal_writer", "proposal_author",
    "proposal_author_identity", "lifecycle_events", "imported_lifecycle_events", "reopen_requests", "assignment",
    "waiting_on_events",
})


def normalize_waiting_on(value: str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        name = value.strip().lower()
        if re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?", name):
            return "Derek" if name == "derek" else name
    raise ValueError("waiting_on must be an agent chat ID, Derek, or null")


class AssignmentConflict(ValueError):
    """The Job no longer allows the requested assignment decision."""


def authorize_assigning_leader(job, actor, is_leader):
    """Require the active Leader registration that assigned this Job."""
    assignment = job.get("assignment")
    if not assignment:
        raise AssignmentConflict("Job was not assigned through job_assign; ask Derek to use the web UI.")
    assigner = assignment["assigned_by"]
    if actor["name"] != assigner:
        raise AssignmentConflict(f"Only the leader who assigned this Job can do that; ask {assigner} or Derek.")
    if not is_leader:
        raise AssignmentConflict("An active registration with the Leader role is required; ask Derek.")


def _waiting_on_history(job, waiting_on, actor, role, now):
    entry = {"time": now, "actor_identity_id": actor["identity_id"], "actor_name": actor["name"],
             "actor_role": role, "old": job.get("waiting_on"), "new": waiting_on}
    return [*job.get("waiting_on_events", []), entry]


class JobStore:
    def __init__(self, path: str, *, history_next_id: Callable[[], int] | None = None,
                 message_store: "MessageStore | None" = None):
        self._path = Path(path)
        self._message_store = message_store
        self._path.parent.mkdir(parents=True, exist_ok=True)
        recover_rotation(self._path, self._path.parent / "archive")
        self._id_path = self._path.with_name(self._path.name + ".next-id")
        self._jobs: list[dict] = []
        self._next_id = 1
        self._lock = threading.Lock()
        self._callbacks: list = []  # (action, job) on any change
        has_marker = self._id_path.exists()
        if has_marker:
            try:
                marker = int(self._id_path.read_text(encoding="utf-8"))
                if marker < 1:
                    raise ValueError("next ID must be positive")
                self._next_id = max(self._next_id, marker)
            except (OSError, ValueError) as exc:
                raise ValueError(f"Cannot read Job ID marker {self._id_path.resolve()}: {exc}") from exc
        self._load()
        if not has_marker and history_next_id is not None:
            self._next_id = max(self._next_id, history_next_id())
            atomic_write_text(self._id_path, str(self._next_id))

    def _load(self):
        if not self._path.exists():
            return
        try:
            original = self._path.read_bytes()
            raw = json.loads(original.decode("utf-8"))
            if not isinstance(raw, list):
                raise ValueError("expected a JSON list of jobs")
            migrated = False
            legacy_format = False
            for job in raw:
                if not isinstance(job, dict):
                    raise ValueError("expected a Job record")
                legacy = job.get("status")
                if "lifecycle" not in job:
                    core = core_status(job.get("status", "open"))
                    if core is None:
                        raise ValueError(f"unknown Job status: {legacy!r}")
                    job["lifecycle"] = new_lifecycle(core)
                    migrated = True
                    legacy_format = True
                job["lifecycle"] = read_lifecycle(job["lifecycle"])
                canonical = job["lifecycle"]["core_id"]
                if "status" in job:
                    if core_status(legacy) != canonical:
                        raise ValueError("conflicting Job status and lifecycle state")
                    migrated = True
                    legacy_format = True
                if not isinstance(job.get("uid"), str) or not job["uid"]:
                    job["uid"] = str(uuid.uuid4())
                    migrated = True
                job["status"] = LEGACY_STATUS[canonical]
            self._jobs = raw
            self._next_id = max(self._next_id, max((job["id"] for job in raw), default=0) + 1)
            reordered = self._ensure_sort_orders_locked()
            if legacy_format:
                backup = self._path.with_name(self._path.name + ".pre-lifecycle")
                if write_backup_once(backup, original):
                    log.info("Preserved pre-lifecycle Job format at %s", backup)
            if migrated or reordered:
                self._save()
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Cannot load jobs from {self._path.resolve()}: {exc}. The file was not changed.") from exc

    def _save(self):
        try:
            atomic_write_text(self._path, self._archive_job_lines(self._jobs))
        except OSError as exc:
            raise OSError(exc.errno, f"Could not save jobs: {exc}", str(self._path.resolve())) from exc

    def archive_for_id(self, job_id):
        with self._lock:
            return archived_id(self._path.parent / "archive", "jobs", job_id)

    def resolve_message(self, job_id, index, resolution):
        with self._lock:
            job = next((job for job in self._jobs if job["id"] == job_id), None)
            if job is None:
                return None
            messages = job["messages"]
            if not 0 <= index < len(messages):
                raise IndexError(index)
            message = {**messages[index], "resolved": resolution}
            updated = [*messages]
            updated[index] = message
            self._save_job_update_locked(job, {"messages": updated, "updated_at": time.time()})
            return message.get("sender_identity"), job.get("channel", "general")

    def rotate(self, limits, now):
        with self._lock:
            recover_rotation(self._path, self._path.parent / "archive")
            if not self._path.is_file():
                return None
            cutoff = now - limits.max_days * DAY
            eligible = sorted(
                (job for job in self._jobs if job["lifecycle"]["core_id"] == CLOSED),
                key=lambda job: (self._last_update(job) or 0, job["id"]),
            )
            archived = [job for job in eligible
                        if (updated := self._last_update(job)) is not None and updated < cutoff]
            ids = {job["id"] for job in archived}
            if self._path.stat().st_size >= limits.max_bytes:
                # Each indented array entry contributes its bytes and a comma/newline.
                sizes = {job["id"]: len(self._archive_job_entry(job).encode("utf-8")) + 2
                         for job in self._jobs if job["id"] not in ids}
                live_bytes = sum(sizes.values()) + 2 if sizes else 3
                for job in eligible:
                    if live_bytes < limits.max_bytes and archived:
                        break
                    if job["id"] in sizes:
                        live_bytes -= sizes[job["id"]]
                        archived.append(job)
                        ids.add(job["id"])
            if not archived:
                return None
            live = [job for job in self._jobs if job["id"] not in ids]
            dates = [updated for job in archived if (updated := self._last_update(job)) is not None]
            atomic_write_text(self._id_path, str(self._next_id))
            result = archive_records(
                self._path, "jobs", dates, ids,
                lambda: (line.encode("utf-8") for line in self._archive_job_lines(archived)),
                lambda: self._archive_job_lines(live),
                lambda: atomic_write_text(self._path, self._archive_job_lines(live)), now,
            )
            self._jobs = live
            return result

    def expire_archives(self, now):
        with self._lock:
            directory = self._path.parent / "archive"
            if rotation_pending(self._path):
                log.warning("Deferred Job ZIP expiry while a rotation transaction is pending")
                return
            for journal in archive_entries(directory):
                if journal.name.startswith(".") and journal.name.endswith(".expiry.json"):
                    name = journal.name[1:-len(".expiry.json")]
                    if JOB_ARCHIVE_NAME.fullmatch(name) and not os.path.lexists(directory / name):
                        self._finish_archive_expiry(journal, name, retry=True)
            for archive, info, ids, paths in eligible_job_archives(directory, now):
                journal = job_expiry_journal(archive)
                try:
                    if paths and self._message_store is not None:
                        if os.path.lexists(journal):
                            regular_file(journal)
                        atomic_write_text(journal, json.dumps({
                            "ids": ids, "paths": paths,
                            "upload_root": str(self._message_store.upload_dir.resolve()),
                        }))
                    check_archive_unchanged(archive, info)
                    archive.unlink()
                except ARCHIVE_READ_ERRORS:
                    log.warning("Could not expire Job ZIP %s", archive.name)
                    continue
                removed = 0
                if paths and self._message_store is not None:
                    removed = self._finish_archive_expiry(journal, archive.name)
                log.warning("Expired Job ZIP %s (Job IDs %s, %d uploads removed)", archive.name, ids, removed)

    def _finish_archive_expiry(self, journal, archive_name, *, retry=False):
        """Retry cleanup only after the ZIP is gone, using current references."""
        removed = 0
        try:
            with open_regular_file(journal, regular_file(journal)) as stream:
                pending = json.load(stream)
            ids, paths = pending["ids"], pending["paths"]
            if (not isinstance(ids, list) or not ids or any(type(job_id) is not int or job_id < 1 for job_id in ids)
                    or not isinstance(paths, list) or not paths
                    or not all(isinstance(path, str) for path in paths)):
                raise ValueError("Invalid Job ZIP expiry journal")
            if (self._message_store is None
                    or str(self._message_store.upload_dir.resolve()) != pending["upload_root"]):
                raise ValueError("Upload directory changed since archive expiry")
            removed, complete = self._remove_upload_paths_locked(paths, strict=True)
            if complete:
                journal.unlink()
            if retry and removed:
                log.warning("Cleaned uploads for expired Job ZIP %s (Job IDs %s, %d uploads removed)",
                            archive_name, ids, removed)
        except (*ARCHIVE_READ_ERRORS, sqlite3.Error):
            log.warning("Deferred attachment cleanup for expired Job ZIP %s", archive_name)
        return removed

    @staticmethod
    def _last_update(job):
        for field in ("updated_at", "created_at"):
            value = job.get(field)
            if type(value) in (int, float) and 0 < value < 253402300800:
                return value
        return None

    @staticmethod
    def _archive_job_entry(job):
        record = {key: value for key, value in job.items() if key != "status"}
        return "\n".join("  " + line for line in json.dumps(record, indent=2, ensure_ascii=False).split("\n"))

    @classmethod
    def _archive_job_lines(cls, jobs):
        if not jobs:
            yield "[]\n"
            return
        yield "[\n"
        yield cls._archive_job_entry(jobs[0])
        for job in jobs[1:]:
            yield ",\n"
            yield cls._archive_job_entry(job)
        yield "\n]\n"

    def _next_sort_order_locked(self, status: str) -> int:
        max_order = 0
        for a in self._jobs:
            if a.get("status") != status:
                continue
            try:
                max_order = max(max_order, int(a.get("sort_order", 0)))
            except (TypeError, ValueError):
                continue
        return max_order + 1

    def _ensure_sort_orders_locked(self):
        max_by_group: dict[str, int] = {}
        changed = False
        for a in self._jobs:
            key = a.get("status", "open")
            try:
                cur = int(a.get("sort_order", 0))
            except (TypeError, ValueError):
                cur = 0
            if cur > 0:
                max_by_group[key] = max(max_by_group.get(key, 0), cur)

        for a in self._jobs:
            key = a.get("status", "open")
            try:
                cur = int(a.get("sort_order", 0))
            except (TypeError, ValueError):
                cur = 0
            if cur <= 0:
                next_order = max_by_group.get(key, 0) + 1
                a["sort_order"] = next_order
                max_by_group[key] = next_order
                changed = True
        return changed

    def on_change(self, callback):
        """Register a callback(action, job) on any change.
        action: 'create', 'update', 'message', 'message_delete'."""
        self._callbacks.append(callback)

    def _fire(self, action: str, job: dict):
        for cb in self._callbacks:
            try:
                cb(action, job)
            except Exception:
                pass

    @staticmethod
    def _snapshot(job):
        public = {key: value for key, value in job.items() if key in _PUBLIC_JOB_FIELDS}
        public.setdefault("waiting_on", None)
        public["watchdog"] = public_state(job, time.time())
        public["lifecycle"] = deepcopy(job["lifecycle"])
        if "lifecycle_events" in job:
            public["lifecycle_events"] = deepcopy(job["lifecycle_events"])
        if "waiting_on_events" in job:
            public["waiting_on_events"] = deepcopy(job["waiting_on_events"])
        if "reopen_requests" in job:
            public["reopen_requests"] = deepcopy(job["reopen_requests"])
        if "assignment" in job:
            public["assignment"] = deepcopy(job["assignment"])
        if "imported_lifecycle_events" in job:
            public["imported_lifecycle_events"] = deepcopy(job["imported_lifecycle_events"])
        return public

    def list_all(self, channel: str | None = None,
                 status: str | None = None) -> list[dict]:
        """List jobs, optionally filtered by channel and/or status."""
        if status:
            core = core_status(status)
            if core is None:
                return []
            status = LEGACY_STATUS[core]
        with self._lock:
            changed = self._ensure_sort_orders_locked()
            if changed:
                self._save()
            return [
                self._snapshot(job) for job in self._jobs
                if (not channel or job.get("channel") == channel)
                and (not status or job["status"] == status)
            ]

    def get(self, job_id: int) -> dict | None:
        with self._lock:
            for a in self._jobs:
                if a["id"] == job_id:
                    return self._snapshot(a)
            return None

    def get_for_proposal(self, anchor_msg_id: int) -> dict | None:
        with self._lock:
            job = next((item for item in self._jobs if item.get("anchor_msg_id") == anchor_msg_id), None)
            return self._snapshot(job) if job is not None else None

    def get_for_source(self, source_msg_id: int) -> dict | None:
        with self._lock:
            job = next((item for item in self._jobs if item.get("source_msg_id") == source_msg_id), None)
            return self._snapshot(job) if job is not None else None

    def bind_existing_source(self, job_id: int, job_uid: str, source_msg_id: int) -> dict | None:
        """Preserve a verified source reference on a legacy Job."""
        with self._lock:
            for job in self._jobs:
                if job.get("source_msg_id") == source_msg_id:
                    return self._snapshot(job)
            job = next((item for item in self._jobs
                        if item["id"] == job_id and item["uid"] == job_uid), None)
            if job is None or job.get("source_msg_id") is not None:
                return None
            job["source_msg_id"] = source_msg_id
            try:
                self._save()
            except OSError:
                del job["source_msg_id"]
                raise
            result = self._snapshot(job)
        self._fire("update", result)
        return result

    def rename_channel(self, old_name: str, new_name: str):
        with self._lock:
            changed = [job for job in self._jobs if job.get("channel") == old_name]
            if not changed:
                return
            for job in changed:
                job["channel"] = new_name
            try:
                self._save()
            except OSError:
                for job in changed:
                    job["channel"] = old_name
                raise

    def create(self, title: str, job_type: str, channel: str,
               created_by: str, anchor_msg_id: int | None = None,
               assignee: str | None = None,
               body: str | None = None,
               uid: str | None = None,
               status: str | None = None,
               created_at: float | None = None,
               updated_at: float | None = None, *,
               from_proposal: bool = False,
               source_msg_id: int | None = None,
               proposal_writer: str | None = None,
               proposal_author: str | None = None,
               proposal_author_identity: str | None = None,
               archived_lifecycle: dict | None = None,
               archived_lifecycle_events: list[dict] | None = None) -> dict:
        """Create a new job. Returns the job dict."""
        core = core_status("open" if status is None else status)
        if core is None:
            raise ValueError(f"unknown Job status: {status!r}")
        if source_msg_id is not None and (type(source_msg_id) is not int or source_msg_id < 0):
            raise ValueError("invalid Job source message")
        lifecycle = new_lifecycle(core)
        if archived_lifecycle is not None:
            archived_lifecycle = read_lifecycle(archived_lifecycle)
            if status is not None and archived_lifecycle["core_id"] != core:
                raise ValueError("conflicting archived Job status and lifecycle")
            lifecycle = dict(archived_lifecycle, flags=[], version=0)
        if archived_lifecycle_events is not None and (
            not isinstance(archived_lifecycle_events, list)
            or not all(isinstance(record, dict) for record in archived_lifecycle_events)
        ):
            raise ValueError("invalid archived Job lifecycle history")
        validate_lifecycle(lifecycle)
        with self._lock:
            if source_msg_id is not None:
                for existing in self._jobs:
                    if existing.get("source_msg_id") == source_msg_id:
                        return self._snapshot(existing)
            if from_proposal and anchor_msg_id is not None:
                for existing in self._jobs:
                    if existing.get("anchor_msg_id") == anchor_msg_id:
                        return self._snapshot(existing)
            a = self._new_job_locked(title, job_type, channel, created_by, lifecycle, uid=uid, body=body,
                                     assignee=assignee, anchor_msg_id=anchor_msg_id,
                                     created_at=created_at, updated_at=updated_at)
            if source_msg_id is not None:
                a["source_msg_id"] = source_msg_id
            if proposal_writer is not None:
                a["proposal_writer"] = proposal_writer
            if from_proposal or proposal_author is not None or proposal_author_identity is not None:
                a["proposal_author"] = proposal_author
                a["proposal_author_identity"] = proposal_author_identity
            if archived_lifecycle_events:
                a["imported_lifecycle_events"] = deepcopy(archived_lifecycle_events)
            self._save_new_job_locked(a)
            result = self._snapshot(a)
        self._fire("create", result)
        return result

    def _new_job_locked(self, title, job_type, channel, created_by, lifecycle, *, uid=None, body=None,
                        assignee=None, anchor_msg_id=None, created_at=None, updated_at=None):
        now = time.time()
        status = LEGACY_STATUS[lifecycle["core_id"]]
        return {
            "id": self._next_id,
            "uid": uid or str(uuid.uuid4()),
            "type": job_type,
            "title": title.strip()[:120],
            "body": (body or "").strip()[:MAX_JOB_BODY_LENGTH],
            "status": status,
            "lifecycle": lifecycle,
            "channel": channel,
            "created_by": created_by,
            "assignee": assignee or "",
            "anchor_msg_id": anchor_msg_id,
            "messages": [],
            "created_at": created_at or now,
            "updated_at": updated_at or now,
            "sort_order": self._next_sort_order_locked(status),
        }

    def _save_new_job_locked(self, job):
        self._next_id += 1
        self._jobs.append(job)
        try:
            self._save()
        except OSError:
            self._jobs.pop()
            self._next_id -= 1
            raise

    def assign(self, job_id: int | None, *, channel: str, assigned_by: str, assigned_by_identity_id: str,
               assignee_identity_id: str, assignee_name: str, instructions: str,
               title: str | None = None, spec: str | None = None) -> dict | None:
        """Create or reassign a creator-owned To Do Job with one bound invitation."""
        if not all(isinstance(value, str) and value.strip() for value in
                   (channel, assigned_by, assigned_by_identity_id, assignee_identity_id, assignee_name, instructions)):
            raise ValueError("Job assignment fields must be nonempty text")
        instructions = instructions.strip()
        if spec is None and len(instructions) > MAX_JOB_BODY_LENGTH:
            raise ValueError(f"Job instructions are limited to {MAX_JOB_BODY_LENGTH} characters")
        if spec is not None:
            if not isinstance(spec, str) or not spec.strip():
                raise ValueError("Job spec must be nonblank text")
            if len(instructions) > MAX_ASSIGNMENT_SUMMARY_LENGTH:
                raise ValueError(f"Job assignment summary is limited to {MAX_ASSIGNMENT_SUMMARY_LENGTH} characters")
        if job_id is None and (not isinstance(title, str) or not title.strip()):
            raise ValueError("A title is required to create an assigned Job")
        if job_id is not None and (type(job_id) is not int or job_id < 1 or title is not None):
            raise ValueError("Specify either a Job ID or a title")

        assignment = {"assignment_id": str(uuid.uuid4()), "assignee_identity_id": assignee_identity_id,
                      "assignee_name": assignee_name, "state": "pending", "instructions": instructions,
                      "assigned_by": assigned_by, "assigned_by_identity_id": assigned_by_identity_id,
                      "dispatch_id": None}
        with self._lock:
            if job_id is None:
                job = self._new_job_locked(title, "job", channel, assigned_by, new_lifecycle())
            else:
                job = self._assignment_job_locked(job_id, channel)
                if job is None:
                    return None
                current = job.get("assignment")
                if not current or current["assigned_by_identity_id"] != assigned_by_identity_id:
                    raise AssignmentConflict("Only the verified Job creator can reassign it")
                if job["lifecycle"]["core_id"] != TODO or current["state"] not in ("pending", "declined"):
                    raise AssignmentConflict("Only pending or declined To Do assignments can be reassigned")
                spec_id = current.get("spec_message_id")
                current_spec = job["messages"][spec_id]["text"] if spec_id is not None else None
                if (self._assignment_is_pending(job) and current["assignee_identity_id"] == assignee_identity_id
                        and current["instructions"] == instructions and current_spec == spec):
                    return self._snapshot(job)

            assignment_id = assignment["assignment_id"]
            new_messages = []
            next_message_id = len(job["messages"])
            invitation_text = (
                f"You have been assigned this Job. Accept or decline assignment {assignment_id} for Job #{job['id']}."
            )
            if spec is not None:
                spec_message = self._new_message(next_message_id, assigned_by, spec)
                spec_message["sender_identity"] = assigned_by_identity_id
                new_messages.append(spec_message)
                assignment["spec_message_id"] = next_message_id
                next_message_id += 1
                invitation_text += f"\n\nSummary: {self._assignment_work_text(assignment)}"
            invitation = self._assignment_message(next_message_id, assignment, assignment_id, invitation_text)
            new_messages.append(invitation)
            changes = {"assignment": assignment, "assignee": assignee_name, "updated_at": invitation["timestamp"],
                       "messages": [*job["messages"], *new_messages]}
            if job_id is None:
                job.update(changes)
                self._save_new_job_locked(job)
            else:
                self._save_job_update_locked(job, changes)
            result = self._snapshot(job)
        self._fire("create" if job_id is None else "update", result)
        for message in new_messages:
            self._fire("message", {"job_id": result["id"], "message": dict(message, job_id=result["id"])})
        return result

    def accept(self, job_id: int, assignment_id: str, *, assignee_identity_id: str, channel: str) -> dict | None:
        """Start the Job and append its work exactly once in the same write."""
        return self._decide_assignment(job_id, assignment_id, assignee_identity_id, channel, "accepted")

    def decline(self, job_id: int, assignment_id: str, *, assignee_identity_id: str, channel: str,
                reason: str | None = None) -> dict | None:
        """Keep the Job in To Do and close the current invitation."""
        if reason is not None and (not isinstance(reason, str) or len(reason.strip()) > MAX_JOB_BODY_LENGTH):
            raise ValueError(f"Job decline reason must be at most {MAX_JOB_BODY_LENGTH} characters")
        return self._decide_assignment(job_id, assignment_id, assignee_identity_id, channel, "declined",
                                       (reason or "").strip() or None)

    def pending_assignment_deliveries(self) -> list[dict]:
        """Return the current invitations to wake on startup or reconnect."""
        with self._lock:
            return [
                {"job_id": job["id"], "channel": job["channel"],
                 "recipient_identity": job["assignment"]["assignee_identity_id"],
                 "uid": job["assignment"]["assignment_id"]}
                for job in self._jobs if self._assignment_is_pending(job)
            ]

    def _assignment_job_locked(self, job_id, channel):
        return next((job for job in self._jobs if job["id"] == job_id and job["channel"] == channel), None)

    @staticmethod
    def _assignment_is_pending(job):
        assignment = job.get("assignment") or {}
        return (assignment.get("state") == "pending" and job["lifecycle"]["core_id"] == TODO
                and job["assignee"] == assignment["assignee_name"])

    @staticmethod
    def _new_message(message_id, sender, text, *, uid=None, timestamp=None, time_str=None, attachments=None):
        return {"id": message_id, "uid": uid or str(uuid.uuid4()), "sender": sender, "text": text,
                "time": time_str or time.strftime("%H:%M:%S"),
                "timestamp": timestamp if timestamp is not None else time.time(), "attachments": attachments or []}

    def _assignment_message(self, message_id, assignment, uid, text):
        message = self._new_message(message_id, assignment["assigned_by"], text, uid=uid)
        message.update(sender_identity=assignment["assigned_by_identity_id"], recipient=assignment["assignee_name"],
                       recipient_identity=assignment["assignee_identity_id"])
        return message

    @staticmethod
    def _assignment_work_text(assignment):
        instructions = assignment["instructions"]
        if "spec_message_id" in assignment:
            instructions += f"\n\nRead the full spec in Job thread message #{assignment['spec_message_id']}."
        return instructions

    def _save_job_update_locked(self, job, changes):
        previous = dict(job)
        if ("updated_at" in changes and "_watchdog" not in changes
                and job["lifecycle"]["core_id"] == ACTIVE and not job.get("_watchdog")):
            # Preserve the fallback clock for legacy Jobs before an unrelated edit.
            changes = {"_watchdog": reset_state(job, job["updated_at"]), **changes}
        job.update(changes)
        try:
            self._save()
        except OSError:
            job.clear()
            job.update(previous)
            raise

    def _decide_assignment(self, job_id, assignment_id, identity_id, channel, state, reason=None):
        message = None
        with self._lock:
            job = self._assignment_job_locked(job_id, channel)
            if job is None:
                return None
            current = job.get("assignment")
            if not current or current["assignment_id"] != assignment_id or current.get("invalidated"):
                raise AssignmentConflict("This Job assignment is no longer current")
            if current["assignee_identity_id"] != identity_id:
                raise AssignmentConflict("Only the assigned identity can decide this Job")
            if current["state"] == state:
                return self._snapshot(job)
            if not self._assignment_is_pending(job):
                raise AssignmentConflict("This Job assignment is no longer pending")

            assignment = dict(current, state=state)
            if state == "accepted":
                dispatch_id = str(uuid.uuid4())
                assignment["dispatch_id"] = dispatch_id
                message = self._assignment_message(
                    len(job["messages"]), assignment, dispatch_id, self._assignment_work_text(assignment),
                )
                updated = next_lifecycle(job["lifecycle"], "start", "assigned_agent")
                result = self._commit_lifecycle_locked(
                    job, updated, "start", identity_id, "assigned_agent", dispatch_id, None,
                    changes={"assignment": assignment, "messages": [*job["messages"], message]},
                )
            else:
                assignment["decline_reason"] = reason
                self._save_job_update_locked(job, {"assignment": assignment, "updated_at": time.time()})
                result = self._snapshot(job)
        self._fire("update", result)
        if message is not None:
            self._fire("message", {"job_id": job_id, "message": dict(message, job_id=job_id)})
        return result

    def update_status(self, job_id: int, status: str, *, expected_status: str | None = None,
                      expected_scope: dict | None = None, cancel: bool = False) -> dict | None:
        """Adapt legacy status writes to the same guarded lifecycle events."""
        target = core_status(status)
        if target is None:
            return None
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or (expected_scope and any(job.get(key) != value for key, value in expected_scope.items())):
                return None
            current = job["lifecycle"]["core_id"]
            if target == current or (expected_status is not None and core_status(expected_status) != current):
                return self._snapshot(job)
            events = {TODO: "return_to_backlog", ACTIVE: "start",
                      CLOSED: "cancel" if current == TODO or cancel else "complete"}
            event = events[target]
            updated = next_lifecycle(job["lifecycle"], event, "human")
            if updated is None:
                return None
            result = self._commit_lifecycle_locked(
                job, updated, event, "legacy-client", "human", str(uuid.uuid4()), None
            )
        self._fire("update", result)
        return result

    def transition_job(self, job_id: int, event: str, *, actor: str, actor_kind: str,
                       expected_uid: str, expected_version: int, operation_id: str,
                       reason: str | None = None, flags: list[str] | None = None,
                       approved_reopen: bool = False,
                       expected_scope: dict | None = None) -> dict | None:
        """Commit an authenticated caller's event and its audit entry atomically."""
        if (not all(isinstance(value, str) and value.strip()
                    for value in (event, actor, actor_kind, expected_uid, operation_id))
                or type(expected_version) is not int or expected_version < 0
                    or (reason is not None and not isinstance(reason, str))
                    or type(approved_reopen) is not bool):
            raise ValueError("invalid Job transition request")
        if actor_kind != "human":
            return None
        reason = reason.strip() if reason else None
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or job.get("uid") != expected_uid:
                return None
            if expected_scope and any(job.get(key) != value for key, value in expected_scope.items()):
                return None
            seen = next((record for record in job.get("lifecycle_events", [])
                         if record["operation_id"] == operation_id), None)
            if seen is not None:
                if (seen["event"], seen["actor"], seen["actor_kind"], seen["before"]["version"],
                        seen["reason"], seen.get("approved_reopen", False)) != (
                        event, actor, actor_kind, expected_version, reason, approved_reopen
                ) or (event == "set_flags" and seen["after"]["flags"] != flags):
                    raise ValueError("Job operation ID was already used")
                result = self._snapshot(job)
                result["lifecycle"] = read_lifecycle(deepcopy(seen["after"]))
                result["status"] = LEGACY_STATUS[seen["after"]["core_id"]]
                return result
            if job["lifecycle"]["version"] != expected_version:
                return None
            updated = next_lifecycle(job["lifecycle"], event, actor_kind, reason=reason,
                                     flags=flags, approved_reopen=approved_reopen)
            if updated is None:
                return None
            result = self._commit_lifecycle_locked(
                job, updated, event, actor, actor_kind, operation_id, reason, approved_reopen
            )
        self._fire("update", result)
        return result

    def close_as_leader(self, job_id: int, *, channel: str | None, actor: dict, is_leader: bool,
                        expected_version: int, note: str | None = None) -> dict | None:
        """Let a Leader complete one activation, with its audit and note in the same write."""
        identity_id = actor["identity_id"]
        if not is_leader:
            raise AssignmentConflict("An active registration with the Leader role is required; ask Derek.")
        if type(job_id) is not int or job_id <= 0:
            raise ValueError("job_id must be a positive integer.")
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("expected_version must be a non-negative integer.")
        if note is not None and (not isinstance(note, str) or len(note.strip()) > 500):
            raise ValueError("Job close note must be at most 500 characters.")
        note = (note or "").strip() or None
        with self._lock:
            job = next((item for item in self._jobs
                        if item["id"] == job_id and (channel is None or item["channel"] == channel)), None)
            if job is None:
                return None
            lifecycle = job["lifecycle"]
            operation_id = f"close:{job['uid']}:{expected_version}"
            if lifecycle["core_id"] == CLOSED:
                last_event = job["lifecycle_events"][-1] if job.get("lifecycle_events") else {}
                if (last_event.get("operation_id") == operation_id and last_event.get("event") == "complete"
                        and last_event.get("actor_kind") in AGENT_CLOSE_KINDS and last_event.get("actor") == identity_id
                        and last_event.get("before", {}).get("version") == expected_version):
                    return self._snapshot(job)
                raise AssignmentConflict("already closed")
            if lifecycle["version"] != expected_version:
                raise AssignmentConflict(f"Job changed since version {expected_version}; re-read it and call again")
            assignment = job.get("assignment") or {}
            if lifecycle["core_id"] != ACTIVE or assignment.get("state") == "pending":
                raise AssignmentConflict("Only Active Jobs without a pending assignment can be closed through MCP.")

            is_assigner = assignment.get("assigned_by_identity_id") == identity_id
            actor_kind = "assigning_agent" if is_assigner else "job_leader"
            waiting_role = "assigning_leader" if is_assigner else "job_leader"
            updated = next_lifecycle(lifecycle, "complete", actor_kind)
            now = time.time()
            name = actor["name"]
            text = f"Closed as completed by {name}."
            if note:
                text += f" {note}"
            message = {"id": len(job["messages"]), "uid": f"close:{operation_id}", "sender": name,
                       "sender_identity": identity_id, "text": text, "time": time.strftime("%H:%M:%S"),
                       "timestamp": now, "attachments": []}
            result = self._commit_lifecycle_locked(
                job, updated, "complete", identity_id, actor_kind, operation_id, note,
                actor_name=name, changes={
                    "waiting_on": None,
                    "waiting_on_events": _waiting_on_history(job, None, actor, waiting_role, now),
                    "messages": [*job["messages"], message],
                },
            )
        self._fire("update", result)
        self._fire("message", {"job_id": job_id, "message": dict(message, job_id=job_id)})
        return result

    def _commit_lifecycle_locked(self, job, updated, event, actor, actor_kind,
                                 operation_id, reason, approved_reopen=False, *, reopen_requests=None,
                                 changes=None, actor_name=None):
        changes = dict(changes or {})
        status = LEGACY_STATUS[updated["core_id"]]
        if status != job["status"]:
            changes["sort_order"] = self._next_sort_order_locked(status)
        now = time.time()
        record = {"operation_id": operation_id, "event": event, "actor": actor, "actor_kind": actor_kind,
                  "approved_reopen": approved_reopen,
                  "time": now, "reason": reason, "before": deepcopy(job["lifecycle"]), "after": deepcopy(updated)}
        if actor_name is not None:
            record["actor_name"] = actor_name
        if reopen_requests is not None:
            approval = reopen_requests[-1]
            record["reopen_approval"] = {key: deepcopy(approval[key])
                                         for key in ("id", "approval_basis", "decisions")}
            source = approval["decisions"][-1].get("source")
            if source:
                record["source"] = source
            changes["reopen_requests"] = reopen_requests
        if "assignment" not in changes and updated["core_id"] != TODO and self._assignment_is_pending(job):
            changes["assignment"] = dict(job["assignment"], state="declined", invalidated=True,
                                         decline_reason="Job status changed using manual controls")
        changes.update(status=status, lifecycle=deepcopy(updated), updated_at=now,
                       lifecycle_events=[*job.get("lifecycle_events", []), record])
        changes["_watchdog"] = reset_state(job, now) if updated["core_id"] == ACTIVE else None
        self._save_job_update_locked(job, changes)
        return self._snapshot(job)

    def request_reopen(self, job_id, *, expected_uid, expected_version, requester, reason):
        """Record a reopen request without changing the Job lifecycle."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("A reopen request requires a reason")
        reason = reason.strip()
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or job["uid"] != expected_uid:
                raise ReopenConflict("Job no longer matches the requested identity")
            state = job["lifecycle"]
            if (type(expected_version) is not int or state["version"] != expected_version
                    or state["core_id"] != CLOSED or state["close_outcome"] != "completed"):
                raise ReopenConflict("Job is no longer at the requested completed version")
            requests = job.get("reopen_requests", [])
            current = requests[-1] if requests else None
            if current and current["job_version"] == expected_version and current["status"] == "pending":
                if (current["requester"], current["reason"]) != (requester, reason):
                    raise ReopenConflict("A reopen request is already pending")
                return {"request": deepcopy(current), "job": self._snapshot(job)}
            current = create_request(request_id=str(uuid.uuid4()), job_uid=expected_uid,
                                     job_version=expected_version, requester=requester,
                                     reason=reason, now=time.time())
            self._save_reopen_requests_locked(job, [*requests, current])
            snapshot = self._snapshot(job)
        self._fire("update", snapshot)
        return {"request": deepcopy(current), "job": snapshot}

    def decide_reopen(self, job_id, request_id, *, expected_uid, expected_version, actor, role, decision,
                      source=None):
        """Persist an authorized decision and any resulting reopen atomically."""
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or job["uid"] != expected_uid:
                raise ReopenConflict("Job no longer matches the requested identity")
            requests = job.get("reopen_requests", [])
            current = requests[-1] if requests else None
            if (not current or current["id"] != request_id or current["job_uid"] != expected_uid
                    or type(expected_version) is not int or current["job_version"] != expected_version):
                raise ReopenConflict("Reopen request no longer matches the Job")
            state = job["lifecycle"]
            try:
                updated = record_decision(current, actor=actor, role=role, decision=decision,
                                          now=time.time(), source=source)
            except ValueError as exc:
                raise ReopenConflict(str(exc)) from exc
            if updated is current:
                if current["status"] == "pending" and state["version"] != expected_version:
                    raise ReopenConflict("Job has changed since the reopen request")
                return {"request": deepcopy(current), "job": self._snapshot(job)}
            if state["version"] != expected_version:
                raise ReopenConflict("Job has changed since the reopen request")
            replacement = [*requests[:-1], updated]
            if updated["status"] == "approved":
                next_state = next_lifecycle(state, "reopen", "human",
                                            reason=updated["reason"], approved_reopen=True)
                if next_state is None:
                    raise ReopenConflict("Job can no longer be reopened")
                kind = "human" if role == "owner" else "agent"
                snapshot = self._commit_lifecycle_locked(
                    job, next_state, "reopen", actor, kind, request_id, updated["reason"],
                    approved_reopen=True, reopen_requests=replacement,
                )
            else:
                self._save_reopen_requests_locked(job, replacement)
                snapshot = self._snapshot(job)
        self._fire("update", snapshot)
        if updated["status"] != "pending":
            self._fire("decision", {"job_id": job_id})
        return {"request": deepcopy(updated), "job": snapshot}

    def _save_reopen_requests_locked(self, job, requests):
        original = job.get("reopen_requests")
        job["reopen_requests"] = requests
        try:
            self._save()
        except OSError:
            if original is None:
                job.pop("reopen_requests")
            else:
                job["reopen_requests"] = original
            raise

    def update_title(self, job_id: int, title: str) -> dict | None:
        with self._lock:
            for a in self._jobs:
                if a["id"] == job_id:
                    self._save_job_update_locked(a, {"title": title.strip()[:120], "updated_at": time.time()})
                    result = self._snapshot(a)
                    break
            else:
                return None
        self._fire("update", result)
        return result

    def update_assignee(self, job_id: int, assignee: str) -> dict | None:
        with self._lock:
            for a in self._jobs:
                if a["id"] == job_id:
                    changes = {"assignee": assignee.strip(), "updated_at": time.time()}
                    if changes["assignee"] == a["assignee"]:
                        return self._snapshot(a)
                    if a["lifecycle"]["core_id"] == ACTIVE:
                        changes["_watchdog"] = reset_state(a, changes["updated_at"])
                    if self._assignment_is_pending(a):
                        changes["assignment"] = dict(a["assignment"], state="declined", invalidated=True,
                                                     decline_reason="Assignee changed using manual controls")
                    self._save_job_update_locked(a, changes)
                    result = self._snapshot(a)
                    break
            else:
                return None
        self._fire("update", result)
        return result

    def update_waiting_on(self, job_id: int, waiting_on: str | None, *, agent: dict | None = None,
                          is_leader: bool = False) -> dict | None:
        waiting_on = normalize_waiting_on(waiting_on)
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None:
                return None
            if agent is not None:
                if job["lifecycle"]["core_id"] != ACTIVE:
                    raise AssignmentConflict("Only the assignee or assigning leader of an Active Job can set waiting_on.")
                assignment = job.get("assignment") or {}
                if assignment.get("state") == "accepted" and job["assignee"] == assignment.get("assignee_name"):
                    assigned = agent["identity_id"] == assignment["assignee_identity_id"]
                else:
                    assigned = agent["name"] == job["assignee"]
                if not assigned:
                    authorize_assigning_leader(job, agent, is_leader)
            if job.get("waiting_on") == waiting_on:
                return self._snapshot(job)
            now = time.time()
            changes = {"waiting_on": waiting_on, "updated_at": now}
            if job["lifecycle"]["core_id"] == ACTIVE:
                changes["_watchdog"] = reset_state(job, now)
            if agent is not None:
                role = "assignee" if assigned else "assigning_leader"
                changes["waiting_on_events"] = _waiting_on_history(job, waiting_on, agent, role, now)
            self._save_job_update_locked(job, changes)
            result = self._snapshot(job)
        self._fire("update", result)
        return result

    def add_message(self, job_id: int, sender: str, text: str,
                    attachments: list | None = None,
                    msg_type: str = "chat",
                    uid: str | None = None,
                    timestamp: float | None = None,
                    time_str: str | None = None,
                    sender_identity: str | None = None,
                    recipient_identity: str | None = None,
                    expected_scope: dict | None = None, *,
                    recipient: str | None = None,
                    archived_resolution: str | None = None,
                    archived_metadata: dict | None = None) -> dict | None:
        """Add a message to a job's conversation. Returns the message."""
        with self._lock:
            for a in self._jobs:
                if a["id"] == job_id:
                    if expected_scope and any(a.get(key) != value for key, value in expected_scope.items()):
                        return None
                    msg = self._new_message(len(a["messages"]), sender, text.strip(), uid=uid, timestamp=timestamp,
                                            time_str=time_str, attachments=attachments)
                    if msg_type != "chat":
                        msg["type"] = msg_type
                    if msg_type == "suggestion" and archived_resolution in ("accepted", "dismissed"):
                        msg["resolved"] = archived_resolution
                    if isinstance(archived_metadata, dict):
                        msg["metadata"] = deepcopy(archived_metadata)
                    if sender_identity:
                        msg["sender_identity"] = sender_identity
                    if recipient_identity:
                        msg["recipient_identity"] = recipient_identity
                        if recipient:
                            msg["recipient"] = recipient
                    now = time.time()
                    changes = {"messages": [*a["messages"], msg], "updated_at": now}
                    reset = (a["lifecycle"]["core_id"] == ACTIVE and sender != "system"
                             and msg_type not in ("system", "join", "leave", "heartbeat"))
                    was_stalled = reset and public_state(a, now)["stalled"]
                    if reset:
                        changes["_watchdog"] = reset_state(a, now)
                    self._save_job_update_locked(a, changes)
                    if was_stalled:
                        updated = self._snapshot(a)
                    result_msg = dict(msg)
                    result_msg["job_id"] = job_id
                    break
            else:
                return None
        self._fire("message", {"job_id": job_id, "message": result_msg})
        if was_stalled:
            self._fire("update", updated)
        return result_msg

    def tick_watchdog(self, job_id, now, operator, plan, publish):
        """Advance one stage while serialized with edits to the Job."""
        message = None
        alert = None
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or not eligible(job, operator):
                return False
            state = job.get("_watchdog") or reset_state(job, job["updated_at"])
            snooze = state.get("snoozed_until")
            if snooze is not None and now < snooze:
                return False
            alert = state.get("pending") or plan(self._snapshot(job), state)
            if alert is None and snooze is None:
                return False
            updated = dict(state)
            updated.pop("snoozed_until", None)
            if alert is not None:
                if alert["stage"] == "worker":
                    message = self._watchdog_job_message_locked(job, alert, now)
                else:
                    # Commit the decision before touching the separately persisted channel log.
                    if not state.get("pending"):
                        self._save_job_update_locked(job, {"_watchdog": dict(state, pending=alert)})
                    publish(dict(alert, channel=job["channel"]))
                    updated.pop("pending", None)
                if alert["identity"]:
                    updated["wake"] = alert
                updated.update(stage=alert["stage"], sent_at=now)
            changes = {"_watchdog": updated}
            if message is not None:
                changes["messages"] = [*job["messages"], message]
            self._save_job_update_locked(job, changes)
            result = self._snapshot(job)
        if message is not None:
            self._fire("message", {"job_id": job_id, "message": dict(message, job_id=job_id)})
        self._fire("update", result)
        return alert is not None

    def deliver_watchdog_wake(self, job_id, operator, wake):
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None or not eligible(job, operator):
                return
            state = job.get("_watchdog") or {}
            alert = state.get("wake")
            if alert is None:
                return
            wake(dict(alert, channel=job["channel"]))
            updated = dict(state)
            del updated["wake"]
            self._save_job_update_locked(job, {"_watchdog": updated})

    def pending_watchdog_wake_uids(self):
        with self._lock:
            return {
                wake["uid"] for job in self._jobs
                if (wake := (job.get("_watchdog") or {}).get("wake"))
            }

    def watchdog_action(self, job_id, now, operator, action, minutes, reping):
        message = None
        with self._lock:
            job = next((item for item in self._jobs if item["id"] == job_id), None)
            if job is None:
                return None
            if not eligible(job, operator):
                raise WatchdogConflict("Watchdog actions require an Active Job that is not waiting on the operator.")
            state = job.get("_watchdog") or reset_state(job, job["updated_at"])
            if action == "snooze":
                self._save_job_update_locked(job, {"_watchdog": dict(state, snoozed_until=now + 60 * minutes)})
            else:
                alert = reping(self._snapshot(job))
                message = self._watchdog_job_message_locked(job, alert, now)
                changes = {"_watchdog": dict(state, wake=alert), "messages": [*job["messages"], message]}
                self._save_job_update_locked(job, changes)
            result = self._snapshot(job)
        if message is not None:
            self._fire("message", {"job_id": job_id, "message": dict(message, job_id=job_id)})
        self._fire("update", result)
        return result

    def _watchdog_job_message_locked(self, job, alert, now):
        message = self._new_message(len(job["messages"]), "system", alert["text"],
                                    uid=alert["uid"], timestamp=now)
        message.update(type="system", metadata=alert["metadata"])
        if alert["identity"]:
            message.update(recipient=alert["target"], recipient_identity=alert["identity"])
        return message

    def channel_activity(self) -> dict[str, float]:
        """Epoch timestamp of the newest real reply in each channel's job threads.

        Deleted replies and automated (system) notices don't count as activity."""
        latest: dict[str, float] = {}
        with self._lock:
            for job in self._jobs:
                channel = job.get("channel", "general")
                for m in job.get("messages", []):
                    ts = m.get("timestamp")
                    if m.get("deleted") or m.get("sender") == "system" or m.get("type") == "system":
                        continue
                    if isinstance(ts, (int, float)) and ts > latest.get(channel, 0):
                        latest[channel] = ts
        return latest

    def get_messages(self, job_id: int) -> list[dict] | None:
        """Get all messages for a job."""
        with self._lock:
            for a in self._jobs:
                if a["id"] == job_id:
                    return list(a["messages"])
            return None

    def _remove_unreferenced_uploads_locked(self, removed_messages):
        """Collect uploads after persisting deletion, with Jobs locked before chat."""
        self._remove_upload_paths_locked(dict.fromkeys(upload_references(removed_messages)))

    def _remove_upload_paths_locked(self, removed_paths, *, strict=False):
        if not removed_paths or self._message_store is None:
            return 0, not removed_paths

        try:
            root = self._message_store.upload_dir.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            log.warning("Could not resolve upload directory for Job attachment cleanup: %s", exc)
            return 0, False

        def resolve_upload(relative_path, *, reference=False):
            relative = Path(relative_path)
            if relative.anchor or ":" in relative_path:
                return None
            candidate = root / relative
            try:
                resolved = candidate.resolve()
                if resolved != root and resolved.is_relative_to(root):
                    return candidate, resolved
            except (OSError, RuntimeError, ValueError):
                if strict and reference:
                    raise
            return None

        candidates = {}
        for relative_path in removed_paths:
            upload = resolve_upload(relative_path)
            if upload is None:
                log.warning("Refused to delete unsafe Job attachment path %r", relative_path)
            else:
                candidate, resolved = upload
                candidates[candidate] = resolved
        if not candidates:
            return 0, True

        job_messages = (msg for job in self._jobs for msg in job.get("messages", ()))
        removed, complete = 0, True
        with self._message_store.locked_attachment_messages() as chat_messages:
            archived_jobs = archived_attachment_messages(self._path.parent / "archive", "jobs")
            archived_chat = self._message_store.archived_attachment_messages()
            try:
                messages = chain(job_messages, chat_messages, archived_jobs, archived_chat)
                referenced = {
                    upload[1] for path in set(upload_references(messages, strict=strict))
                    if (upload := resolve_upload(path, reference=True)) is not None
                }
            except ARCHIVE_READ_ERRORS as exc:
                log.warning("Retained Job uploads because references could not be checked (%s)", type(exc).__name__)
                return 0, False
            for candidate, resolved in candidates.items():
                if resolved not in referenced:
                    try:
                        if strict:
                            if candidate != resolved:
                                raise ValueError("Linked or noncanonical upload path")
                            regular_file(candidate)
                        candidate.unlink()
                        removed += 1
                    except FileNotFoundError:
                        pass
                    except (OSError, ValueError) as exc:
                        complete = False
                        log.warning("Could not delete Job attachment %s (%s)", candidate.name, type(exc).__name__)
        return removed, complete

    def delete_message(self, job_id: int, msg_id: int) -> dict | None:
        """Soft-delete a message from a job conversation by message id."""
        with self._lock:
            for a in self._jobs:
                if a["id"] != job_id:
                    continue
                msgs = a.get("messages", [])
                hit = None
                for i, m in enumerate(msgs):
                    try:
                        mid = int(m.get("id", -1))
                    except (TypeError, ValueError):
                        mid = -1
                    if mid == msg_id:
                        hit = (i, m)
                        break
                if hit is None:
                    return None
                index, msg = hit
                if msg.get("deleted"):
                    return {"job_id": job_id, "message_id": msg_id}
                now = time.time()
                updated_messages = list(msgs)
                updated_messages[index] = {**msg, "deleted": True, "text": "", "attachments": [], "updated_at": now}
                self._save_job_update_locked(a, {"messages": updated_messages, "updated_at": now})
                self._remove_unreferenced_uploads_locked([msg])
                payload = {"job_id": job_id, "message_id": msg_id}
                break
            else:
                return None
        self._fire("message_delete", payload)
        return payload

    def delete(self, job_id: int) -> dict | None:
        """Permanently delete a job."""
        with self._lock:
            for i, a in enumerate(self._jobs):
                if a["id"] == job_id:
                    if a["lifecycle"]["core_id"] != CLOSED:
                        return None
                    # Save the allocation floor before removing its evidence from jobs.json.
                    atomic_write_text(self._id_path, str(self._next_id))
                    removed = self._jobs.pop(i)
                    try:
                        self._save()
                    except OSError:
                        self._jobs.insert(i, removed)
                        raise
                    self._remove_unreferenced_uploads_locked(removed.get("messages", ()))
                    result = self._snapshot(removed)
                    break
            else:
                return None
        self._fire("delete", result)
        return result

    def reorder(self, status: str, ordered_ids: list[int]) -> list[dict]:
        """Reorder jobs within a status group by explicit id order (top to bottom)."""
        core = core_status(status)
        if core is None:
            return []
        status = LEGACY_STATUS[core]
        with self._lock:
            self._ensure_sort_orders_locked()
            group = [
                a for a in self._jobs
                if a.get("status") == status
            ]
            if not group:
                return []

            by_id = {int(a["id"]): a for a in group}
            ordered: list[int] = []
            seen = set()
            for raw in ordered_ids:
                try:
                    aid = int(raw)
                except (TypeError, ValueError):
                    continue
                if aid in by_id and aid not in seen:
                    ordered.append(aid)
                    seen.add(aid)

            if not ordered:
                return []

            existing_sorted = sorted(
                group,
                key=lambda x: (int(x.get("sort_order", 0) or 0), float(x.get("updated_at", 0) or 0)),
                reverse=True,
            )
            for a in existing_sorted:
                aid = int(a["id"])
                if aid not in seen:
                    ordered.append(aid)

            changed: list[dict] = []
            n = len(ordered)
            for idx, aid in enumerate(ordered):
                item = by_id.get(aid)
                if not item:
                    continue
                new_order = n - idx
                old_order = int(item.get("sort_order", 0) or 0)
                if old_order != new_order:
                    item["sort_order"] = new_order
                    changed.append(self._snapshot(item))

            if changed:
                self._save()

        for item in changed:
            self._fire("update", item)
        return changed

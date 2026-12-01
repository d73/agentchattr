"""Agent trigger — writes to queue files picked up by visible worker terminals."""

import hashlib
import json
import logging
from pathlib import Path
import shutil
import stat
import threading
import time
import uuid

from atomic_io import atomic_write_text
from mention_recovery import MentionRecovery
from role_labels import mention_role

log = logging.getLogger(__name__)
PROPOSAL_WRITER_BASES = ("antigravity", "claude", "codex")
PROPOSAL_DISPATCH_GRACE_SECONDS = 10
WATCHDOG_WAKE_PREFIX = "watchdog-"


def _watchdog_wake_name(alert_uid: str) -> str:
    return WATCHDOG_WAKE_PREFIX + hashlib.sha256(alert_uid.encode()).hexdigest()


def _wake_key(payload: str, default_kind: str) -> tuple | None:
    try:
        entry = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if not isinstance(entry, dict):
        return None
    prompt = entry.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        return None
    return entry.get("channel", "general"), entry.get("job_id"), entry.get("kind", default_kind)


def _take_spooled_trigger(queue: Path, default_kind: str | None = None) -> str | None:
    paths = iter(sorted(queue.glob("*.json")))
    for path in paths:
        try:
            payload = path.read_text(encoding="utf-8")
            if path.name.startswith(WATCHDOG_WAKE_PREFIX):
                # Retain the claim until the Job records that its wake was queued.
                path.rename(path.with_suffix(".delivered"))
                return payload
            path.unlink()
        except FileNotFoundError:
            continue
        key = _wake_key(payload, default_kind) if default_kind is not None else None
        if key is not None:
            entry = json.loads(payload)
            for other in paths:
                if other.name.startswith(WATCHDOG_WAKE_PREFIX):
                    continue
                try:
                    other_payload = other.read_text(encoding="utf-8")
                    if _wake_key(other_payload, default_kind) == key:
                        other.unlink()
                        mention_id = json.loads(other_payload).get("mention_id")
                        if type(mention_id) is int and mention_id > entry.get("mention_id", -1):
                            entry["mention_id"] = mention_id
                except (OSError, UnicodeError):
                    # The selected wake is already claimed. Let a later poll
                    # handle records we could not inspect or remove this time.
                    continue
            return json.dumps(entry) if "mention_id" in entry else payload
        return payload
    return None


def take_identity_trigger(data_dir: Path, identity_id: str) -> str | None:
    """Read one complete trigger addressed to this registration."""
    if identity_id:
        return _take_spooled_trigger(data_dir / "identity_triggers" / identity_id)
    return None


def take_trigger(queue_file: Path, identity_id: str = "") -> dict | None:
    """Take one wake, preserving any other queued work for later polls."""
    payload = (_take_spooled_trigger(queue_file.parent / "identity_triggers" / identity_id,
                                     "suggestion_accepted") if identity_id else None)
    if payload is not None:
        entry = json.loads(payload)
        # Older identity spool records are suggestion acceptances.
        entry.setdefault("kind", "suggestion_accepted")
        return entry

    payload = _take_spooled_trigger(queue_file.with_suffix(".d"), "mention")
    if payload is not None:
        return json.loads(payload)

    # Older servers used a JSONL file. Rotate it before reading so a new
    # append that opens the original name cannot be erased by the reader.
    pending = queue_file.with_name(f"{queue_file.name}.pending")
    if not pending.exists():
        try:
            queue_file.rename(pending)
        except FileNotFoundError:
            return None
    lines = pending.read_text(encoding="utf-8").splitlines(keepends=True)
    for index, line in enumerate(lines):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict):
            key = _wake_key(line, "mention")
            remaining = [other for other in lines[index + 1:]
                         if key is None or _wake_key(other, "mention") != key]
            if remaining:
                atomic_write_text(pending, "".join(remaining))
            else:
                pending.unlink()
            return entry
    pending.unlink()
    return None


def _spool_trigger(queue: Path, entry: dict, *, alert_uid: str | None = None) -> None:
    queue.mkdir(parents=True, exist_ok=True)
    name = _watchdog_wake_name(alert_uid) if alert_uid else f"{time.time_ns():020d}-{uuid.uuid4().hex}"
    path = queue / (name + ".json")
    # The consumer can only move the file from pending to delivered.
    if alert_uid and (path.exists() or path.with_suffix(".delivered").exists()):
        return
    atomic_write_text(path, json.dumps(entry))


def _is_trigger_directory(path: Path) -> bool:
    """Only clean real spool directories, leaving symlinks and junctions alone."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


class AgentTrigger:
    def __init__(self, registry, data_dir: str = "./data"):
        self._registry = registry
        self._data_dir = Path(data_dir)
        self.mentions = MentionRecovery(self._data_dir)
        self._proposal_queue = self._data_dir / "proposal_writer_queue"
        self._proposal_lock = threading.Lock()
        self._proposal_dispatch_at: dict[str, float] = {}
        self._job_invitation_lock = threading.Lock()
        self._job_invitation_wakes: set[str] = set()
        self._identity_trigger_lock = threading.Lock()

    def prune_watchdog_receipts(self, pending_alert_uids):
        """Delete consumed wake receipts after the Jobs server no longer needs them."""
        root = self._data_dir / "identity_triggers"
        if not _is_trigger_directory(root):
            return
        # List receipts before reading Jobs. A receipt created after this scan is
        # reconsidered on the next pass, with the corresponding Job state.
        receipts = [path for queue in root.iterdir() if _is_trigger_directory(queue)
                    for path in queue.glob(f"{WATCHDOG_WAKE_PREFIX}*.delivered")]
        if not receipts:
            return
        pending = {_watchdog_wake_name(uid) for uid in pending_alert_uids()}
        for path in receipts:
            if path.stem not in pending:
                path.unlink(missing_ok=True)

    def prune_identity_triggers(self, retired_ids: set[str] | None = None):
        """Remove stale registration queues and report dropped triggers by count."""
        root = self._data_dir / "identity_triggers"
        folders_removed = triggers_dropped = failures = 0
        try:
            with self._identity_trigger_lock:
                _, known_ids = self._registry.get_identity_snapshot()
                if not _is_trigger_directory(root):
                    return
                for queue in root.iterdir():
                    if queue.name in known_ids or (retired_ids is not None and queue.name not in retired_ids):
                        continue
                    try:
                        if not _is_trigger_directory(queue):
                            continue
                        for path in queue.glob("*.json"):
                            if path.is_file():
                                try:
                                    path.unlink()
                                except FileNotFoundError:
                                    continue  # A wrapper already consumed it.
                                triggers_dropped += 1
                        shutil.rmtree(queue)
                    except OSError:
                        failures += 1
                    else:
                        folders_removed += 1
        except OSError:
            failures += 1
        if folders_removed or triggers_dropped:
            log.info("Removed %d stale identity trigger folders and dropped %d trigger files",
                     folders_removed, triggers_dropped)
        if failures:
            log.warning("Could not finish %d stale identity trigger cleanup operations", failures)

    def dispatch_job_invitations(self, jobs):
        """Wake idle recipients once per connection while their invitation is pending."""
        from mcp_bridge import is_active, is_needs_input, is_online

        with self._job_invitation_lock:
            deliveries = jobs.pending_assignment_deliveries()
            self._job_invitation_wakes.intersection_update(entry["uid"] for entry in deliveries)
            for entry in deliveries:
                uid = entry["uid"]
                identity = entry["recipient_identity"]
                instance = self._registry.get_active_instance_by_identity(identity)
                if instance is None or not is_online(instance["name"]):
                    self._job_invitation_wakes.discard(uid)
                    continue
                name = instance["name"]
                if uid in self._job_invitation_wakes or is_active(name) or is_needs_input(name):
                    continue
                try:
                    self.trigger_sync(name, channel=entry["channel"], job_id=entry["job_id"], identity_id=identity)
                except OSError:
                    log.exception("Could not queue Job #%s invitation; will retry", entry["job_id"])
                    continue
                self._job_invitation_wakes.add(uid)

    def queue_proposal_writer(self, *, base: str, channel: str, prompt: str, source_msg_id: int) -> bool:
        """Persist a manual proposal request and return whether it was dispatched now."""
        if base not in PROPOSAL_WRITER_BASES:
            raise ValueError("Unknown proposal writer type")
        self._proposal_queue.mkdir(parents=True, exist_ok=True)
        queued = self._proposal_queue / f"{time.time_ns():020d}-{uuid.uuid4().hex}.json"
        with self._proposal_lock:
            atomic_write_text(queued, json.dumps({
                "kind": "mention", "channel": channel, "prompt": prompt,
                "proposal_writer_base": base, "source_msg_id": source_msg_id,
            }))
            self._dispatch_proposals()
            return not queued.exists()

    def dispatch_proposal_writers(self):
        """Give one queued proposal to each confirmed-idle writer of the requested type."""
        with self._proposal_lock:
            self._dispatch_proposals()

    def _dispatch_proposals(self):
        pending = sorted(self._proposal_queue.glob("*.json"))
        if not pending:
            return
        status = self.get_status()
        now = time.monotonic()
        writers = {}
        for instance in sorted(self._registry.get_all().values(), key=lambda record: record["slot"]):
            base = instance["base"]
            if base not in PROPOSAL_WRITER_BASES or instance["state"] != "active":
                continue
            identity = instance["identity_id"]
            state = status.get(instance["name"], {})
            if not state.get("available") or state.get("busy") is not False or state.get("needs_input"):
                continue
            if self._proposal_dispatch_at.get(identity, float("-inf")) + PROPOSAL_DISPATCH_GRACE_SECONDS > now:
                continue
            queue = self._data_dir / "identity_triggers" / identity
            if next(queue.glob("*.json"), None) is None:
                writers.setdefault(base, []).append((identity, queue))
        self._proposal_dispatch_at = {
            identity: dispatched for identity, dispatched in self._proposal_dispatch_at.items()
            if dispatched + PROPOSAL_DISPATCH_GRACE_SECONDS > now
        }
        for path in pending:
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
                candidates = writers.get(entry["proposal_writer_base"], [])
            except (OSError, ValueError, KeyError, TypeError):
                log.warning("Could not read pending proposal request %s", path.name)
                continue
            if not candidates:
                continue
            identity, queue = candidates.pop(0)
            try:
                with self._identity_trigger_lock:
                    if not self._registry.is_active_identity(identity):
                        continue
                    queue.mkdir(parents=True, exist_ok=True)
                    path.rename(queue / path.name)
            except OSError:
                log.exception("Could not dispatch pending proposal request %s", path.name)
                continue
            self._proposal_dispatch_at[identity] = now

    def is_available(self, name: str) -> bool:
        return self._registry.is_registered(name)

    def notify_suggestion_accepted(self, identity_id: str, channel: str, job_id: int):
        """Queue a Job wake that survives renames and cannot follow a reused ID."""
        with self._identity_trigger_lock:
            if not self._registry.is_active_identity(identity_id):
                return
            queue = self._data_dir / "identity_triggers" / identity_id
            _spool_trigger(queue, {"channel": channel, "job_id": job_id, "kind": "suggestion_accepted"})

    def get_status(self) -> dict:
        from mcp_bridge import get_all_roles, is_online, is_active, is_needs_input, is_activity_known
        instances = self._registry.get_all()
        roles = get_all_roles()
        return {
            name: {
                "available": is_online(name),
                "busy": is_active(name) if is_activity_known(name) else None,
                "activity_known": is_activity_known(name),
                "needs_input": is_online(name) and is_needs_input(name),
                "label": info["label"],
                "color": info["color"],
                "role": roles.get(name, ""),
                "mention_role": mention_role(roles.get(name, "")),
            }
            for name, info in instances.items()
        }

    async def trigger(self, agent_name: str, message: str = "", channel: str = "general",
                      job_id: int | None = None, **kwargs):
        """Queue a wake for the worker."""
        self.trigger_sync(agent_name, message, channel, job_id, **kwargs)

    def trigger_sync(self, agent_name: str, message: str = "", channel: str = "general",
                     job_id: int | None = None, *, identity_id: str | None = None,
                     mention_id: int | None = None, alert_uid: str | None = None, **kwargs):
        """Publish a complete wake for the addressed registration."""
        if identity_id is None and self._registry:
            instance = self._registry.get_instance(agent_name)
            identity_id = instance.get("identity_id") if instance else None
        if identity_id:
            queue = self._data_dir / "identity_triggers" / identity_id
        else:
            queue = self._data_dir / f"{agent_name}_queue.d"
        entry = {
            "sender": message.split(":")[0].strip() if ":" in message else "?",
            "text": message,
            "time": time.strftime("%H:%M:%S"),
            "channel": channel,
            "kind": "mention",
        }
        custom_prompt = kwargs.get("prompt", "")
        if isinstance(custom_prompt, str) and custom_prompt.strip():
            entry["prompt"] = custom_prompt.strip()
        if job_id is not None:
            entry["job_id"] = job_id

        tracked = identity_id and mention_id is not None and job_id is None and "prompt" not in entry
        if tracked:
            entry["mention_id"] = mention_id
        if identity_id:
            with self._identity_trigger_lock:
                if not self._registry.is_known_identity(identity_id):
                    return
                if alert_uid is None:
                    _spool_trigger(queue, entry)
                else:
                    _spool_trigger(queue, entry, alert_uid=alert_uid)
        else:
            _spool_trigger(queue, entry)
        if tracked:
            try:
                self.mentions.track(identity_id, channel, mention_id)
            except OSError:
                log.exception("Could not save mention #%s for recovery; original wake was queued", mention_id)

        log.info("Queued @%s trigger (ch=%s, job=%s): %s", agent_name, channel, job_id, message[:80])

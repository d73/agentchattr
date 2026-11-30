"""Verified operational archives and periodic store maintenance."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import lzma
import os
from pathlib import Path
import re
import shutil
import stat
import threading
import time
from uuid import uuid4
import zipfile
import zlib

from atomic_io import atomic_write_text

log = logging.getLogger(__name__)
DAY = 86400
CHECK_INTERVAL = 3600
SERVER_OUTPUT = ("server-startup.stdout.log", "server-startup.stderr.log")
TEAM_OUTPUT = "team-server.log"
PLUGIN_OUTPUT = "plugins.log"
SERVER_LOGS = (*SERVER_OUTPUT, TEAM_OUTPUT, PLUGIN_OUTPUT)
log_write_lock = threading.RLock()
history_maintenance_lock = threading.Lock()
JOB_ARCHIVE_NAME = re.compile(r"jobs-[0-9]{8}-[0-9]{8}-[0-9]{6,}\.zip")
JOB_ARCHIVE_RETENTION_DAYS = 30
ARCHIVE_READ_ERRORS = (AttributeError, EOFError, OSError, KeyError, RuntimeError,
                       TypeError, ValueError, zipfile.BadZipFile, zlib.error, lzma.LZMAError)


@dataclass(frozen=True)
class RotationLimits:
    max_bytes: int = 10 * 1024 * 1024
    max_days: int = 7
    server_retention_days: int = 30
    job_zip_retention_days: int = 0

    @classmethod
    def from_config(cls, config):
        section = config.get("rotation", {})
        if not isinstance(section, dict):
            raise ValueError("rotation must be a config table")
        defaults = cls()
        values = {}
        for key in ("max_bytes", "max_days", "server_retention_days"):
            value = section.get(key, getattr(defaults, key))
            if type(value) is not int or value < 1:
                raise ValueError(f"rotation.{key} must be a positive integer")
            values[key] = value
        retention = section.get("job_zip_retention_days", defaults.job_zip_retention_days)
        if type(retention) is not int or retention not in (0, JOB_ARCHIVE_RETENTION_DAYS):
            raise ValueError("rotation.job_zip_retention_days must be 0 (Off) or 30")
        return cls(**values, job_zip_retention_days=retention)


def _utc(epoch, fmt):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime(fmt)


def _digest(stream):
    return hashlib.file_digest(stream, "sha256").hexdigest()


def _verified_zip(temp, member, write_payload, metadata):
    with zipfile.ZipFile(temp, "x", zipfile.ZIP_DEFLATED) as archive:
        with archive.open(member, "w", force_zip64=True) as stream:
            expected = write_payload(stream)
        manifest = dict(metadata, product="agentchattr", rotation_version=1,
                        member=member, sha256=expected)
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
    with temp.open("r+b") as stream:
        os.fsync(stream.fileno())
    with zipfile.ZipFile(temp) as archive:
        if archive.namelist() != [member, "manifest.json"] or json.loads(
            archive.read("manifest.json")
        ) != manifest:
            raise ValueError("Rotation archive entries failed verification")
        with archive.open(member) as stream:
            if _digest(stream) != expected:
                raise ValueError("Rotation archive payload failed verification")


def _write_chunks(stream, chunks):
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(chunk)
        stream.write(chunk)
    return digest.hexdigest()


def _pending_path(source):
    return source.with_name(f".{source.name}.rotation")


def rotation_pending(source):
    return os.path.lexists(_pending_path(source))


def recover_rotation(source, directory, *, allow_live_changes=True):
    """Finish an interrupted archive publication before further writes."""
    pending = _pending_path(source)
    if not pending.exists():
        return
    transaction = json.loads(pending.read_text(encoding="utf-8"))
    archive_name = transaction["archive"]
    temp_name = transaction["temp"]
    if Path(archive_name).name != archive_name or Path(temp_name).name != temp_name:
        raise ValueError(f"Invalid rotation journal: {pending}")
    if source.exists():
        with source.open("rb") as stream:
            current = _digest(stream)
    else:
        current = None
    committed = current == transaction["live_sha256"] or (
        allow_live_changes and current != transaction["original_sha256"] and (directory / archive_name).is_file()
    )
    if not committed:
        (directory / archive_name).unlink(missing_ok=True)
    elif not (directory / archive_name).is_file():
        raise OSError(f"Missing committed rotation archive: {directory / archive_name}")
    (directory / temp_name).unlink(missing_ok=True)
    pending.unlink()


def _publish(source, destination, member, write_payload, metadata, live_digest, commit):
    directory = destination.parent
    directory.mkdir(parents=True, exist_ok=True)
    temp = directory / f".{destination.name}.{uuid4().hex}.tmp"
    pending = _pending_path(source)
    with source.open("rb") as stream:
        original_digest = _digest(stream)
    atomic_write_text(pending, json.dumps({"archive": destination.name, "temp": temp.name,
                                           "live_sha256": live_digest,
                                           "original_sha256": original_digest}))
    try:
        _verified_zip(temp, member, write_payload, metadata)
        os.replace(temp, destination)
        commit()
    except Exception:
        recover_rotation(source, directory, allow_live_changes=False)
        raise
    try:
        pending.unlink()
    except OSError:
        # Live replacement committed. Leave the journal for the next operation.
        log.exception("Could not remove committed rotation journal %s", pending)
    return destination


def archive_records(source, kind, timestamps, record_ids, chunks, live_lines, commit, now):
    directory = source.parent / "archive"
    _check_archive_directory(directory)
    first = _utc(min(timestamps, default=now), "%Y%m%d")
    last = _utc(max(timestamps, default=now), "%Y%m%d")
    stem = f"{kind}-{first}-{last}"
    sequence = 1
    while True:
        destination = directory / f"{stem}-{sequence:06d}.zip"
        if not os.path.lexists(destination) and (
            kind != "jobs" or not os.path.lexists(job_expiry_journal(destination))
        ):
            break
        sequence += 1
    member = "messages.jsonl" if kind == "messages" else "jobs.json"
    digest = hashlib.sha256()
    for line in live_lines():
        digest.update(line.encode("utf-8"))
    metadata = {"kind": kind, "records": len(record_ids), "ids": sorted(set(record_ids))}
    if kind == "jobs":
        metadata["rotated_at"] = now
    return _publish(
        source, destination, member, lambda stream: _write_chunks(stream, chunks()),
        metadata, digest.hexdigest(), commit,
    )


def archived_id(directory, kind, record_id):
    for path in sorted(directory.glob(f"{kind}-*.zip"), reverse=True):
        try:
            with zipfile.ZipFile(path) as archive:
                manifest = json.loads(archive.read("manifest.json"))
            if manifest.get("kind") == kind and record_id in manifest["ids"]:
                return path
        except (AttributeError, OSError, KeyError, RuntimeError, TypeError, ValueError, zipfile.BadZipFile):
            log.warning("Could not read rotation archive index %s", path)
    return None


def missing_record(store, kind, record_id, fallback=None):
    lookup = getattr(store, "archive_for_id", None)
    archive = lookup(record_id) if lookup is not None and type(record_id) is int else None
    if isinstance(archive, Path):
        return f"{kind} #{record_id} is archived in {archive.name}."
    return fallback or f"{kind} #{record_id} not found."


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def regular_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or _is_link(info):
        raise ValueError(f"Expected a regular file: {path}")
    return info


def _check_archive_directory(directory):
    directory = directory.absolute()
    try:
        for parent in (*reversed(directory.parents), directory):
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or _is_link(info):
                raise ValueError(f"Unsafe rotation archive directory: {parent}")
    except FileNotFoundError:
        return False
    return True


def archive_entries(directory):
    """List entries without traversing linked directories, or raise if uncertain."""
    return sorted(directory.iterdir()) if _check_archive_directory(directory) else []


def _archive_stat_signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def check_archive_unchanged(path, original):
    if _archive_stat_signature(regular_file(path)) != _archive_stat_signature(original):
        raise ValueError(f"Rotation archive changed during expiry: {path}")


@contextmanager
def open_regular_file(path, original):
    with open(path, "rb", opener=lambda name, flags: os.open(
        name, flags | getattr(os, "O_NOFOLLOW", 0)
    )) as stream:
        if _archive_stat_signature(os.fstat(stream.fileno())) != _archive_stat_signature(original):
            raise ValueError(f"Rotation file changed before opening: {path}")
        yield stream


def job_expiry_journal(path):
    return path.with_name(f".{path.name}.expiry.json")


def eligible_job_archives(directory, now):
    """Yield verified archive paths, stat snapshots, IDs, and upload references."""
    from attachment_storage import upload_references

    cutoff = now - JOB_ARCHIVE_RETENTION_DAYS * DAY
    for path in archive_entries(directory):
        if not JOB_ARCHIVE_NAME.fullmatch(path.name):
            continue
        try:
            info = regular_file(path)
            if info.st_nlink != 1:
                raise ValueError("Archive has multiple hard links")
            with open_regular_file(path, info) as stream:
                with zipfile.ZipFile(stream) as archive:
                    member = "jobs.json"
                    if archive.namelist() != [member, "manifest.json"]:
                        raise ValueError("Unexpected Job ZIP members")
                    manifest = json.loads(archive.read("manifest.json"))
                    if (manifest["product"] != "agentchattr" or manifest["kind"] != "jobs"
                            or type(manifest["rotation_version"]) is not int
                            or manifest["rotation_version"] != 1 or manifest["member"] != member):
                        raise ValueError("Unexpected rotation archive format")
                    if "rotated_at" not in manifest:
                        continue
                    created_at = manifest["rotated_at"]
                    if type(created_at) not in (int, float) or not 0 < created_at < 253402300800:
                        raise ValueError("Invalid archive creation time")
                    if created_at > cutoff:
                        continue
                    payload = archive.read(member)
                    if hashlib.sha256(payload).hexdigest() != manifest["sha256"]:
                        raise ValueError("Job archive checksum mismatch")
                    ids, messages = _verified_job_records(manifest, json.loads(payload))
                    paths = sorted(set(upload_references(messages, strict=True)))
            check_archive_unchanged(path, info)
        except ARCHIVE_READ_ERRORS:
            log.warning("Retained unreadable, malformed or unsafe Job ZIP %s", path.name)
            continue
        yield path, info, ids, paths


def _verified_job_records(manifest, records):
    from job_lifecycle import CLOSED, validate_lifecycle

    ids, uids, messages = [], set(), []
    if not isinstance(records, list) or not records:
        raise ValueError("Expected a nonempty list of Job records")
    for job in records:
        job_id, uid = job["id"], job["uid"]
        lifecycle, thread = job["lifecycle"], job["messages"]
        validate_lifecycle(lifecycle)
        if (type(job_id) is not int or job_id < 1 or not isinstance(uid, str) or not uid
                or uid in uids or lifecycle["core_id"] != CLOSED or not isinstance(thread, list)
                or not all(isinstance(message, dict) for message in thread)):
            raise ValueError("Invalid archived Job record")
        ids.append(job_id)
        uids.add(uid)
        messages.extend(thread)
    expected = manifest["ids"]
    if (type(manifest["records"]) is not int or manifest["records"] != len(ids)
            or len(set(ids)) != len(ids) or not isinstance(expected, list)
            or any(type(job_id) is not int for job_id in expected) or sorted(ids) != expected):
        raise ValueError("Job archive identities do not match manifest")
    return expected, messages


def archived_attachment_messages(directory, kind):
    """Read archived references, raising on corruption so cleanup retains uploads."""
    member = "messages.jsonl" if kind == "messages" else "jobs.json"
    for path in archive_entries(directory):
        if not path.name.lower().startswith(f"{kind}-") or path.suffix.lower() != ".zip":
            continue
        with open_regular_file(path, regular_file(path)) as source, zipfile.ZipFile(source) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            if (manifest["kind"] != kind or manifest["member"] != member
                    or archive.namelist() != [member, "manifest.json"]):
                raise ValueError(f"Unexpected archived attachment source: {path}")
            with archive.open(member) as stream:
                if _digest(stream) != manifest["sha256"]:
                    raise ValueError(f"Archive checksum mismatch: {path}")
            with archive.open(member) as stream:
                if kind == "messages":
                    for line in stream:
                        message = json.loads(line)
                        if not isinstance(message, dict):
                            raise ValueError(f"Invalid archived chat record: {path}")
                        yield message
                else:
                    jobs = json.load(stream)
                    if not isinstance(jobs, list):
                        raise ValueError(f"Invalid archived Job list: {path}")
                    for job in jobs:
                        thread = job["messages"]
                        if not isinstance(thread, list) or not all(isinstance(msg, dict) for msg in thread):
                            raise ValueError(f"Invalid archived Job thread: {path}")
                        yield from thread


def _windows_log_available(path):
    if os.name != "nt":
        return True
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                          wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    open_file.restype = wintypes.HANDLE
    if (handle := open_file(str(path.resolve()), 0x80000000, 0, None, 3, 0, None)) == wintypes.HANDLE(-1).value:
        error = ctypes.get_last_error()
        if error in (32, 33):  # sharing or lock violation
            return False
        raise ctypes.WinError(error)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle(handle)
    return True


def _rotate_log(path, directory, limits, now):
    with log_write_lock:
        recover_rotation(path, directory)
        age_file = path.with_name(f".{path.name}.started")
        if not path.is_file():
            age_file.unlink(missing_ok=True)
            return
        stat = path.stat()
        # On Windows st_ctime is creation time. On Unix our writer preserves
        # birth time when available and otherwise records first-write time.
        started = getattr(stat, "st_birthtime", stat.st_ctime)
        if age_file.exists() and age_file.stat().st_mtime <= stat.st_mtime:
            started = age_file.stat().st_mtime
        if not stat.st_size or (stat.st_size < limits.max_bytes and now - started < limits.max_days * DAY):
            return
        if not _windows_log_available(path):
            return

        def write_payload(target):
            with path.open("rb") as source:
                expected = _digest(source)
                source.seek(0)
                shutil.copyfileobj(source, target)
            return expected

        def remove_source():
            current = path.stat()
            if (current.st_size, current.st_mtime_ns, current.st_ino) != (
                stat.st_size, stat.st_mtime_ns, stat.st_ino
            ) or not _windows_log_available(path):
                raise OSError(f"Log changed or is in use: {path}")
            path.unlink()

        stamp = _utc(now, "%Y%m%dT%H%M%SZ")
        destination = directory / f"{path.name}-{stamp}-{uuid4().hex[:8]}.zip"
        _publish(path, destination, path.name, write_payload,
                 {"kind": "server-log", "rotated_at": now}, None, remove_source)
        age_file.unlink(missing_ok=True)


def maintain_logs(data_dir, limits, now, *, legacy_team_log=None):
    directory = data_dir / "logs"
    paths = [data_dir / name for name in SERVER_LOGS]
    if legacy_team_log is not None and legacy_team_log not in paths:
        paths.append(legacy_team_log)
    for path in paths:
        try:
            _rotate_log(path, directory, limits, now)
        except (OSError, ValueError, zipfile.BadZipFile):
            log.exception("Could not rotate server log %s", path)
    for path in directory.glob("*.zip"):
        if not any(path.name.startswith(f"{name}-") for name in SERVER_LOGS):
            continue
        try:
            with zipfile.ZipFile(path) as archive:
                manifest = json.loads(archive.read("manifest.json"))
            if manifest.get("kind") == "server-log" and now - manifest["rotated_at"] > limits.server_retention_days * DAY:
                path.unlink()
        except (AttributeError, OSError, KeyError, RuntimeError, TypeError, ValueError, zipfile.BadZipFile):
            log.exception("Could not check server log expiry for %s", path)


class ServerLogStream:
    """Open for each write so the active Windows log can be rotated in place."""

    encoding = "utf-8"
    errors = "backslashreplace"

    def __init__(self, path):
        self.path = path

    def write(self, text):
        if not text:
            return 0
        with log_write_lock:
            recover_rotation(self.path, self.path.parent / "logs")
            new = not self.path.exists()
            if new:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                marker = self.path.with_name(f".{self.path.name}.started")
                marker.touch()
            with self.path.open("a", encoding=self.encoding, errors=self.errors) as stream:
                return stream.write(text)

    def flush(self):
        pass

    def isatty(self):
        return False


def maintain(data_dir, messages, jobs, limits, *, legacy_team_log=None):
    now = time.time()
    maintain_logs(data_dir, limits, now, legacy_team_log=legacy_team_log)
    if history_maintenance_lock.acquire(blocking=False):
        try:
            for store in (messages, jobs):
                try:
                    store.rotate(limits, now)
                except (OSError, ValueError, zipfile.BadZipFile):
                    log.exception("Could not rotate %s", type(store).__name__)
            if limits.job_zip_retention_days:
                try:
                    jobs.expire_archives(now)
                except ARCHIVE_READ_ERRORS:
                    log.exception("Could not expire closed Job ZIPs")
        finally:
            history_maintenance_lock.release()

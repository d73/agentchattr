"""Track human mention delivery independently of terminal input acceptance."""

import json
import logging
import threading
from collections import OrderedDict
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from atomic_io import atomic_write_text

log = logging.getLogger(__name__)
RECENT_RECEIPTS = 4096


@dataclass(frozen=True)
class PendingMention:
    message_id: int
    terminal_accepted: bool | None = None
    followup_sent: bool = False


class MentionRecovery:
    def __init__(self, directory: Path):
        self._path = directory / "mention_recovery.json"
        self._lock = threading.Lock()
        self._pending: dict[tuple[str, str], PendingMention] = {}
        # Routing runs asynchronously after the saved message becomes readable.
        self._receipts: OrderedDict[tuple[str, int], None] = OrderedDict()
        try:
            rows = json.loads(self._path.read_text(encoding="utf-8"))
            self._pending = {
                (row["identity"], row["channel"]): PendingMention(**row["mention"])
                for row in rows
            }
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError):
            log.exception("Could not load pending mention recovery state")

    def _save_locked(self, pending):
        rows = [
            {"identity": identity, "channel": channel, "mention": asdict(mention)}
            for (identity, channel), mention in pending.items()
        ]
        self._path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self._path, json.dumps(rows))
        self._pending = pending

    def track(self, identity: str, channel: str, message_id: int):
        with self._lock:
            key = (identity, channel)
            current = self._pending.get(key)
            if (identity, message_id) in self._receipts or (current and current.message_id >= message_id):
                return
            self._save_locked({**self._pending, key: PendingMention(message_id)})

    def delivered(self, identity: str, messages: list[dict]):
        with self._lock:
            pending = self._pending.copy()
            for message in messages:
                if message.get("sender_kind") != "human":
                    continue
                message_id = message["id"]
                receipt = (identity, message_id)
                self._receipts[receipt] = None
                self._receipts.move_to_end(receipt)
                if len(self._receipts) > RECENT_RECEIPTS:
                    self._receipts.popitem(last=False)
                key = (identity, message.get("channel", "general"))
                current = pending.get(key)
                if current and current.message_id == message_id:
                    del pending[key]
                    log.info("MCP returned human mention #%s for registration %s", message_id, identity)
            if pending != self._pending:
                # MCP is already returning these messages. Honor that receipt in this
                # process even if persistence is temporarily unavailable.
                self._pending = pending
                self._save_locked(pending)

    def terminal_attempt(self, identity: str, message_id: int, accepted: bool):
        log.info("Terminal attempt for human mention #%s registration %s: %s",
                 message_id, identity, "accepted" if accepted else "unconfirmed")
        with self._lock:
            for key, current in self._pending.items():
                if key[0] == identity and current.message_id == message_id:
                    if current.terminal_accepted is None:
                        self._save_locked({**self._pending, key: replace(current, terminal_accepted=accepted)})
                    return

    def has_pending_followup(self, identity: str) -> bool:
        with self._lock:
            return any(
                key[0] == identity and mention.terminal_accepted is not None and not mention.followup_sent
                for key, mention in self._pending.items()
            )

    def claim(self, identity: str, get_message, *, reserved_id: int | None = None) -> dict | None:
        """Reserve at most one ordinary follow-up for an attempted, unread watermark."""
        with self._lock:
            pending = self._pending.copy()
            for key, current in self._pending.items():
                if key[0] != identity:
                    continue
                message = get_message(current.message_id)
                if not message or message.get("channel", "general") != key[1]:
                    del pending[key]
                    continue
                if reserved_id is not None:
                    needs_followup = reserved_id == current.message_id and current.followup_sent
                else:
                    needs_followup = current.terminal_accepted is not None and not current.followup_sent
                    if needs_followup:
                        pending[key] = replace(current, followup_sent=True)
                if needs_followup:
                    if pending != self._pending:
                        self._save_locked(pending)
                    return {"channel": key[1], "message_id": current.message_id}
            if pending != self._pending:
                self._save_locked(pending)
            return None

    def rename_channel(self, old_name: str, new_name: str):
        with self._lock:
            pending = {
                (identity, new_name if channel == old_name else channel): mention
                for (identity, channel), mention in self._pending.items()
            }
            if pending != self._pending:
                self._save_locked(pending)

    def delete_channel(self, name: str):
        with self._lock:
            pending = {key: mention for key, mention in self._pending.items() if key[1] != name}
            if pending != self._pending:
                self._save_locked(pending)

    def prune(self, get_identity_ids):
        with self._lock:
            retained = get_identity_ids()
            pending = {key: mention for key, mention in self._pending.items() if key[0] in retained}
            if pending != self._pending:
                self._save_locked(pending)
            for key in tuple(self._receipts):
                if key[0] not in retained:
                    del self._receipts[key]

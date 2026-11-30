"""Canonical Job lifecycle states and legal state changes."""

TODO = "core.todo"
ACTIVE = "core.active"
CLOSED = "core.closed"
LEGACY_STATUS = {TODO: "open", ACTIVE: "done", CLOSED: "archived"}
CORE_STATUS = {alias: state for state, alias in LEGACY_STATUS.items()} | {
    state: state for state in LEGACY_STATUS
}

FLAGS = {"paused", "attention", "error"}
AGENT_CLOSE_KINDS = ("assigning_agent", "job_leader")
MANUAL_CHANGES = {
    "start": (TODO, ACTIVE),
    "return_to_backlog": (ACTIVE, TODO),
    "complete": (ACTIVE, CLOSED),
}


def core_status(value):
    return CORE_STATUS.get(value) if isinstance(value, str) else None


def new_lifecycle(core=TODO):
    return {"core_id": core, "stage_id": None, "managed_by": "manual",
            "flags": [], "close_outcome": None, "version": 0}


def read_lifecycle(state):
    """Normalize legacy workflow fields while checking the stored Job state."""
    if not isinstance(state, dict):
        raise ValueError("invalid Job lifecycle")
    lifecycle = dict(state, managed_by="manual", stage_id=None)
    validate_lifecycle(lifecycle)
    return lifecycle


def validate_lifecycle(state):
    if not isinstance(state, dict):
        raise ValueError("invalid Job lifecycle")
    core = state.get("core_id")
    if not isinstance(core, str) or core not in LEGACY_STATUS:
        raise ValueError("unknown Job core state")
    if state.get("managed_by") != "manual" or state.get("stage_id") is not None:
        raise ValueError("invalid manual Job lifecycle")
    outcome = state.get("close_outcome")
    if outcome not in (None, "completed", "cancelled") or (outcome is not None and core != CLOSED):
        raise ValueError("invalid Job close outcome")
    flags, version = state.get("flags"), state.get("version")
    if (not isinstance(flags, list) or not all(isinstance(flag, str) and flag in FLAGS for flag in flags)
            or len(set(flags)) != len(flags) or type(version) is not int or version < 0):
        raise ValueError("invalid Job lifecycle flags or version")


def next_lifecycle(current, event, actor_kind, *, reason=None, flags=None, approved_reopen=False):
    """Apply one event from a human or an agent authorized by the Job store."""
    if (actor_kind != "human" and (actor_kind, event) != ("assigned_agent", "start")
            and not (event == "complete" and actor_kind in AGENT_CLOSE_KINDS)):
        return None
    core = current["core_id"]
    updated = dict(current)
    if event == "reopen":
        if (core != CLOSED
                or current["close_outcome"] != "completed" or approved_reopen is not True or not reason):
            return None
        updated.update(core_id=ACTIVE, close_outcome=None, flags=[])
    else:
        if core == CLOSED:
            return None
        if event == "set_flags":
            updated["flags"] = flags
        elif event == "cancel":
            updated.update(core_id=CLOSED, close_outcome="cancelled", flags=[])
        else:
            change = MANUAL_CHANGES.get(event)
            if not change or core != change[0]:
                return None
            updated.update(core_id=change[1])
        if event == "complete":
            updated.update(close_outcome="completed", flags=[])

    updated["version"] += 1
    validate_lifecycle(updated)
    return updated

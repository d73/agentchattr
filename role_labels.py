"""Role labels accepted by wrapper registration."""

import re

# Match the role picker's ROLE_PRESETS in static/chat.js.
PRESET_ROLES = frozenset({
    "planner", "designer", "architect", "builder", "reviewer",
    "researcher", "red team", "wry", "unhinged", "hype",
})


def validate_role_label(value: object) -> str:
    if isinstance(value, str):
        role = value.strip()
        if role and len(role) <= 20 and value.splitlines() == [value]:
            return role
    raise ValueError("role must be a single line of 1 to 20 characters")


def mention_role(role: str) -> tuple[str, str]:
    """Return the typed alias and display label for a role."""
    label = role.strip()
    alias = re.sub(r"[^\w-]+", "-", label.lower()).strip("-") or label.lower()
    if alias in {"leader", "leaders"}:
        return "leaders", "Leaders"
    if alias in {"worker", "workers"}:
        return "workers", "Workers"
    return alias, label


def is_leader_role(role: object) -> bool:
    return isinstance(role, str) and mention_role(role)[0] == "leaders"

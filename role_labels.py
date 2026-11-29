"""Role labels accepted by wrapper registration."""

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

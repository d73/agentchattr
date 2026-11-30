"""Message routing based on @mentions with per-channel loop guard."""

import re

from role_labels import mention_role


def without_code(text: str) -> str:
    """Remove Markdown backtick code so examples do not become mentions."""
    lines = []
    fence = ""
    for line in text.splitlines(keepends=True):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if marker and marker[1].startswith(fence):
                fence = ""
                lines.append(line[marker.end():])
        elif marker:
            fence = marker[1]
            lines.append("\n" if line.endswith("\n") else "")
        else:
            lines.append(line)
    return re.sub(r"(`+)([\s\S]*?)\1", " ", "".join(lines))


class Router:
    def __init__(self, agent_names: list[str], default_mention: str = "both",
                 max_hops: int = 4, online_checker=None, roles_checker=None):
        self.default_mention = default_mention
        self.max_hops = max_hops
        self._online_checker = online_checker  # callable() -> set of online agent names
        self._roles_checker = roles_checker  # callable() -> {agent name: role}
        # Per-channel state: { channel: { hop_count, paused, guard_emitted } }
        self._channels: dict[str, dict] = {}
        self.update_agents(agent_names)

    def _get_ch(self, channel: str) -> dict:
        if channel not in self._channels:
            self._channels[channel] = {
                "hop_count": 0,
                "paused": False,
                "guard_emitted": False,
            }
        return self._channels[channel]

    def parse_mentions(self, text: str) -> list[str]:
        return self._parse_mentions(text, self._mention_roster)[0]

    def _parse_mentions(self, text, roster):
        agent_names, mention_pattern = roster
        role_targets = self._role_targets(agent_names)
        if role_targets:
            mention_pattern = _mention_pattern(agent_names | role_targets.keys())
        mentions = set()
        matched_role = False
        online = None
        # Mentions shown as code are examples or references, not recipients.
        text = without_code(text)
        for match in mention_pattern.finditer(text):
            name = match.group(1).lower()
            if name in ("both", "all") or name in role_targets:
                if online is None:
                    online = agent_names.intersection(self._online_checker()) if self._online_checker else agent_names
                if name in role_targets:
                    matched_role = True
                    mentions.update(online.intersection(role_targets[name]))
                else:
                    mentions.update(online)
            else:
                mentions.add(name)
        return list(mentions), matched_role

    def _role_targets(self, agent_names):
        if self._roles_checker is None:
            return {}
        groups = {"leaders": set(), "workers": set()}
        labels = {}
        for name, role in self._roles_checker().items():
            alias, label = mention_role(role)
            if not alias or alias in {"all", "both"}:
                continue
            groups.setdefault(alias, set()).add(name.lower())
            if label.lower() != alias:
                labels[label.lower()] = alias
        # An exact agent handle takes precedence over a role alias.
        aliases = groups | {label: groups[alias] for label, alias in labels.items()}
        return {alias: names for alias, names in aliases.items() if alias not in agent_names}

    def get_targets(self, text: str, channel: str = "general", *,
                    sender_is_agent: bool, allow_default: bool = True) -> list[str]:
        """Apply the loop guard before callers resolve mentions to identities."""
        ch = self._get_ch(channel)
        roster = self._mention_roster
        mentions, matched_role = self._parse_mentions(text, roster)

        if not sender_is_agent:
            # Human message resets hop counter and unpauses
            ch["hop_count"] = 0
            ch["paused"] = False
            ch["guard_emitted"] = False
            if re.match(r"^\s*/(?:summary|summarise|ping)(?:\s|$)", text, re.IGNORECASE):
                return mentions
            if not mentions:
                if not allow_default or matched_role:
                    return []
                if self.default_mention in ("both", "all"):
                    return list(roster[0])
                elif self.default_mention == "none":
                    return []
                return [self.default_mention]
            return mentions
        else:
            # Agent message: blocked while loop guard is active
            if ch["paused"]:
                return []
            # Only route if explicit @mention
            if not mentions:
                return []
            ch["hop_count"] += 1
            if ch["hop_count"] > self.max_hops:
                ch["paused"] = True
                return []
            return mentions

    def continue_routing(self, channel: str = "general"):
        """Resume after loop guard pause."""
        ch = self._get_ch(channel)
        ch["hop_count"] = 0
        ch["paused"] = False
        ch["guard_emitted"] = False

    def is_paused(self, channel: str = "general") -> bool:
        return self._get_ch(channel)["paused"]

    def is_guard_emitted(self, channel: str = "general") -> bool:
        return self._get_ch(channel)["guard_emitted"]

    def set_guard_emitted(self, channel: str = "general"):
        self._get_ch(channel)["guard_emitted"] = True

    def update_agents(self, names: list[str]):
        """Publish the matching pattern and its agent names together."""
        agent_names = frozenset(n.lower() for n in names)
        self._mention_roster = (agent_names, _mention_pattern(agent_names))


def _mention_pattern(names):
    alternatives = "|".join(re.escape(name) for name in sorted(set(names) | {"both", "all"}, key=lambda name: (-len(name), name)))
    return re.compile(rf"@({alternatives})(?![\w-])", re.IGNORECASE)

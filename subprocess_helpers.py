"""Shared options for subprocesses that should run without a console window."""

import subprocess
from pathlib import Path


def run_hidden(command, **options):
    options.setdefault("creationflags", getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return subprocess.run(command, **options)


def git_probe(*args: str) -> str:
    """Read stripped Git output for the AgentChattr checkout."""
    return run_hidden(
        ["git", *args], cwd=Path(__file__).parent,
        capture_output=True, text=True, timeout=5,
    ).stdout.strip()

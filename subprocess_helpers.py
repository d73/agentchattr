"""Shared options for subprocesses that should run without a console window."""

import subprocess


def run_hidden(command, **options):
    options.setdefault("creationflags", getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return subprocess.run(command, **options)

"""Shared options for subprocesses that should run without a console window."""

import subprocess


def run_hidden(command, **options):
    return subprocess.run(command, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **options)

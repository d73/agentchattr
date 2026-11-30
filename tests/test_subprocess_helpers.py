import subprocess
import unittest
from unittest.mock import patch

from subprocess_helpers import run_hidden


class HiddenSubprocessTests(unittest.TestCase):
    def test_defaults_to_the_hidden_flag(self):
        with patch.object(subprocess, "run") as run:
            result = run_hidden(["git", "--version"], timeout=5)

        run.assert_called_once_with(
            ["git", "--version"], timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertIs(result, run.return_value)

    def test_keeps_explicit_creation_flags(self):
        new_console = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10)
        for flags in (0, new_console):
            with self.subTest(flags=flags), patch.object(subprocess, "run") as run:
                run_hidden(["git", "--version"], creationflags=flags)
                run.assert_called_once_with(["git", "--version"], creationflags=flags)

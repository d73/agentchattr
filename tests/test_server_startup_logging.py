import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("powershell.exe")


@unittest.skipUnless(os.name == "nt" and POWERSHELL, "Windows PowerShell launcher")
class ServerStartupLoggingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="startup-log-")))
        (self.root / "windows").mkdir()
        for name in ("run.py", "config_loader.py", "rotation.py", "atomic_io.py",
                     "windows/server_ctl.ps1", "windows/server_ctl_lib.ps1"):
            shutil.copy2(ROOT / name, self.root / name)
        self.data = self.root / "synthetic data"
        self.data.mkdir()
        self.stderr = self.data / "server-startup.stderr.log"
        self.stderr.write_text("previous run sentinel\n" * 512, encoding="utf-8")
        self.env = {
            **os.environ,
            "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
            "AGENTCHATTR_DATA_DIR": str(self.data),
        }
        self.env.pop("AGENTCHATTR_PORT", None)

    def run_hidden(self, args):
        return subprocess.run(
            args, cwd=self.root, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=35, encoding="utf-8", errors="replace",
        )

    def launch(self):
        return self.run_hidden([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                                str(self.root / "windows" / "server_ctl.ps1"), "start"])

    def assert_logged_config_failure(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("TOMLDecodeError", result.stdout)
        self.assertNotIn("previous run sentinel", result.stdout)
        log = self.stderr.read_text(encoding="utf-8")
        self.assertIn("previous run sentinel", log)
        self.assertIn("TOMLDecodeError", log)

    def test_broken_config_during_launcher_probe_reaches_log_and_details(self):
        (self.root / "config.toml").write_text("[server\n", encoding="utf-8")
        self.env["AGENTCHATTR_DATA_DIR"] = self.data.name
        result = self.launch()
        self.assertIn("Could not read the server configuration", result.stdout)
        self.assert_logged_config_failure(result)

    def test_config_broken_after_probe_reaches_child_log_and_current_run_details(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        (self.root / "config.toml").write_text(f"[server]\nport = {port}\n", encoding="utf-8")
        # The child exits before importing application dependencies. Stub only
        # the launcher's dependency probe so the hidden test stays offline.
        venv = self.root / ".venv"
        result = self.run_hidden([sys._base_executable, "-m", "venv", "--without-pip", str(venv)])
        self.assertEqual(result.returncode, 0, result.stdout)
        for module in ("fastapi", "uvicorn", "mcp"):
            (self.root / f"{module}.py").touch()
        (self.root / "sitecustomize.py").write_text(
            "import sys\n"
            "from pathlib import Path\n"
            "if '--capture-server-output' in sys.argv:\n"
            "    Path('config.toml').write_text('[server\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        self.env["PYTHONPATH"] = str(self.root)

        result = self.launch()
        self.assertIn("Server exited during startup", result.stdout)
        self.assert_logged_config_failure(result)

    def test_details_cap_the_current_run_and_keep_the_latest_error(self):
        self.env["STARTUP_TEST_LOG"] = str(self.stderr)
        command = (
            ". './windows/server_ctl_lib.ps1'; "
            "$path = $env:STARTUP_TEST_LOG; $cursor = Get-StartupLogCursor $path; "
            "[IO.File]::AppendAllText($path, 'earlier current output' + ('x' * 5000) + 'latest startup error'); "
            "Read-StartupLog $path $cursor"
        )
        result = self.run_hidden([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command])
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("[Earlier startup output omitted]", result.stdout)
        self.assertIn("latest startup error", result.stdout)
        self.assertNotIn("earlier current output", result.stdout)
        self.assertNotIn("previous run sentinel", result.stdout)
        self.assertLess(len(result.stdout), 4200)

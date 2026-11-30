"""Check CLI updates and start missing Codex, Claude, and Agy sessions."""

import argparse
import importlib.util
import json
import os
import platform
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import tempfile
from contextlib import contextmanager
import urllib.error
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from config_loader import load_config
from rotation import TEAM_OUTPUT
from subprocess_helpers import run_hidden

AGENTS = ("codex", "claude", "antigravity")
LABELS = {"codex": "Codex", "claude": "Claude", "antigravity": "Agy"}


def read_json(url):
    request = urllib.request.Request(url, headers={"User-Agent": "agentchattr-team-launcher"})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def version_number(text):
    match = re.search(r"(?<!\d)(\d+\.\d+\.\d+)(?!\d)", text)
    if not match:
        raise ValueError("unrecognized version response")
    return tuple(map(int, match[1].split(".")))


def check_updates(commands, env):
    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "amd64"
    sources = {
        "codex": ("https://api.github.com/repos/openai/codex/releases/latest", "tag_name"),
        "claude": ("https://api.github.com/repos/anthropics/claude-code/releases/latest", "tag_name"),
        # Manifest endpoint used by https://antigravity.google/cli/install.ps1.
        "antigravity": ("https://antigravity-cli-auto-updater-974169037036.us-central1.run.app"
                        f"/manifests/windows_{arch}.json", "version"),
    }
    for name, command in commands.items():
        installed = "unknown"
        try:
            result = run_hidden([command, "--version"], env=env, capture_output=True,
                                text=True, timeout=10, check=True)
            current = version_number(result.stdout)
            installed = ".".join(map(str, current))
            url, key = sources[name]
            latest = version_number(read_json(url)[key])
            state = "update available" if latest > current else "up to date or newer"
            available = ".".join(map(str, latest))
            print(f"{LABELS[name]}: installed {installed}; latest {available} ({state}).")
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            print(f"{LABELS[name]}: installed {installed}; update check unavailable ({type(exc).__name__}); continuing.")


def process_inventory():
    # Query processes rather than persisted presence, which can be stale after a crash.
    script = ("$ErrorActionPreference='Stop'; Get-CimInstance Win32_Process | "
              "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress")
    try:
        result = run_hidden(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, timeout=20, check=True)
        processes = json.loads(result.stdout)
        if isinstance(processes, dict):
            processes = [processes]
        if not isinstance(processes, list):
            raise ValueError("invalid process inventory")
        return processes
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Cannot inspect running agents; refusing to risk duplicate sessions.") from exc


def running_agents(processes, commands, unrelated=None):
    running = set()
    for process in processes:
        executable = (process.get("Name") or "").lower()
        line = (process.get("CommandLine") or "").replace("\\", "/").lower()
        for name, command in commands.items():
            cli = Path(command).stem.lower()
            # Only executable processes count: terminal shells may retain old command text.
            wrapper = (executable.startswith("python") and
                       re.search(r'(?<![\w-])wrapper(?:_api)?\.py"?\s+"?' + re.escape(name) + r'(?:"?\s|"?$)', line))
            native = executable == cli + ".exe"
            if name == "codex" and ("/app-server-daemon/" in line or
                                    re.search(r'(?:^|\s)app-server(?:\s|$)', line)):
                native = False
            node_cli = (executable == "node.exe" and
                        re.search(r'/(?:' + re.escape(cli) + r')(?:/bin/[^\s"]+|\.(?:js|cjs|mjs))(?:"|\s|$)', line))
            if name == "claude" and executable == "node.exe":
                node_cli = node_cli or re.search(r'/@anthropic-ai/claude-code/cli\.js(?:"|\s|$)', line)
            # Executable names alone also match Desktop, IDE, and unrelated CLI sessions.
            attached = False
            if name == "codex":
                attached = bool(re.search(r'(?<![\w.])mcp_servers\.agentchattr\.url\s*=', line))
            elif name == "claude":
                attached = bool(re.search(
                    r'--mcp-config(?:=|\s+)(?:"[^"\r\n]*agentchattr/[^"\r\n]*\.json"|'
                    r'[^\s"]*agentchattr/[^\s"]*\.json(?:\s|$))', line))
            # Agy uses a settings file without CLI arguments: only its wrapper proves membership.
            if wrapper or ((native or node_cli) and attached):
                running.add(name)
            elif (native or node_cli) and unrelated is not None:
                unrelated.add(name)
    return running


def inspect_agents(commands):
    unrelated = set()
    active = running_agents(process_inventory(), commands, unrelated)
    for name in AGENTS:
        if name in unrelated - active:
            print(f"{LABELS[name]}: another app or CLI session was found outside the team; "
                  "it will not block team startup.")
    return active


@contextmanager
def startup_lock():
    import msvcrt
    # Per-user, across checkouts. Windows releases the byte lock even after a crash.
    path = Path(tempfile.gettempdir()) / "agentchattr-team-start.lock"
    with path.open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("Another team launcher is starting. Try again when it finishes.") from exc
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def find_conemu(env):
    """Return the ConEmu executable path, or None to fall back to plain consoles."""
    override = env.get("AGENTCHATTR_CONEMU")
    if override:
        return override if Path(override).is_file() else None
    for base in (env.get("ProgramFiles"), env.get("ProgramFiles(x86)")):
        if base:
            for exe in ("ConEmu64.exe", "ConEmu.exe"):
                candidate = Path(base) / "ConEmu" / exe
                if candidate.is_file():
                    return str(candidate)
    return shutil.which("ConEmu64.exe", path=env.get("PATH")) or shutil.which("ConEmu.exe", path=env.get("PATH"))


def server_session_token(url):
    try:
        # The local page supplies the session token. Keep it in memory and
        # send it only as an HTTP header to the selected loopback server.
        with urllib.request.urlopen(url, timeout=1) as response:
            marker = re.search(rb'window\.__SESSION_TOKEN__="([0-9a-f]{64})";', response.read())
        return marker.group(1).decode("ascii") if marker else None
    except (OSError, urllib.error.URLError):
        return None


def server_registrations(url, token):
    request = urllib.request.Request(
        f"{url}/api/launcher/registrations", headers={"X-Session-Token": token}
    )
    try:
        with urllib.request.urlopen(request, timeout=1) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        if 500 <= exc.code < 600:
            raise ConnectionError("AgentChattr registration status is temporarily unavailable.") from exc
        raise RuntimeError("Cannot read registrations from the selected AgentChattr server. "
                           "Update or restart it before starting the team.") from exc
    except OSError as exc:
        raise ConnectionError("Cannot reach the selected AgentChattr server for registration status.") from exc
    except ValueError as exc:
        raise RuntimeError("The selected AgentChattr server returned invalid registration status.") from exc
    bases = payload.get("registered_bases") if isinstance(payload, dict) else None
    if not isinstance(bases, list) or not all(isinstance(base, str) for base in bases):
        raise RuntimeError("The selected AgentChattr server returned invalid registration status.")
    return set(bases)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check setup without starting anything")
    args = parser.parse_args()
    if os.name != "nt":
        raise RuntimeError("Use this launcher on Windows.")

    # Explorer can inherit PATH from before agy was installed.
    env = os.environ.copy()
    extra_bins = [Path(env.get("LOCALAPPDATA", "")) / "agy" / "bin",
                  Path.home() / ".local" / "bin"]
    env["PATH"] = os.pathsep.join(map(str, extra_bins)) + os.pathsep + env.get("PATH", "")
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"

    config = load_config(ROOT)
    commands = {}
    for name in AGENTS:
        agent = config.get("agents", {}).get(name)
        if not agent:
            raise RuntimeError(f"Agent {name!r} is missing from config.toml.")
        command = agent.get("command", name)
        commands[name] = shutil.which(command, path=env.get("PATH"))
        if not commands[name]:
            raise RuntimeError(f"{name}: {command!r} is not installed/on PATH. Install and sign in first.")
    for module in ("fastapi", "uvicorn", "mcp"):
        if importlib.util.find_spec(module) is None:
            raise RuntimeError(f"Missing dependency {module}. Run start_team.bat to install dependencies.")

    host = config.get("server", {}).get("host", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost"):
        raise RuntimeError("This launcher requires server.host = 127.0.0.1 or localhost.")
    port = int(config.get("server", {}).get("port", 8300))
    url = f"http://127.0.0.1:{port}"
    check_updates(commands, env)
    if args.check:
        active = inspect_agents(commands)
        for name in AGENTS:
            print(f"{LABELS[name]}: {'already running' if name in active else 'ready to start'}.")
        print(f"Setup OK: {url}; Codex, Claude, Agy. No sessions started.")
        return

    with startup_lock():
        data_dir = ROOT / config.get("server", {}).get("data_dir", "./data")
        start_team(url, env, commands, data_dir=data_dir)


def start_team(url, env, commands, *, data_dir=None):
    # Fail closed before starting the server if process inspection is unavailable.
    inspect_agents(commands)

    token = server_session_token(url)
    if not token:
        print(f"Starting agentchattr at {url}...", flush=True)
        log_path = (data_dir if data_dir is not None else ROOT / "data") / TEAM_OUTPUT
        server = subprocess.Popen(
            [sys.executable, "-u", str(ROOT / "run.py"), "--capture-server-output", "team",
             "--startup-error-log", str(log_path)],
            cwd=ROOT, env=env, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        deadline = time.monotonic() + 30
        while not token:
            if server.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError(f"Server did not become ready. See {log_path}")
            time.sleep(0.5)
            token = server_session_token(url)
        print(f"agentchattr is ready at {url}.")
    else:
        print(f"Reusing the server at {url}")

    conemu = find_conemu(env)
    print(f"Opening agent terminals in {'ConEmu' if conemu else 'separate console windows'}.")
    for name in AGENTS:
        if name in server_registrations(url, token):
            print(f"{LABELS[name]}: already registered with this server; skipped.")
            continue
        print(f"Launching {LABELS[name]}...", flush=True)
        # cmd /k keeps errors visible; each interactive CLI needs its own console.
        wrapper_args = [sys.executable, str(ROOT / "wrapper.py"), name]
        if name == "codex":
            wrapper_args += ["--", "--no-daemon", "--approve-for-me"]  # no shared background server; auto-review approvals
        command = subprocess.list2cmdline(wrapper_args)
        shell = subprocess.list2cmdline([env.get("COMSPEC", "cmd.exe")])
        inner = f'{shell} /d /s /k "{command}"'
        if conemu:
            # -Single hands the tab to the running ConEmu window, so this launcher exits
            # immediately; startup is confirmed by the server registration below.
            console = subprocess.Popen(
                f'"{conemu}" -Single -run {inner} -new_console:d:"{ROOT.as_posix()}":t:"{LABELS[name]}"',
                cwd=ROOT, env=env,
            )
        else:
            console = subprocess.Popen(inner, cwd=ROOT, env=env,
                                       creationflags=subprocess.CREATE_NEW_CONSOLE)
        deadline = time.monotonic() + 15
        while True:
            try:
                if name in server_registrations(url, token):
                    break
            except ConnectionError:
                # Startup already began, so keep polling this child within
                # the original deadline instead of treating it as missing.
                pass
            if (not conemu and console.poll() is not None) or time.monotonic() >= deadline:
                raise RuntimeError(f"Cannot confirm {LABELS[name]} startup. "
                                   "No registration was confirmed on this server. "
                                   "Check its terminal before retrying.")
            time.sleep(1)
        print(f"{LABELS[name]}: started and registered with this server.")
    webbrowser.open(url)
    print("Use @mentions in chat to invite the agents into a conversation.")
    print("Run this launcher again to start only missing agents.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

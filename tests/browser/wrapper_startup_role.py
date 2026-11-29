"""Verify the startup role in a connected Chromium tab and in wrapper prompts."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit
from urllib.request import urlopen
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from agent_pill_order import ROOT, free_ports, server


ROLE = "Release Reviewer"
EDITED_ROLE = "Builder"
EXPLICIT_NAME = "role-check"
WRAPPER_BACKEND = r"""
import json
from pathlib import Path
import sys
from unittest.mock import patch

import config_loader
import wrapper

capture = Path(sys.argv.pop(1))
platform = __import__("wrapper_windows" if sys.platform == "win32" else "wrapper_unix")
load_config = config_loader.load_config


def fixture_config(root):
    config = load_config(root)
    config["agents"]["codex"]["command"] = sys.executable
    config["agents"]["codex"]["cwd"] = str(capture.parent)
    return config


def run_agent(*, start_watcher, **kwargs):
    def record_prompt(prompt):
        with capture.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(prompt) + "\n")
    start_watcher(record_prompt)
    sys.stdin.readline()


with (
    patch.object(config_loader, "load_config", fixture_config),
    patch.object(platform, "get_activity_checker", return_value=lambda: False),
    patch.object(platform, "run_agent", run_agent),
):
    wrapper.main()
"""


@contextmanager
def launch_wrapper(directory, ports, name):
    web, http, sse = ports
    output = directory / "prompts.jsonl"
    log_path = directory / "wrapper.log"
    args = [
        sys.executable, "-u", "-c", WRAPPER_BACKEND, str(output),
        "codex", "--port", str(web), "--mcp-http-port", str(http),
        "--mcp-sse-port", str(sse), "--data-dir", str(directory / "data"),
        "--role", ROLE,
    ]
    if name:
        args.extend(["--name", name])
    env = os.environ.copy()
    env.pop("TERMGRID_BRIDGE_PORT", None)
    env.pop("TERMGRID_BRIDGE_TOKEN", None)
    with log_path.open("w", encoding="utf-8") as log, subprocess.Popen(
        args, cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=log,
        stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        try:
            yield output
        except Exception as exc:
            exc.add_note(log_path.read_text(encoding="utf-8"))
            raise
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=8)


def get_roles(url):
    with urlopen(f"{url}/api/roles", timeout=5) as response:
        return json.load(response)


def trigger_and_read_prompt(directory, capture, agent, trigger, expected, index):
    queue = directory / "data" / f"{agent}_queue.d"
    queue.mkdir(exist_ok=True)
    temporary = queue / f"{index}.tmp"
    temporary.write_text(json.dumps(trigger), encoding="utf-8")
    temporary.rename(temporary.with_suffix(".json"))

    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if capture.exists():
            lines = capture.read_text(encoding="utf-8").splitlines(keepends=True)
            if len(lines) == index and lines[-1].endswith("\n"):
                prompt = json.loads(lines[-1])
                assert f"read {expected}" in prompt, prompt
                return prompt
        time.sleep(0.05)
    raise AssertionError(f"Wrapper did not deliver prompt {index} for {expected}")


def click_role(page, url, pill, picker, name, role):
    with page.expect_response(lambda response: (
        response.url == f"{url}/api/roles/{name}" and response.request.method == "POST"
    )) as role_write:
        picker.locator(f'.pill-role-chip[data-role="{role}"]').click()
    assert role_write.value.ok, f"Picker role write returned HTTP {role_write.value.status}"
    assert get_roles(url).get(name, "") == role
    pill.click()
    expect(picker.locator(".pill-role-chip.active")).to_have_attribute("data-role", role)


def check_startup_role(page, directory, name):
    ports = free_ports()
    statuses = []

    def record_status(frame):
        event = json.loads(frame)
        if event["type"] == "status":
            statuses.append(event["data"])

    page.on("websocket", lambda ws: ws.on("framereceived", record_status))
    with server(directory, ports) as url:
        page.route(
            "**/*",
            lambda route: route.continue_() if urlsplit(route.request.url).netloc == urlsplit(url).netloc
            else route.abort(),
        )
        page.route("https://cdn.jsdelivr.net/**", lambda route: route.fulfill(
            content_type="text/javascript",
            body="window.marked = {setOptions() {}, parse: text => text};",
        ))
        page.goto(url)
        page.wait_for_function("() => ws?.readyState === WebSocket.OPEN && historyReceived", timeout=8000)
        with launch_wrapper(directory, ports, name) as capture:
            assigned = name or "codex"
            pill = page.locator(f"#status-{assigned}")
            expect(pill).to_have_class(re.compile(r"\bavailable\b"))
            assert get_roles(url).get(assigned) == ROLE, "Startup did not persist the role under the assigned ID"
            first_online = next((frame[assigned] for frame in statuses if frame.get(assigned, {}).get("available")), {})
            assert first_online.get("role") == ROLE, "The first online status omitted the startup role"

            picker = page.locator(f'.pill-popover[data-agent="{assigned}"]')
            pill.click()
            custom_chip = picker.locator(f'.pill-custom-chip[data-role="{ROLE}"]')
            expect(custom_chip).to_have_class(re.compile(r"\bactive\b"))

            channel_prompt = trigger_and_read_prompt(directory, capture, assigned, {"channel": "general"}, "#general", 1)
            job_prompt = trigger_and_read_prompt(directory, capture, assigned, {"job_id": 7}, "job_id=7", 2)
            for prompt in (channel_prompt, job_prompt):
                assert f"ROLE: {ROLE}" in prompt, prompt

            click_role(page, url, pill, picker, assigned, EDITED_ROLE)
            edited = trigger_and_read_prompt(directory, capture, assigned, {"channel": "general"}, "#general", 3)
            assert f"ROLE: {EDITED_ROLE}" in edited, edited

            click_role(page, url, pill, picker, assigned, ROLE)
            expect(custom_chip).to_have_count(1)
            click_role(page, url, pill, picker, assigned, "")
            cleared = trigger_and_read_prompt(directory, capture, assigned, {"channel": "general"}, "#general", 4)
            cleared_job = trigger_and_read_prompt(directory, capture, assigned, {"job_id": 7}, "job_id=7", 5)
            for prompt in (cleared, cleared_job):
                assert "ROLE:" not in prompt, prompt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True, help="Parent directory for disposable fixtures")
    parser.add_argument("--browser", type=Path, help="Chromium executable for Playwright")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="wrapper-startup-role-", dir=args.work_dir.resolve()) as temporary:
        with patch.dict(os.environ, {"TEMP": temporary, "TMP": temporary, "TMPDIR": temporary}), sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=args.browser)
            for name in (EXPLICIT_NAME, None):
                directory = Path(temporary) / (name or "server-assigned")
                directory.mkdir()
                page = browser.new_page()
                try:
                    check_startup_role(page, directory, name)
                finally:
                    page.close()
            browser.close()
    print("PASS: explicit and server-assigned roles, live status and picker, custom reuse, and channel/Job prompts")


if __name__ == "__main__":
    main()

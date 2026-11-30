"""Exercise the web readiness route with isolated AgentChattr listeners."""

import asyncio
from contextlib import closing, ExitStack
import os
from pathlib import Path
import socket
import subprocess
import sys
import sysconfig
import tempfile
import time
import unittest

import httpx
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client

from readiness import McpReadiness


ROOT = Path(__file__).resolve().parents[1]
NOT_READY = {"service": "agentchattr", "ready": False}


def reserve_ports(stack, count):
    sockets = []
    for _ in range(count):
        listener = stack.enter_context(closing(socket.socket()))
        listener.bind(("127.0.0.1", 0))
        sockets.append(listener)
    return sockets


def base_url(port):
    return f"http://127.0.0.1:{port}"


class LocalServerTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.enterContext(httpx.Client(trust_env=False, timeout=5))

    def start_server(self, name, web, http, sse, *, before_run=""):
        log_path = self.temp / f"{name}.log"
        command = [sys.executable, "-u"]
        launcher = []
        bootstrap = ""
        if sys.platform == "win32" and sys.prefix != sys.base_prefix:
            # Launch Python directly so stopping it cannot leave a venv launcher child behind.
            command = [sys._base_executable, "-u"]
            bootstrap = "import site\nsite.addsitedir(sys.argv.pop(1))\n"
            launcher = [sysconfig.get_path("purelib")]
        if bootstrap or before_run:
            command += [
                "-c", "import runpy, sys\n" + bootstrap
                + "sys.argv.pop(0)\n" + before_run
                + "\nrunpy.run_path(sys.argv[0], run_name='__main__')", *launcher,
            ]
        with log_path.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                [
                    *command, str(ROOT / "run.py"),
                    "--port", str(web), "--mcp-http-port", str(http), "--mcp-sse-port", str(sse),
                    "--data-dir", str(self.temp / name), "--upload-dir", str(self.temp / f"{name}-uploads"),
                ],
                cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                env={**os.environ, "FORWARDED_ALLOW_IPS": "127.0.0.1"},
            )
        self.addCleanup(self.stop_server, process)
        return process, log_path

    @staticmethod
    def stop_server(process):
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    def wait_for_readiness(self, port, server, status_code, pending=None):
        process, log_path = server
        deadline = time.monotonic() + 15
        response = None
        while time.monotonic() < deadline and process.poll() is None:
            try:
                response = self.client.get(f"{base_url(port)}/api/ready")
            except httpx.ConnectError:
                pass
            else:
                if response.status_code == status_code and response.json().get("pending") == pending:
                    return response
            time.sleep(0.05)
        self.fail(f"Expected readiness HTTP {status_code}, last response {response}.\n"
                  f"{log_path.read_text(encoding='utf-8', errors='replace')}")


class ReadinessTests(LocalServerTestCase):
    def test_ready_with_both_transports_and_loopback_only(self):
        with ExitStack() as stack:
            web, http, sse = [sock.getsockname()[1] for sock in reserve_ports(stack, 3)]
        server = self.start_server("ready", web, http, sse)
        response = self.wait_for_readiness(web, server, 200)
        self.assertEqual(response.json(), {"service": "agentchattr", "ready": True})
        self.assertEqual(response.headers["cache-control"], "no-store")
        nonloopback = self.client.get(f"{base_url(web)}/api/ready", headers={"X-Forwarded-For": "192.0.2.1"})
        self.assertEqual(nonloopback.status_code, 403)
        self.assertEqual(self.client.get(f"{base_url(web)}/api/status").status_code, 403)

        async def check_mcp_sessions():
            for transport in (
                streamable_http_client(f"{base_url(http)}/mcp"),
                sse_client(f"{base_url(sse)}/sse"),
            ):
                async with transport as (reader, writer, *_):
                    async with ClientSession(reader, writer) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        self.assertIn("chat_read", {tool.name for tool in tools.tools})

        async def check_with_deadline():
            async with asyncio.timeout(8):
                await check_mcp_sessions()

        asyncio.run(check_with_deadline())

    def test_wrong_instance_on_configured_sse_port(self):
        with ExitStack() as stack:
            web, http, sse, other_web, other_http = [sock.getsockname()[1] for sock in reserve_ports(stack, 5)]
        other = self.start_server("other", other_web, other_http, sse)
        self.wait_for_readiness(other_web, other, 200)
        server = self.start_server("wrong-sse", web, http, sse)
        response = self.wait_for_readiness(web, server, 503, "mcp_sse")
        self.assertEqual(response.json(), {**NOT_READY, "pending": "mcp_sse"})

    def test_unresponsive_listener_returns_503(self):
        with ExitStack() as stack:
            web, http, unresponsive = reserve_ports(stack, 3)
            web_port, http_port, unresponsive_port = [
                listener.getsockname()[1] for listener in (web, http, unresponsive)
            ]
            web.close()
            http.close()
            unresponsive.listen()
            server = self.start_server("unresponsive", web_port, unresponsive_port, http_port)
            response = self.wait_for_readiness(web_port, server, 503, "mcp_http")
            self.assertEqual(response.json(), {**NOT_READY, "pending": "mcp_http"})


class ProbeDeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_silent_listener_has_a_deadline(self):
        async def stall(reader, writer):
            try:
                await reader.read()
            finally:
                writer.close()

        async with await asyncio.start_server(stall, "127.0.0.1", 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            async with asyncio.timeout(3):
                self.assertEqual(await McpReadiness(port, port).pending_component(), "mcp_http")

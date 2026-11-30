"""Entry point — starts MCP server (port 8200) + web UI (port 8300)."""

import sys


def _log_early_failure(exc_type, error, traceback):
    """Capture uncaught exceptions before imports and config can initialize logging."""
    try:
        index = sys.argv.index("--startup-error-log")
        path = sys.argv[index + 1]
        import os

        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        original_stderr = sys.stderr
        with open(path, "a", encoding="utf-8", errors="backslashreplace") as stream:
            try:
                sys.stderr = stream
                sys.__excepthook__(exc_type, error, traceback)
            finally:
                sys.stderr = original_stderr
        return
    except (IndexError, OSError, ValueError):
        sys.__excepthook__(exc_type, error, traceback)


if __name__ == "__main__":
    sys.excepthook = _log_early_failure

import argparse
import asyncio
import re
import secrets
import threading
import time
import logging
from pathlib import Path

# Ensure the project directory is on the import path
ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))


def _parse_args():
    parser = argparse.ArgumentParser(
        description="Start agentchattr (web UI + MCP server).",
        epilog="Flags override config.toml for this invocation. The same flags "
               "are also accepted by wrapper.py and wrapper_api.py so a launcher "
               "can isolate per-project instances by passing matching values to "
               "each process.",
    )
    parser.add_argument("--data-dir",      default=None, help="Override server.data_dir (path)")
    parser.add_argument("--port",          default=None, help="Override server.port (int)")
    parser.add_argument("--mcp-http-port", default=None, help="Override mcp.http_port (int)")
    parser.add_argument("--mcp-sse-port",  default=None, help="Override mcp.sse_port (int)")
    parser.add_argument("--upload-dir",    default=None, help="Override images.upload_dir (path)")
    parser.add_argument("--allow-network", action="store_true",
                        help="Allow binding to non-localhost hosts (with confirmation).")
    parser.add_argument("--capture-server-output", choices=("split", "team"),
                        help=argparse.SUPPRESS)
    parser.add_argument("--startup-error-log", help=argparse.SUPPRESS)
    parser.add_argument("--print-launch-config", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--preview-job-zip-expiry", action="store_true",
                        help="Count closed Job ZIPs eligible for expiry without starting the server.")
    return parser.parse_args()


_TOKEN_QS_RE = re.compile(r"([?&]token=)[^&\s\"']+", re.IGNORECASE)


def _redact_tokens(text: str) -> str:
    return _TOKEN_QS_RE.sub(r"\1[redacted]", text)


class _RedactTokenFilter(logging.Filter):
    """Mask ?token=... in uvicorn access-log lines so the session token never reaches a log."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_tokens(a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = _redact_tokens(record.msg)
        return True


def _log_level() -> int:
    """Console log level. Quiet (WARNING) by default; set AGENTCHATTR_LOG_LEVEL=info|debug to see more."""
    import os
    name = os.environ.get("AGENTCHATTR_LOG_LEVEL", "warning").strip().upper()
    levels = {"DEBUG": logging.DEBUG, "INFO": logging.INFO, "WARNING": logging.WARNING,
              "ERROR": logging.ERROR, "CRITICAL": logging.CRITICAL}
    return levels.get(name, logging.WARNING)


def main():
    from config_loader import apply_cli_overrides, load_config

    args = _parse_args()
    apply_cli_overrides()
    config = load_config(ROOT)
    configured_data_dir = Path(config.get("server", {}).get("data_dir", "./data"))
    if args.preview_job_zip_expiry:
        from rotation import JOB_ARCHIVE_RETENTION_DAYS, RotationLimits, eligible_job_archives, rotation_pending

        limits = RotationLimits.from_config(config)
        directory = configured_data_dir.absolute() / "archive"
        if rotation_pending(directory.parent / "jobs.json"):
            raise RuntimeError("Job ZIP preview is unavailable while a rotation transaction is pending.")
        now = time.time()
        count = sum(1 for _ in eligible_job_archives(directory, now))
        setting = "30 days" if limits.job_zip_retention_days else "Off"
        print(f"Closed Job ZIP retention is {setting}.")
        print(f"Eligible at {JOB_ARCHIVE_RETENTION_DAYS} days: {count} ({directory})")
        return
    data_dir = configured_data_dir.resolve()
    if args.print_launch_config:
        import json

        port = config["server"]["port"]
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("server.port must be an integer between 1 and 65535")
        print(json.dumps({"port": port, "data_dir": str(data_dir)}))
        return

    from rotation import SERVER_OUTPUT, TEAM_OUTPUT, ServerLogStream

    if args.capture_server_output == "team":
        sys.stdout = sys.stderr = ServerLogStream(data_dir / TEAM_OUTPUT)
    elif args.capture_server_output == "split":
        sys.stdout = ServerLogStream(data_dir / SERVER_OUTPUT[0])
        sys.stderr = ServerLogStream(data_dir / SERVER_OUTPUT[1])
    if sys.excepthook is _log_early_failure:
        sys.excepthook = sys.__excepthook__

    logging.basicConfig(
        level=_log_level(),
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    # Surface editable-pattern syntax errors at service startup. Wrappers load
    # and reload their own last-known-good sets independently.
    from pattern_loader import KNOWN_AGENTS, ROOT as PATTERN_ROOT, STATES, validate_files
    for error in validate_files():
        logging.getLogger(__name__).warning('Screen pattern: %s', error)
    for agent in ('_shared', *sorted(KNOWN_AGENTS)):
        for state in STATES:
            file = PATTERN_ROOT / agent / f'{state}.txt'
            if not file.is_file():
                logging.getLogger(__name__).warning('Screen pattern file missing: %s', file)

    # --- Security: generate a random session token (in-memory only) ---
    session_token = secrets.token_hex(32)

    # Configure the FastAPI app (creates shared store)
    from app import app, configure, set_event_loop, set_shutdown_hook
    configure(config, session_token=session_token)

    # Share stores with the MCP bridge
    from app import store, rules, summaries, jobs, room_settings, registry, router as app_router, agents as app_agents, session_engine, session_store
    import mcp_bridge
    mcp_bridge.store = store
    mcp_bridge.rules = rules
    mcp_bridge.summaries = summaries
    mcp_bridge.jobs = jobs
    mcp_bridge.room_settings = room_settings
    mcp_bridge.registry = registry
    mcp_bridge.config = config
    mcp_bridge.router = app_router
    mcp_bridge.agents = app_agents

    # Enable cursor and role persistence across restarts
    mcp_bridge.initialize_registration_storage(data_dir, registry, app_agents)

    plugins = None
    if config.get("plugins"):
        from copy import deepcopy
        from plugin_host import PluginHost, Services

        plugins = PluginHost(data_dir)
        services = Services(
            list_jobs=lambda **filters: deepcopy(jobs.list_all(**filters)),
            get_job=lambda job_id: deepcopy(jobs.get(job_id)),
            update_job_status=lambda *args, **kwargs: deepcopy(jobs.update_status(*args, **kwargs)),
            registered_agents=lambda: deepcopy(registry.get_all()),
            agent_status=lambda: deepcopy(app_agents.get_status()),
            online_agents=mcp_bridge._get_online,
            get_message=lambda message_id: deepcopy(store.get_by_id(message_id)),
        )
        plugins.load(config["plugins"], services, core_routes=app.router.routes,
                     core_tools=(tool.__name__ for tool in mcp_bridge._ALL_TOOLS))
        plugins.install_http(app)
        app.state.plugins = plugins

    # Start MCP servers in background threads
    from readiness import McpReadiness

    http_port = config.get("mcp", {}).get("http_port", 8200)
    sse_port = config.get("mcp", {}).get("sse_port", 8201)
    mcp_bridge.mcp_http.settings.port = http_port
    mcp_bridge.mcp_sse.settings.port = sse_port

    readiness = McpReadiness(http_port, sse_port)
    app.state.mcp_readiness = readiness
    plugin_tools = plugins.tools if plugins is not None else ()
    threading.Thread(target=mcp_bridge.run_http_server, args=(plugin_tools, readiness), daemon=True).start()
    threading.Thread(target=mcp_bridge.run_sse_server, args=(plugin_tools, readiness), daemon=True).start()
    time.sleep(0.5)
    logging.getLogger(__name__).info("MCP streamable-http on port %d, SSE on port %d", http_port, sse_port)

    # Mount static files
    from fastapi.staticfiles import StaticFiles
    from fastapi.responses import HTMLResponse
    from fastapi import Request
    from app import is_local_client

    static_dir = ROOT / "static"

    @app.get("/")
    async def index(request: Request):
        # Read index.html fresh each request so changes take effect without restart.
        # Inject the session token into the HTML so the browser client can use it.
        # This is safe: same-origin policy prevents cross-origin pages from reading
        # the response body, so only the user's own browser tab gets the token.
        html = (static_dir / "index.html").read_text("utf-8")
        # Only this PC gets the token; other devices on the LAN see a page that cannot connect.
        client_ip = request.client.host if request.client else ""
        if not is_local_client(client_ip):
            return HTMLResponse(html, headers={"Cache-Control": "no-store"})
        if plugins is not None:
            html = plugins.render_assets(html)
        injected = html.replace(
            "</head>",
            f'<script>window.__SESSION_TOKEN__="{session_token}";</script>\n</head>',
        )
        return HTMLResponse(injected, headers={"Cache-Control": "no-store"})

    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # Capture the event loop for the store→WebSocket bridge
    @app.on_event("startup")
    async def on_startup():
        set_event_loop(asyncio.get_running_loop())
        # Resume any sessions that were active before restart
        if session_engine:
            session_engine.resume_active_sessions()

    # Run web server
    import uvicorn
    host = config.get("server", {}).get("host", "127.0.0.1")
    port = config.get("server", {}).get("port", 8300)
    # allow_lan: listen on every interface so the UI is reachable at localhost, 127.0.0.1 and
    # this PC's LAN IP. The app itself refuses other devices (see app.is_local_client).
    if config.get("server", {}).get("allow_lan", False):
        host = "0.0.0.0"

    # --- Security: warn if binding to a non-localhost address ---
    if host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0") or (host == "0.0.0.0" and not config.get("server", {}).get("allow_lan", False)):
        print(f"\n  !! SECURITY WARNING — binding to {host} !!")
        print("  This exposes agentchattr to your local network.")
        print()
        print("  Risks:")
        print("  - No TLS: traffic (including session token) is plaintext")
        print("  - Anyone on your network can sniff the token and gain full access")
        print("  - With the token, anyone can @mention agents and trigger tool execution")
        print("  - If agents run with auto-approve, this means remote code execution")
        print()
        print("  Only use this on a trusted home network. Never on public/shared WiFi.")
        if "--allow-network" not in sys.argv:
            print("  Pass --allow-network to start anyway, or set host to 127.0.0.1.\n")
            sys.exit(1)
        else:
            print()
            try:
                confirm = input("  Type YES to accept these risks and start: ").strip()
            except (EOFError, KeyboardInterrupt):
                confirm = ""
            if confirm != "YES":
                print("  Aborted.\n")
                sys.exit(1)

    print(f"\n  agentchattr")
    print(f"  Web UI:  http://{'localhost' if host == '0.0.0.0' else host}:{port}" + ("  (also on this PC's LAN IP; other devices are refused)" if host == "0.0.0.0" else ""))
    print(f"  MCP HTTP: http://127.0.0.1:{http_port}/mcp  (Claude, Codex)")
    print(f"  MCP SSE:  http://127.0.0.1:{sse_port}/sse   (Gemini)")
    print(f"  Data:    {data_dir}")
    print(f"  Agents auto-trigger on @mention")
    if config.get("server", {}).get("auto_shutdown", True):
        print(f"  Auto-shutdown when the browser is closed and no agents are connected")
    print()  # the session token is deliberately never printed or logged

    logging.getLogger("uvicorn.access").addFilter(_RedactTokenFilter())
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level=logging.getLevelName(_log_level()).lower(), access_log=_log_level() <= logging.INFO))

    def _request_shutdown():
        server.should_exit = True

    set_shutdown_hook(_request_shutdown)
    try:
        server.run()
    finally:
        if plugins is not None:
            plugins.close()


if __name__ == "__main__":
    main()


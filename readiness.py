"""Read-only probes for the MCP listeners started by this AgentChattr instance."""

import asyncio
import hmac
from ipaddress import IPv6Address, ip_address
import re
import secrets

import httpx
from starlette.requests import Request
from starlette.responses import Response


WEB_READY_PATH = "/api/ready"
_MCP_READY_PATH = "/_internal/ready"
_CHALLENGE_HEADER = "X-AgentChattr-Readiness-Challenge"
_PROOF_HEADER = "X-AgentChattr-Readiness-Proof"
_HEX = re.compile(r"[0-9a-f]{64}")
_PROBE_TIMEOUT = 1.0


def is_loopback_request(request: Request) -> bool:
    if request.client is None:
        return False
    try:
        address = ip_address(request.client.host)
    except ValueError:
        return False
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


class McpReadiness:
    def __init__(self, http_port: int, sse_port: int):
        self._listeners = {"mcp_http": http_port, "mcp_sse": sse_port}
        self._instance_key = secrets.token_bytes(32)

    def _proof(self, component: str, challenge: str) -> str:
        return hmac.digest(self._instance_key, f"{component}:{challenge}".encode("ascii"), "sha256").hex()

    def install_route(self, server, component: str) -> None:
        @server.custom_route(_MCP_READY_PATH, methods=["GET"], include_in_schema=False)
        async def internal_ready(request: Request) -> Response:
            if not is_loopback_request(request):
                return Response(status_code=403)
            challenge = request.headers.get(_CHALLENGE_HEADER, "")
            if not _HEX.fullmatch(challenge):
                return Response(status_code=400)
            return Response(status_code=204, headers={
                _PROOF_HEADER: self._proof(component, challenge),
                "Cache-Control": "no-store",
            })

    async def _listener_ready(self, client: httpx.AsyncClient, component: str, port: int) -> bool:
        challenge = secrets.token_hex(32)
        try:
            # Only inspect response headers. The deadline also covers connection setup
            # and a peer that sends headers too slowly to hit an inactivity timeout.
            async with asyncio.timeout(_PROBE_TIMEOUT):
                async with client.stream(
                    "GET", f"http://127.0.0.1:{port}{_MCP_READY_PATH}",
                    headers={_CHALLENGE_HEADER: challenge},
                ) as response:
                    proof = response.headers.get(_PROOF_HEADER, "")
                    return (
                        response.status_code == 204
                        and _HEX.fullmatch(proof) is not None
                        and hmac.compare_digest(proof, self._proof(component, challenge))
                    )
        except (TimeoutError, httpx.HTTPError, httpx.InvalidURL):
            return False

    async def pending_component(self) -> str | None:
        # Probes use plain HTTP to a fixed loopback address and never follow redirects.
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, verify=False, timeout=_PROBE_TIMEOUT,
        ) as client:
            results = await asyncio.gather(*(
                self._listener_ready(client, component, port)
                for component, port in self._listeners.items()
            ))
        return next((component for component, ready in zip(self._listeners, results) if not ready), None)

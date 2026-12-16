"""
The HTTP client shared by the gateway and the Settings › AI calls (test,
model list), so tests can point both at a fake provider.
"""
from typing import Optional

import httpx

_client: Optional[httpx.AsyncClient] = None
_transport: Optional[httpx.AsyncBaseTransport] = None


def upstream_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            transport=_transport,
            # read: longest silence between two chunks. Providers send SSE
            # pings during long thinking, so this only trips on a dead peer.
            timeout=httpx.Timeout(connect=15.0, read=600.0, write=120.0, pool=60.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=40),
            follow_redirects=False,
        )
    return _client


def set_upstream_transport(transport: Optional[httpx.AsyncBaseTransport]) -> None:
    """Tests: route provider calls to a fake provider."""
    global _client, _transport
    _transport, _client = transport, None


async def close_upstream_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None

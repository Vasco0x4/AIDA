"""
Shared MCP server builder.

Creates a low-level ``Server("aida-mcp")`` and registers its tools, for the
HTTP mount (``mcp_http_app.py``), the only transport.
"""
from typing import Callable

from mcp.server import Server
from mcp.types import Tool, TextContent

# Resolve imports whether this module is loaded from the backend root or
# through the ``backend.mcp`` package path.
import os
import sys

_MODULES_DIR = os.path.join(os.path.dirname(__file__), "modules")
if _MODULES_DIR not in sys.path:
    sys.path.insert(0, _MODULES_DIR)

from mcp_tools import get_tool_definitions  # noqa: E402
from mcp_handlers import handle_tool_call  # noqa: E402

# Tools hidden from clients bound to a single assessment (agent keys).
_UNBOUND_ONLY_TOOLS = {"create_assessment"}


def build_mcp_server(*, service_for_request: Callable) -> Server:
    """Build a low-level MCP Server with its tools wired up.

    ``service_for_request`` is called with the MCP request context on every
    call and returns the ``AidaMCPService`` of the client making it (one
    service per API key, so clients never share a loaded assessment or a
    backend token).
    """
    server = Server("aida-mcp")

    def current_service():
        return service_for_request(server.request_context)

    @server.list_tools()
    async def _list_tools() -> list[Tool]:
        tools = get_tool_definitions()
        if getattr(current_service(), "pinned_assessment_id", None) is not None:
            tools = [t for t in tools if t.name not in _UNBOUND_ONLY_TOOLS]
        return tools

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict) -> list[TextContent]:
        return await handle_tool_call(name, arguments, current_service())

    return server

"""Files in ~/.aida that the terminal mode (`aida-claude`) reuses.

- mcp.json: the AIDA MCP server, over HTTP with the container's agent key;
- system-prompt.md: the system prompt the backend sent with the session.

Both are private (0600): mcp.json carries the agent key.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .config import MCP_SERVER_NAME, Config


def write_private(path: Path, content: str) -> None:
    """Replace ``path`` atomically with a 0600 file."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def mcp_config(config: Config) -> dict:
    return {"mcpServers": {MCP_SERVER_NAME: config.mcp_server()}}


def write_mcp_config(config: Config) -> Path:
    path = config.aida_dir / "mcp.json"
    write_private(path, json.dumps(mcp_config(config), indent=2) + "\n")
    return path


def write_system_prompt(config: Config, prompt: str) -> Path:
    path = config.aida_dir / "system-prompt.md"
    write_private(path, prompt)
    return path

"""Settings read from the container's environment (set by the runner)."""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, urlunparse

WS_PATH = "/api/agentd/ws"
MCP_SERVER_NAME = "aida-mcp"


def _ws_url(backend_url: str) -> str:
    parsed = urlparse(backend_url.rstrip("/"))
    scheme = {"http": "ws", "https": "wss"}.get(parsed.scheme, parsed.scheme)
    return urlunparse((scheme, parsed.netloc, parsed.path + WS_PATH, "", "", ""))


@dataclass(frozen=True)
class Config:
    backend_url: str
    agent_key: str
    assessment_id: str
    workspace: str
    home: Path
    claude_config_dir: str
    cli_path: Optional[str]
    replay_size: int = 200
    # Until the backend says otherwise (welcome.approval_timeout_seconds).
    default_approval_timeout: float = 300.0
    # can_use_tool waits this much longer than the backend's own approval
    # timeout before giving up with "aida_unreachable".
    approval_grace: float = 30.0

    @property
    def aida_dir(self) -> Path:
        return self.home / ".aida"

    @property
    def ws_url(self) -> str:
        return _ws_url(self.backend_url)

    @property
    def mcp_url(self) -> str:
        return self.backend_url.rstrip("/") + "/mcp"

    @property
    def enabled(self) -> bool:
        return bool(self.backend_url and self.agent_key)

    def mcp_server(self) -> dict:
        return {
            "type": "http",
            "url": self.mcp_url,
            "headers": {"Authorization": f"Bearer {self.agent_key}"},
        }

    @classmethod
    def from_env(cls, env: Optional[dict] = None) -> "Config":
        env = os.environ if env is None else env
        home = Path(env.get("HOME") or Path.home())
        workspace = env.get("AIDA_WORKSPACE") or os.getcwd()
        # The Claude Code installed in the image (npm), so the web and the
        # terminal run the same version. AIDA_CLAUDE_CLI overrides it.
        cli = env.get("AIDA_CLAUDE_CLI") or shutil.which("claude") or None
        return cls(
            backend_url=(env.get("AIDA_BACKEND_URL") or "").strip(),
            agent_key=(env.get("AIDA_AGENT_KEY") or "").strip(),
            assessment_id=(env.get("AIDA_ASSESSMENT_ID") or "").strip(),
            workspace=workspace,
            home=home,
            claude_config_dir=env.get("CLAUDE_CONFIG_DIR") or str(home / ".claude"),
            cli_path=cli,
        )

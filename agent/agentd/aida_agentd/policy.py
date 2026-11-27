"""Which tools the web session may use without asking the backend.

Bash is the exception: every Bash call goes to the backend as a `tool.check`
(AIDA's command settings decide). Everything else is decided here, in the
container, without a round trip (contract, section 5):

- Read, Glob, Grep: allowed;
- Edit and Write: allowed under $AIDA_WORKSPACE and ~/.aida, refused elsewhere;
- Task (subagents) and the AIDA MCP tools: allowed;
- WebFetch: allowed (the frozen policy skips its preflight); WebSearch:
  refused (also denied by the managed settings, so it rarely gets here).

Anything else is refused: a new tool must be added here on purpose. That
covers Monitor, which runs shell commands outside Bash (checked with Claude
Code 2.1.332: it asks, read-only commands included).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Iterable, Optional

from .config import MCP_SERVER_NAME

BASH = "Bash"
READ_TOOLS = frozenset({"Read", "Glob", "Grep", "LS", "NotebookRead"})
EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
SUBAGENT_TOOLS = frozenset({"Task", "Agent"})
# Claude Code's own bookkeeping tools: no side effect outside the session.
INTERNAL_TOOLS = frozenset({
    "TodoWrite", "TaskOutput", "TaskStop", "BashOutput", "KillShell", "KillBash",
    "ToolSearch", "EnterPlanMode", "ExitPlanMode",
})
# Reading MCP resources: only the AIDA server is configured (strict MCP config).
MCP_RESOURCE_TOOLS = frozenset({"ListMcpResourcesTool", "ReadMcpResourceTool",
                                "ReadMcpResourceDirTool"})
WEB_FETCH = "WebFetch"
WEB_SEARCH = "WebSearch"
MCP_PREFIX = f"mcp__{MCP_SERVER_NAME}__"


@dataclass(frozen=True)
class Decision:
    allow: bool
    message: str = ""


def _real(path: str) -> str:
    return os.path.realpath(os.path.expanduser(path))


def _inside(path: str, roots: Iterable[str]) -> bool:
    for root in roots:
        try:
            if os.path.commonpath([path, root]) == root:
                return True
        except ValueError:  # different drives / relative vs absolute
            continue
    return False


def edit_target(tool_input: dict) -> Optional[str]:
    for key in ("file_path", "notebook_path", "path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def decide(tool_name: str, tool_input: dict, workspace: str, aida_dir: str) -> Decision:
    """Local decision for every tool but Bash."""
    if tool_name in READ_TOOLS or tool_name in SUBAGENT_TOOLS or tool_name in INTERNAL_TOOLS \
            or tool_name in MCP_RESOURCE_TOOLS:
        return Decision(True)
    if tool_name.startswith(MCP_PREFIX):
        return Decision(True)
    if tool_name.startswith("mcp__"):
        return Decision(False, "AIDA: only the AIDA MCP tools are available in this session.")
    if tool_name == WEB_FETCH:
        return Decision(True)
    if tool_name == WEB_SEARCH:
        return Decision(False, "AIDA: WebSearch is disabled for agents.")
    if tool_name in EDIT_TOOLS:
        target = edit_target(tool_input or {})
        if not target:
            return Decision(False, "AIDA: no file path given.")
        if not os.path.isabs(os.path.expanduser(target)):
            target = os.path.join(workspace, target)
        roots = [_real(workspace), _real(aida_dir)]
        if _inside(_real(target), roots):
            return Decision(True)
        return Decision(
            False,
            f"AIDA: {tool_name} is only allowed under {workspace} and {aida_dir} "
            f"(refused: {target}).",
        )
    if tool_name == "AskUserQuestion":
        return Decision(
            False,
            "AIDA: there is no interactive prompt in this session. Ask your question in "
            "your reply and end your turn; the operator answers with a new message.",
        )
    return Decision(False, f"AIDA: the {tool_name} tool is not allowed in agent sessions.")

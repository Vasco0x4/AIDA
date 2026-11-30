"""Workers: the sub-agents the lead agent launches, one per mission.

The backend sends their definitions with ``session.start`` (``agents``) and
the most that may run at once (``max_workers``). Here:

- ``clean_agents`` keeps only the fields AIDA uses, and makes sure a worker
  can't launch workers of its own (no nesting);
- ``WorkerLimiter`` is the cap, applied by a PreToolUse hook on the
  sub-agent tool (Task/Agent): a launch over the cap is refused with a
  reason the lead can act on.

Claude Code runs a worker in the background ("Async agent launched"): the
launch returns at once, the lead's turn may end, and the worker's end comes
as a task_notification (the lead is told, and takes a turn to read its
report). A worker in the foreground returns its report as the launch's
result. A slot is held until the worker really ends: its terminal task
status, or the report of a foreground launch; the end of the lead's turn
frees only foreground slots.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, Optional

from claude_agent_sdk import AgentDefinition, SystemMessage, ToolResultBlock, UserMessage

from .policy import SUBAGENT_TOOLS

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
MAX_AGENTS = 16
MAX_DESCRIPTION = 2_000
MAX_PROMPT = 64_000
MAX_TOOL_NAME = 128
MAX_TOOLS = 64
MIN_WORKERS, MAX_WORKERS_CAP = 1, 20
TERMINAL_STATUSES = frozenset({"completed", "failed", "stopped", "killed"})
# The launch's result when Claude Code runs the worker in the background.
ASYNC_MARKERS = ("async agent launched", "working in the background")


def result_text(content: Any) -> str:
    """The text of a tool_result's content (a string, or text blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def is_async_launch(content: Any) -> bool:
    """The launch's result says the worker went on in the background."""
    head = result_text(content)[:400].lower()
    return any(marker in head for marker in ASYNC_MARKERS)


def _tools(value: Any) -> Optional[list]:
    if not isinstance(value, list):
        return None
    tools = [t for t in value if isinstance(t, str) and 0 < len(t) <= MAX_TOOL_NAME]
    return tools[:MAX_TOOLS]


def clean_agents(value: Any) -> Dict[str, dict]:
    """The agent definitions from ``session.start``, checked; bad ones are dropped."""
    if not isinstance(value, dict):
        return {}
    agents: Dict[str, dict] = {}
    for name, raw in value.items():
        if len(agents) >= MAX_AGENTS:
            break
        if not isinstance(name, str) or not NAME_RE.match(name) or not isinstance(raw, dict):
            continue
        description, prompt = raw.get("description"), raw.get("prompt")
        if not isinstance(description, str) or not description.strip():
            continue
        if not isinstance(prompt, str) or not prompt.strip():
            continue
        agent: dict = {"description": description[:MAX_DESCRIPTION], "prompt": prompt[:MAX_PROMPT]}
        tools = _tools(raw.get("tools"))
        if tools:
            agent["tools"] = [t for t in tools if t not in SUBAGENT_TOOLS]
        disallowed = _tools(raw.get("disallowedTools")) or []
        # A worker never launches workers: the lead splits the work.
        agent["disallowedTools"] = sorted(set(disallowed) | SUBAGENT_TOOLS)
        model = raw.get("model")
        if isinstance(model, str) and 0 < len(model) <= 200:
            agent["model"] = model
        max_turns = raw.get("maxTurns")
        if isinstance(max_turns, int) and not isinstance(max_turns, bool) and max_turns > 0:
            agent["maxTurns"] = min(max_turns, 1_000)
        agents[name] = agent
    return agents


def clean_max_workers(value: Any) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool):
        return max(MIN_WORKERS, min(value, MAX_WORKERS_CAP))
    return None


def definitions(agents: Dict[str, dict]) -> Optional[Dict[str, AgentDefinition]]:
    """``ClaudeAgentOptions.agents`` for the checked definitions (None: none)."""
    if not agents:
        return None
    return {name: AgentDefinition(**fields) for name, fields in agents.items()}


class WorkerLimiter:
    """Counts the workers running now, by the tool_use_id of their launch.

    One limiter serves the whole container: the workers of every session
    count against the cap, and each slot remembers the session (``owner``)
    that took it, so a session that ends frees only its own.
    """

    def __init__(self) -> None:
        self.running: Dict[str, str] = {}  # tool_use_id -> description
        self.owners: Dict[str, Optional[str]] = {}  # tool_use_id -> session
        self.background: set = set()  # tool_use_ids of workers running in the background

    def __len__(self) -> int:
        return len(self.running)

    def check(self, tool_use_id: Optional[str], tool_input: dict, max_workers: Optional[int],
              allowed_types: Iterable[str], owner: Optional[str] = None) -> Optional[str]:
        """None to let the launch go on (and count it), or why it is refused."""
        allowed = set(allowed_types)
        agent_type = tool_input.get("subagent_type")
        if allowed and agent_type not in allowed:
            names = ", ".join(sorted(allowed))
            return (f"AIDA: launch a worker with subagent_type {names!s} "
                    f"(got {agent_type!r}). Give it one mission in its prompt.")
        if max_workers is not None and len(self.running) >= max_workers:
            busy = "; ".join(sorted(self.running.values()))[:600]
            return (f"AIDA: {len(self.running)} workers are already running on this assessment "
                    f"(limit {max_workers}: {busy}). Wait for one of them to report, then "
                    f"launch this mission.")
        if tool_use_id:
            description = tool_input.get("description")
            self.running[tool_use_id] = description if isinstance(description, str) else tool_use_id
            self.owners[tool_use_id] = owner
        return None

    def finish(self, tool_use_id: Optional[str]) -> None:
        if tool_use_id:
            self.running.pop(tool_use_id, None)
            self.owners.pop(tool_use_id, None)
            self.background.discard(tool_use_id)

    def count(self, owner: Optional[str] = None) -> int:
        if owner is None:
            return len(self.running)
        return sum(1 for o in self.owners.values() if o == owner)

    def clear(self, owner: Optional[str] = None, keep_background: bool = False) -> None:
        """Free every slot, or only those of one session; ``keep_background``:
        not the workers still running in the background (the lead's turn ended,
        they go on)."""
        ids = list(self.running) if owner is None else [u for u, o in self.owners.items() if o == owner]
        for use_id in ids:
            if keep_background and use_id in self.background:
                continue
            self.finish(use_id)

    def observe(self, message: Any) -> None:
        """Frees a slot when a worker really ends: its terminal task status, or
        the report of a foreground launch. A launch that answers "Async agent
        launched" keeps its slot: the worker runs on in the background."""
        if not self.running:
            return
        if isinstance(message, UserMessage) and message.parent_tool_use_id is None \
                and not isinstance(message.content, str):
            for block in message.content:
                if isinstance(block, ToolResultBlock) and block.tool_use_id in self.running:
                    if is_async_launch(block.content) and not block.is_error:
                        self.background.add(block.tool_use_id)
                    else:
                        self.finish(block.tool_use_id)
        elif isinstance(message, SystemMessage) and message.subtype in ("task_notification",
                                                                        "task_updated"):
            data = message.data or {}
            status = data.get("status")
            if status is None and isinstance(data.get("patch"), dict):
                status = data["patch"].get("status")
            if status in TERMINAL_STATUSES:
                self.finish(data.get("tool_use_id"))

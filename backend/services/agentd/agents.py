"""
The workers a session's lead agent may launch, one per mission.

Their definitions are Markdown files in prompts/agents/: a front matter
(name, description, model, max_turns, disallowed_tools) and the worker's
prompt. ``definitions()`` turns them into the ``agents`` of session.start
(aida-agentd hands them to the Claude Agent SDK) and of the terminal take
(`aida run` passes them to Claude Code with --agents).

How many workers may run at once is a setting (Settings > AI,
llm_settings.max_workers): aida-agentd refuses a launch over it, and the
lead's prompt says it (prompt.build_system_prompt).
"""
from pathlib import Path
from typing import Dict, Optional, Tuple

from sqlalchemy.orm import Session

from services.llm.policy import get_settings
from utils.logger import get_logger

logger = get_logger(__name__)

AGENTS_DIR = Path(__file__).resolve().parents[2] / "prompts" / "agents"
WORKER = "aida-worker"
DEFAULT_MAX_WORKERS = 3
MIN_MAX_WORKERS, MAX_MAX_WORKERS = 1, 10
DEFAULT_MAX_SESSIONS, MAX_MAX_SESSIONS = 2, 5


def _front_matter(text: str) -> Tuple[Dict[str, str], str]:
    """(meta, body) of a Markdown file with a ``---`` front matter of ``key: value`` lines."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    meta: Dict[str, str] = {}
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return meta, "\n".join(lines[index + 1:]).strip() + "\n"
        key, sep, value = line.partition(":")
        if sep and key.strip():
            meta[key.strip().lower()] = value.strip()
    return {}, text  # no closing ---


def _definition(path: Path) -> Optional[Tuple[str, dict]]:
    meta, body = _front_matter(path.read_text(encoding="utf-8"))
    name = meta.get("name") or path.stem
    description = meta.get("description", "")
    if not description or not body.strip():
        logger.warning("Worker definition skipped: no description or prompt", file=path.name)
        return None
    agent: dict = {"description": description, "prompt": body}
    if meta.get("model"):
        agent["model"] = meta["model"]
    if meta.get("max_turns", "").isdigit():
        agent["maxTurns"] = int(meta["max_turns"])
    tools = [t.strip() for t in meta.get("disallowed_tools", "").split(",") if t.strip()]
    if tools:
        agent["disallowedTools"] = tools
    return name, agent


def definitions() -> Dict[str, dict]:
    """The workers of prompts/agents/*.md, by name (aida-agentd checks them again)."""
    agents: Dict[str, dict] = {}
    for path in sorted(AGENTS_DIR.glob("*.md")):
        try:
            parsed = _definition(path)
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("Worker definition unreadable", file=path.name, error=str(exc))
            continue
        if parsed:
            agents[parsed[0]] = parsed[1]
    return agents


def max_sessions(db: Session) -> int:
    """How many sessions of an assessment may run at once (Settings > AI)."""
    value = getattr(get_settings(db), "max_sessions", None)
    if not isinstance(value, int):
        return DEFAULT_MAX_SESSIONS
    return max(1, min(value, MAX_MAX_SESSIONS))


def max_workers(db: Session) -> int:
    """How many workers may run at once (Settings > AI)."""
    value = getattr(get_settings(db), "max_workers", None)
    if not isinstance(value, int):
        return DEFAULT_MAX_WORKERS
    return max(MIN_MAX_WORKERS, min(value, MAX_MAX_WORKERS))

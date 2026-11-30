"""
The numbers of an assessment's agent sessions, for the console's panel and
its Agents tab.

- context: the prompt of an agent's latest call through the gateway (its
  input, cache read and cache write tokens, which is the conversation it
  sent) against the model's context window: Settings > AI, else the table
  below. The lead's calls carry no agent_id; a worker's carry its own.
- commands: agent_tool_checks (Bash), those waiting for a human included;
- cost: llm_usage;
- findings: the assessment's finding cards created since the session
  started (a card is not tied to a session yet).
"""
from typing import Dict, Iterable, List, Optional, Tuple

from sqlalchemy import and_, func, or_

from models.agent import AgentSession, AgentToolCheck
from models.card import Card
from models.llm import LlmUsage
from services.llm.policy import get_settings

# Known context windows by model family: a substring of the model's name,
# lowercase; the first match wins.
WINDOWS: Tuple[Tuple[str, int], ...] = (
    ("claude", 200_000),
    ("deepseek", 128_000),
    ("gpt-5", 400_000),
    ("gpt-4.1", 1_000_000),
    ("gemini", 1_000_000),
    ("kimi", 128_000),
    ("qwen", 128_000),
    ("glm", 128_000),
    ("llama", 128_000),
    ("mistral", 128_000),
)
DEFAULT_WINDOW = 128_000
# The calls that carry an agent's conversation, by Claude Code's
# x-claude-code-request-class; side calls (a title, a summary) don't count.
CONVERSATION_CLASSES = ("main", "subagent")


def context_window(model: Optional[str], override: Optional[int] = None) -> int:
    if isinstance(override, int) and override > 0:
        return override
    name = (model or "").lower()
    for family, size in WINDOWS:
        if family in name:
            return size
    return DEFAULT_WINDOW


def context_entry(tokens: int, window: int) -> dict:
    percent = min(100.0, tokens * 100.0 / window) if window else 0.0
    return {"tokens": tokens, "window": window, "percent": round(percent, 1)}


def latest_contexts(db, assessment_id: int, session_ids: Iterable[str],
                    override: Optional[int] = None) -> Dict[Tuple[str, Optional[str]], dict]:
    """(session_id, agent_id) -> the context of that agent's latest call."""
    ids = list(session_ids)
    if not ids:
        return {}
    rows = (db.query(LlmUsage.session_id, LlmUsage.agent_id, LlmUsage.input_tokens,
                     LlmUsage.cache_read_input_tokens, LlmUsage.cache_creation_input_tokens,
                     LlmUsage.response_model, LlmUsage.model)
            .filter(LlmUsage.assessment_id == assessment_id, LlmUsage.session_id.in_(ids),
                    or_(LlmUsage.request_class.is_(None),
                        LlmUsage.request_class.in_(CONVERSATION_CLASSES)))
            .distinct(LlmUsage.session_id, LlmUsage.agent_id)
            .order_by(LlmUsage.session_id, LlmUsage.agent_id, LlmUsage.created_at.desc(),
                      LlmUsage.id.desc())
            .all())
    out = {}
    for session_id, agent_id, inp, read, written, response_model, model in rows:
        tokens = int(inp or 0) + int(read or 0) + int(written or 0)
        out[(session_id, agent_id)] = context_entry(tokens, context_window(response_model or model,
                                                                           override))
    return out


def session_numbers(db, assessment_id: int, sessions: List[AgentSession]) -> Dict[str, dict]:
    """session id -> its context, commands, cost and findings."""
    ids = [s.id for s in sessions]
    out = {sid: {"context": None, "commands": 0, "waiting_approval": 0, "cost_usd": 0.0,
                 "llm_calls": 0, "findings": 0} for sid in ids}
    if not ids:
        return out
    for sid, spent, calls in (
            db.query(LlmUsage.session_id, func.coalesce(func.sum(LlmUsage.cost_usd), 0),
                     func.count(LlmUsage.id))
            .filter(LlmUsage.assessment_id == assessment_id, LlmUsage.session_id.in_(ids))
            .group_by(LlmUsage.session_id)):
        out[sid]["cost_usd"] = round(float(spent or 0), 6)
        out[sid]["llm_calls"] = int(calls or 0)
    for sid, total, waiting in (
            db.query(AgentToolCheck.session_id, func.count(AgentToolCheck.check_id),
                     func.count(AgentToolCheck.check_id).filter(AgentToolCheck.decision.is_(None)))
            .filter(AgentToolCheck.assessment_id == assessment_id,
                    AgentToolCheck.session_id.in_(ids))
            .group_by(AgentToolCheck.session_id)):
        out[sid]["commands"] = int(total or 0)
        out[sid]["waiting_approval"] = int(waiting or 0)
    for sid, count in (
            db.query(AgentSession.id, func.count(Card.id))
            .outerjoin(Card, and_(Card.assessment_id == AgentSession.assessment_id,
                                  Card.card_type == "finding",
                                  Card.created_at >= AgentSession.started_at))
            .filter(AgentSession.id.in_(ids))
            .group_by(AgentSession.id)):
        out[sid]["findings"] = int(count or 0)
    override = getattr(get_settings(db), "context_window", None)
    for (sid, agent_id), entry in latest_contexts(db, assessment_id, ids, override).items():
        if agent_id is None and sid in out:
            out[sid]["context"] = entry
    return out

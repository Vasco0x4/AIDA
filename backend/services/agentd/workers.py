"""
Workers of a session: the sub-agents its lead launched, one per mission.

aida-agentd relays Claude Code's task events as ``message.system`` events
(subtypes task_started, task_progress, task_notification, task_updated).
``apply_task_event`` keeps one agent_workers row per worker from them, and
``workers_view`` is what GET .../agent/session returns in ``workers``.

A worker is known by Claude Code's task id, which is also the ``agent_id``
of its tool checks (agent_tool_checks), of its command-log entries and of
its gateway calls (llm_usage): its commands and its cost hang off it.
"""
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from database import SessionLocal
from models.agent import AgentToolCheck, AgentWorker
from models.llm import LlmUsage
from services.agentd import metrics
from services.llm.policy import get_settings

TASK_SUBTYPES = frozenset({"task_started", "task_progress", "task_notification", "task_updated"})
# task_started.task_type of a sub-agent (Agent/Task tool). Other tasks
# (a background shell, a monitor) are not workers.
WORKER_TASK_TYPES = frozenset({"local_agent"})
STATUSES = {"completed": "completed", "failed": "failed", "stopped": "stopped", "killed": "stopped"}
TEXT_LIMIT = 4000
ID_LIMIT = 64


def _text(value: Any, limit: int = TEXT_LIMIT) -> Optional[str]:
    return value[:limit] if isinstance(value, str) and value else None


def _id(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and 0 < len(value) <= ID_LIMIT else None


def _int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _usage(row: AgentWorker, usage: Any) -> None:
    if not isinstance(usage, dict):
        return
    for field, key in (("total_tokens", "total_tokens"), ("tool_uses", "tool_uses"),
                       ("duration_ms", "duration_ms")):
        value = _int(usage.get(key))
        if value is not None:
            setattr(row, field, value)


def apply_task_event(assessment_id: int, session_id: Optional[str], event: dict) -> Optional[str]:
    """Update the worker a task_* event is about.

    Returns "started", "progress" or "ended" when a worker changed, None otherwise.
    """
    subtype = event.get("subtype")
    data = event.get("data")
    task_id = _id(data.get("task_id")) if isinstance(data, dict) else None
    if subtype not in TASK_SUBTYPES or not session_id or not task_id:
        return None
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        row = (db.query(AgentWorker)
               .filter(AgentWorker.session_id == session_id, AgentWorker.agent_id == task_id)
               .first())
        if subtype == "task_started":
            if data.get("task_type") not in WORKER_TASK_TYPES:
                return None
            if row is None:
                row = AgentWorker(assessment_id=assessment_id, session_id=session_id,
                                  agent_id=task_id, started_at=now)
                db.add(row)
            row.tool_use_id = _id(data.get("tool_use_id")) or row.tool_use_id
            row.mission = _text(data.get("description"), 500) or row.mission or ""
            row.status, row.ended_at = "running", None
            change = "started"
        elif row is None:
            return None  # a task that isn't a worker, or one from before this table
        elif subtype == "task_progress":
            _usage(row, data.get("usage"))
            row.activity = _text(data.get("description"), 500) or row.activity
            row.last_tool = _text(data.get("last_tool_name"), 128) or row.last_tool
            change = "progress"
        else:
            status = data.get("status")
            if status is None and isinstance(data.get("patch"), dict):
                status = data["patch"].get("status")
            if status not in STATUSES:
                return None  # a non-terminal task_updated
            row.status = STATUSES[status]
            row.ended_at = row.ended_at or now
            row.summary = _text(data.get("summary")) or row.summary
            _usage(row, data.get("usage"))
            change = "ended"
        try:
            db.commit()
        except IntegrityError:  # the same task_started twice at once
            db.rollback()
            return None
        return change


# The launch's result when Claude Code runs the worker in the background.
ASYNC_MARKERS = ("async agent launched", "working in the background")


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def is_async_launch(content: Any) -> bool:
    """The launch's result says the worker went on in the background."""
    head = _result_text(content)[:400].lower()
    return any(marker in head for marker in ASYNC_MARKERS)


def close_by_launch(session_id: Optional[str], tool_use_id: Optional[str], is_error: bool,
                    content: Any = None) -> bool:
    """Close the worker whose launch (the lead's Agent call) just returned.

    A foreground worker reports by the tool_result of its launch, and may send
    no terminal task_notification. A worker Claude Code runs in the background
    answers "Async agent launched" at once and goes on: it is only marked
    ``background``, and closed by its task_notification. The launch's
    tool_use_id is on the row. Returns True if the row's status changed.
    """
    if not session_id or not _id(tool_use_id):
        return False
    with SessionLocal() as db:
        row = (db.query(AgentWorker)
               .filter(AgentWorker.session_id == session_id,
                       AgentWorker.tool_use_id == tool_use_id,
                       AgentWorker.status == "running")
               .first())
        if row is None:
            return False
        if not is_error and is_async_launch(content):
            if not row.background:
                row.background = True
                db.commit()
            return False
        row.status = "failed" if is_error else "completed"
        row.ended_at = row.ended_at or datetime.now(timezone.utc)
        db.commit()
        return True


def close_running(session_id: Optional[str], background_too: bool = True) -> bool:
    """Stop the workers still running (safety net).

    When the lead's turn ends (``background_too=False``): a foreground worker
    can't outlive it, so one still open crashed or was cut; a background one
    goes on. When the session ends or fails, every worker of it stops.
    Returns True if any changed.
    """
    if not session_id:
        return False
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        query = (db.query(AgentWorker)
                 .filter(AgentWorker.session_id == session_id, AgentWorker.status == "running"))
        if not background_too:
            query = query.filter(AgentWorker.background.is_(False))
        rows = query.all()
        for row in rows:
            row.status, row.ended_at = "stopped", row.ended_at or now
        if rows:
            db.commit()
        return bool(rows)


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def workers_by_session(db, assessment_id: int, session_ids: List[str]) -> Dict[str, List[dict]]:
    """Each session's workers, oldest first, with their commands, cost and context."""
    ids = [sid for sid in session_ids if _id(sid)]
    out: Dict[str, List[dict]] = {sid: [] for sid in ids}
    if not ids:
        return out
    rows = (db.query(AgentWorker)
            .filter(AgentWorker.assessment_id == assessment_id,
                    AgentWorker.session_id.in_(ids))
            .order_by(AgentWorker.started_at, AgentWorker.id)
            .all())
    if not rows:
        return out
    agents = [r.agent_id for r in rows]
    cost: Dict[str, Any] = {
        agent_id: (spent, calls)
        for agent_id, spent, calls in (
            db.query(LlmUsage.agent_id, func.coalesce(func.sum(LlmUsage.cost_usd), 0),
                     func.count(LlmUsage.id))
            .filter(LlmUsage.assessment_id == assessment_id, LlmUsage.agent_id.in_(agents))
            .group_by(LlmUsage.agent_id)
            .all())
    }
    commands: Dict[Any, Any] = {
        (session_id, agent_id): (total, waiting)
        for session_id, agent_id, total, waiting in (
            db.query(AgentToolCheck.session_id, AgentToolCheck.agent_id,
                     func.count(AgentToolCheck.check_id),
                     func.count(AgentToolCheck.check_id).filter(AgentToolCheck.decision.is_(None)))
            .filter(AgentToolCheck.session_id.in_(ids), AgentToolCheck.agent_id.in_(agents))
            .group_by(AgentToolCheck.session_id, AgentToolCheck.agent_id)
            .all())
    }
    override = getattr(get_settings(db), "context_window", None)
    contexts = metrics.latest_contexts(db, assessment_id, ids, override)
    for r in rows:
        spent, calls = cost.get(r.agent_id, (0, 0))
        total, waiting = commands.get((r.session_id, r.agent_id), (0, 0))
        out[r.session_id].append({
            "agent_id": r.agent_id,
            "tool_use_id": r.tool_use_id,
            "mission": r.mission,
            "status": r.status,
            "activity": r.activity,
            "last_tool": r.last_tool,
            "total_tokens": int(r.total_tokens or 0),
            "tool_uses": int(r.tool_uses or 0),
            "duration_ms": int(r.duration_ms or 0),
            "summary": r.summary,
            "cost_usd": round(float(spent or 0), 6),
            "llm_calls": int(calls or 0),
            "commands": int(total or 0),
            "waiting_approval": int(waiting or 0),
            "context": contexts.get((r.session_id, r.agent_id)),
            "background": bool(r.background),
            "started_at": _iso(r.started_at),
            "ended_at": _iso(r.ended_at),
        })
    return out


def workers_view(db, assessment_id: int, session_id: str) -> List[dict]:
    """The session's workers, oldest first, with their commands and their cost."""
    return workers_by_session(db, assessment_id, [session_id]).get(session_id, [])


def missions(db, assessment_id: int, agent_ids: List[str]) -> Dict[str, str]:
    """agent_id -> mission, to name the worker that ran a command."""
    ids = [i for i in agent_ids if _id(i)]
    if not ids:
        return {}
    rows = (db.query(AgentWorker.agent_id, AgentWorker.mission)
            .filter(AgentWorker.assessment_id == assessment_id, AgentWorker.agent_id.in_(ids))
            .all())
    return {agent_id: mission for agent_id, mission in rows}

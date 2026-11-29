"""
agent_events storage, the relay to the assessment's WebSocket, and the
status object (GET /api/assessments/{id}/agent/session, ``agent_status``).

Relayed on /api/ws/assessment/{id}:
- ``agent_event``: a stored event, with its ``id``;
- ``agent_status``: the same object as GET .../agent/session.
"""
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.dialects.postgresql import insert as pg_insert
from starlette.concurrency import run_in_threadpool

from database import SessionLocal
from models.agent import AgentEvent, AgentSession
from services.agentd import agents, workers
from services.agentd.containers import ContainerError, get_agent_containers
from services.agentd.hub import hub
from services.agentd.llm import budget_view
from utils.logger import get_logger
from websocket.events import EventType, create_event
from websocket.manager import manager

logger = get_logger(__name__)

# Everything aida-agentd sends but tool.check, which goes to pending_commands.
STORED_TYPES = frozenset({
    "state", "message.system", "message.user", "message.assistant", "message.tool_result",
    "result", "error",
})
STATES = frozenset({
    "idle", "starting", "running", "waiting_approval", "interrupted", "budget_reached",
    "error", "ended", "held_by_terminal",
})
# A session in these states keeps the console from starting another one.
BUSY_STATES = frozenset({"starting", "running", "waiting_approval"})
MAX_ID_LENGTH = 64


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def valid_id(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_ID_LENGTH


def _event_time(ts: Any) -> datetime:
    """The envelope's time when it is sane (replayed events keep theirs)."""
    now = datetime.now(timezone.utc)
    if isinstance(ts, str):
        try:
            when = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when <= now + timedelta(seconds=5):
                return min(when, now)
        except ValueError:
            pass
    return now


def event_view(row: AgentEvent) -> dict:
    return {
        "id": row.id,
        "event_uuid": row.event_uuid,
        "assessment_id": row.assessment_id,
        "session_id": row.session_id,
        "type": row.type,
        "data": row.data,
        "created_at": _iso(row.created_at),
    }


def store_event(assessment_id: int, env: dict) -> Optional[dict]:
    """Insert one event; None when it is a duplicate (a resent one)."""
    session_id = env.get("session_id") if valid_id(env.get("session_id")) else None
    values = dict(
        event_uuid=env["id"], assessment_id=assessment_id, session_id=session_id,
        type=env["type"], data=env.get("data") or {}, created_at=_event_time(env.get("ts")),
    )
    with SessionLocal() as db:
        stmt = (pg_insert(AgentEvent).values(**values)
                .on_conflict_do_nothing(index_elements=["event_uuid"])
                .returning(AgentEvent.id))
        new_id = db.execute(stmt).scalar()
        db.commit()
        if new_id is None:
            return None
        return event_view(db.get(AgentEvent, new_id))


def list_events(assessment_id: int, after_id: int, limit: int) -> List[dict]:
    with SessionLocal() as db:
        rows = (db.query(AgentEvent)
                .filter(AgentEvent.assessment_id == assessment_id, AgentEvent.id > after_id)
                .order_by(AgentEvent.id)
                .limit(limit)
                .all())
        return [event_view(r) for r in rows]


def apply_state(assessment_id: int, session_id: Optional[str], state: str,
                detail: Optional[dict]) -> None:
    """Keep the session row in step with what aida-agentd reports."""
    if not valid_id(session_id) or state not in STATES:
        return
    with SessionLocal() as db:
        row = db.get(AgentSession, session_id)
        if row is None:
            row = AgentSession(id=session_id, assessment_id=assessment_id, state=state,
                               approval_mode="settings")
            db.add(row)
        elif row.assessment_id != assessment_id:
            logger.warning("agentd reported another assessment's session",
                           assessment_id=assessment_id)
            return
        row.state = state
        row.detail = detail
        if state == "ended":
            row.ended_at = row.ended_at or datetime.now(timezone.utc)
        elif state != "held_by_terminal":
            row.ended_at = None
        db.commit()


def latest_session(db, assessment_id: int) -> Optional[AgentSession]:
    return (db.query(AgentSession)
            .filter(AgentSession.assessment_id == assessment_id)
            .order_by(AgentSession.started_at.desc(), AgentSession.updated_at.desc())
            .first())


def session_view(row: AgentSession) -> dict:
    return {
        "id": row.id,
        "state": row.state,
        "detail": row.detail,
        "model": row.model,
        "approval_mode": row.approval_mode,
        "max_turns": row.max_turns,
        "started_at": _iso(row.started_at),
        "ended_at": _iso(row.ended_at),
    }


def _db_status(assessment_id: int) -> dict:
    with SessionLocal() as db:
        row = latest_session(db, assessment_id)
        return {"session": session_view(row) if row else None,
                "budget": budget_view(db, assessment_id),
                "workers": workers.workers_view(db, assessment_id, row.id) if row else [],
                "max_workers": agents.max_workers(db)}


async def build_status(assessment_id: int) -> dict:
    snapshot = await run_in_threadpool(_db_status, assessment_id)
    conn = hub.get(assessment_id)
    live = hub.live_state(assessment_id)
    session = snapshot["session"]
    if session is not None and live is not None and live.session_id == session["id"]:
        session["state"] = live.state
        session["detail"] = live.detail
    status: Dict[str, Any] = {
        "container": "running" if conn is not None else "absent",
        "agentd": "connected" if conn is not None else "disconnected",
        "session": session,
        "budget": snapshot["budget"],
        "workers": snapshot["workers"],
        "max_workers": snapshot["max_workers"],
    }
    if conn is not None:
        status["agentd_info"] = {k: conn.hello.get(k) for k in
                                 ("agentd_version", "sdk_version", "claude_code_version")}
    else:
        try:
            container = await get_agent_containers().status(assessment_id)
            status["container"] = container.state
            if container.outdated:
                # Recreate it before a session can start (409 container_outdated).
                status["container_outdated"] = container.outdated
        except ContainerError as exc:
            status["container_error"] = exc.message[:500]
    return status


async def relay_event(assessment_id: int, event: dict) -> None:
    # Only the assessment's own connections: global ones (Commands page,
    # sidebar) don't need the agent's whole thread.
    await manager.broadcast(create_event(EventType.AGENT_EVENT, event, assessment_id=assessment_id),
                            assessment_id=assessment_id, include_global=False)


async def relay_status(assessment_id: int, status: Optional[dict] = None) -> dict:
    status = status or await build_status(assessment_id)
    await manager.broadcast(create_event(EventType.AGENT_STATUS, status, assessment_id=assessment_id),
                            assessment_id=assessment_id)
    return status

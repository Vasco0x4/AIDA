"""
What the backend does with the frames of an aida-agentd connection.

- ``hello``: remember the state of each of aida-agentd's sessions, reconcile
  the session rows (an aida-agentd that restarted has lost its sessions),
  hand the sessions held by the terminal back to it;
- ``tool.check``: to the approval bridge (not stored);
- everything else of section 4.2: stored in agent_events (duplicates of a
  replay are dropped) and relayed as ``agent_event``; ``state`` also updates
  the session row and is followed by an ``agent_status``.
"""
from datetime import datetime, timezone
from typing import Dict, List

from starlette.concurrency import run_in_threadpool

from database import SessionLocal
from models.agent import AgentSession
from services.agentd import events, llm, workers
from services.agentd.approvals import approvals
from services.agentd.events import STATES, STORED_TYPES, valid_id
from services.agentd.hub import Connection, LiveState, hub
from utils.logger import get_logger

logger = get_logger(__name__)


MAX_HELLO_SESSIONS = 50


def _live(item: dict) -> LiveState:
    return LiveState(
        state=item.get("state") if item.get("state") in STATES else "idle",
        session_id=item["session_id"],
        detail=item.get("detail") if isinstance(item.get("detail"), dict) else None,
        live=bool(item.get("live")),
        model=item.get("model") if isinstance(item.get("model"), str) else None,
        approval_mode=item.get("approval_mode") if isinstance(item.get("approval_mode"), str) else None,
    )


def hello_sessions(data: dict) -> Dict[str, LiveState]:
    """The sessions a hello reports: its list, or the one session an older
    aida-agentd describes in the hello's own fields."""
    sessions = data.get("sessions")
    if isinstance(sessions, list):
        items = [s for s in sessions[:MAX_HELLO_SESSIONS]
                 if isinstance(s, dict) and valid_id(s.get("session_id"))]
    elif valid_id(data.get("session_id")):
        items = [data]
    else:
        items = []
    return {item["session_id"]: _live(item) for item in items}


def _reconcile(assessment_id: int, lives: Dict[str, LiveState]) -> List[str]:
    """Bring the session rows in line with a fresh hello.

    Returns the ids of the sessions to hand back to the terminal.
    """
    held: List[str] = []
    with SessionLocal() as db:
        rows = (db.query(AgentSession)
                .filter(AgentSession.assessment_id == assessment_id,
                        AgentSession.state != "ended")
                .all())
        for row in rows:
            live = lives.get(row.id)
            if row.state == "held_by_terminal":
                if live is None or live.state != "held_by_terminal":
                    held.append(row.id)
            elif live is not None:
                row.state, row.detail = live.state, live.detail
            else:
                # aida-agentd restarted (container restart): the session is gone.
                llm.revoke_token(db, row.gateway_token_id)
                row.state = "ended"
                row.detail = {"reason": "agentd_restarted"}
                row.ended_at = row.ended_at or datetime.now(timezone.utc)
        db.commit()
    return held


async def on_hello(conn: Connection, env: dict) -> None:
    data = env.get("data") or {}
    conn.hello = data
    lives = hello_sessions(data)
    hub.live[conn.assessment_id] = lives
    held = await run_in_threadpool(_reconcile, conn.assessment_id, lives)
    for session_id in held:
        await hub.send(conn.assessment_id, "terminal.handoff", {}, session_id)
    logger.info("agentd connected", assessment_id=conn.assessment_id, sessions=len(lives),
                agentd_version=data.get("agentd_version"),
                claude_code_version=data.get("claude_code_version"))
    await events.relay_status(conn.assessment_id)


async def on_frame(conn: Connection, env: dict) -> None:
    kind = env["type"]
    aid = conn.assessment_id
    if kind == "tool.check":
        await approvals.on_check(aid, env)
        return
    if kind not in STORED_TYPES:
        logger.info("agentd: ignored a frame of unknown type", assessment_id=aid, type=kind[:64])
        return
    if not valid_id(env.get("id")):
        logger.warning("agentd: frame without a valid id", assessment_id=aid, type=kind)
        return
    stored = await run_in_threadpool(events.store_event, aid, env)
    if stored is None:
        return  # already received (replayed after a reconnection)
    if kind == "state":
        data = env.get("data") or {}
        state = data.get("state")
        if state in STATES:
            detail = data.get("detail") if isinstance(data.get("detail"), dict) else None
            if stored["session_id"]:
                hub.set_live(aid, stored["session_id"], state=state, detail=detail,
                             live=state not in ("ended", "held_by_terminal"))
            await run_in_threadpool(events.apply_state, aid, stored["session_id"], state, detail)
    data = env.get("data") or {}
    worker_change = None
    if kind == "message.system" and data.get("subtype") in workers.TASK_SUBTYPES:
        worker_change = await run_in_threadpool(workers.apply_task_event, aid, stored["session_id"],
                                                data)
    elif kind == "message.tool_result" and not data.get("parent_tool_use_id"):
        # A top-level tool_result may be a worker's launch returning: close it
        # (a foreground worker may send no terminal task_notification).
        if await run_in_threadpool(workers.close_by_launch, stored["session_id"],
                                   data.get("tool_use_id"), bool(data.get("is_error")),
                                   data.get("content")):
            worker_change = "ended"
    elif kind == "state" and data.get("state") in ("idle", "ended", "error", "budget_reached",
                                                   "interrupted"):
        # The lead's turn ended: no foreground worker outlives it; a background
        # one goes on, until the session itself ends.
        everything = data.get("state") in ("ended", "error")
        if await run_in_threadpool(workers.close_running, stored["session_id"], everything):
            worker_change = "ended"
    await events.relay_event(aid, stored)
    # A worker that starts or ends changes the console's Agents list (its cost,
    # its commands); progress is in the event itself.
    if kind == "state" or worker_change in ("started", "ended"):
        await events.relay_status(aid)


async def on_disconnect(assessment_id: int) -> None:
    logger.info("agentd disconnected", assessment_id=assessment_id)
    await events.relay_status(assessment_id)

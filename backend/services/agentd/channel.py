"""
What the backend does with the frames of an aida-agentd connection.

- ``hello``: remember aida-agentd's state, reconcile the session row (an
  aida-agentd that restarted has lost its session), hand a session held by
  the terminal back to it;
- ``tool.check``: to the approval bridge (not stored);
- everything else of section 4.2: stored in agent_events (duplicates of a
  replay are dropped) and relayed as ``agent_event``; ``state`` also updates
  the session row and is followed by an ``agent_status``.
"""
from datetime import datetime, timezone
from typing import Optional

from starlette.concurrency import run_in_threadpool

from database import SessionLocal
from services.agentd import events, workers
from services.agentd.approvals import approvals
from services.agentd.events import STATES, STORED_TYPES, valid_id
from services.agentd.hub import Connection, LiveState, hub
from utils.logger import get_logger

logger = get_logger(__name__)


def _reconcile(assessment_id: int, live: LiveState) -> Optional[str]:
    """Bring the latest session row in line with a fresh hello.

    Returns the session id to hand back to the terminal, if any.
    """
    with SessionLocal() as db:
        row = events.latest_session(db, assessment_id)
        if row is None:
            return None
        if row.state == "held_by_terminal" and live.state != "held_by_terminal":
            return row.id
        if live.session_id == row.id:
            row.state, row.detail = live.state, live.detail
        elif live.session_id is None and row.state not in ("ended", "held_by_terminal"):
            # aida-agentd restarted (container restart): its session is gone.
            row.state = "ended"
            row.detail = {"reason": "agentd_restarted"}
            row.ended_at = row.ended_at or datetime.now(timezone.utc)
        db.commit()
        return None


async def on_hello(conn: Connection, env: dict) -> None:
    data = env.get("data") or {}
    conn.hello = data
    state = data.get("state") if data.get("state") in STATES else "idle"
    live = LiveState(
        state=state,
        session_id=data.get("session_id") if valid_id(data.get("session_id")) else None,
        detail=data.get("detail") if isinstance(data.get("detail"), dict) else None,
        live=bool(data.get("live")),
        model=data.get("model") if isinstance(data.get("model"), str) else None,
        approval_mode=data.get("approval_mode") if isinstance(data.get("approval_mode"), str) else None,
    )
    hub.live[conn.assessment_id] = live
    held = await run_in_threadpool(_reconcile, conn.assessment_id, live)
    if held:
        await hub.send(conn.assessment_id, "terminal.handoff", {}, held)
    logger.info("agentd connected", assessment_id=conn.assessment_id, state=state,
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
            live = hub.live.setdefault(aid, LiveState())
            live.state, live.detail = state, detail
            if stored["session_id"]:
                live.session_id = stored["session_id"]
            live.live = state not in ("ended", "held_by_terminal")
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
                                   data.get("tool_use_id"), bool(data.get("is_error"))):
            worker_change = "ended"
    elif kind == "state" and data.get("state") in ("idle", "ended", "error", "budget_reached",
                                                   "interrupted"):
        # The lead's turn ended: no foreground worker outlives it.
        if await run_in_threadpool(workers.close_running, stored["session_id"]):
            worker_change = "ended"
    await events.relay_event(aid, stored)
    # A worker that starts or ends changes the console's Agents list (its cost,
    # its commands); progress is in the event itself.
    if kind == "state" or worker_change in ("started", "ended"):
        await events.relay_status(aid)


async def on_disconnect(assessment_id: int) -> None:
    logger.info("agentd disconnected", assessment_id=assessment_id)
    await events.relay_status(assessment_id)

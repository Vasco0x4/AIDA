"""
Steering an assessment's agent session from the web (contract, 3.2 and 3.3).

Starting one: the container (aida-runner, or the interim implementation),
aida-agentd's connection (60 s at most), a new gateway token, the system
prompt, then ``session.start``. Stopping one revokes its token.
"""
import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Optional

from starlette.concurrency import run_in_threadpool

from config import settings
from database import SessionLocal
from models.agent import AgentSession
from models.assessment import Assessment
from services.agentd import agents, events, llm
from services.agentd.approvals import approvals
from services.agentd.containers import ContainerError, container_name, get_agent_containers
from services.agentd.events import BUSY_STATES
from services.agentd.hub import LiveState, hub
from services.agentd.prompt import build_system_prompt
from utils.logger import get_logger

logger = get_logger(__name__)

APPROVAL_MODES = ("settings", "ask_all")
HANDOFF_TIMEOUT = 20.0
_locks: Dict[int, asyncio.Lock] = {}


class SessionError(Exception):
    """An error with one of the contract's codes (section 8)."""

    def __init__(self, status: int, code: str, message: str, extra: Optional[dict] = None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.extra = extra or {}


def _lock(assessment_id: int) -> asyncio.Lock:
    lock = _locks.get(assessment_id)
    if lock is None:
        lock = _locks[assessment_id] = asyncio.Lock()
    return lock


def _assessment(db, assessment_id: int) -> Assessment:
    assessment = db.get(Assessment, assessment_id)
    if assessment is None:
        raise SessionError(404, "not_found", "Assessment not found")
    return assessment


def _choice(db, assessment_id: int, model: Optional[str]) -> llm.ModelChoice:
    try:
        return llm.choose_model(db, assessment_id, model)
    except llm.LlmNotConfigured as exc:
        raise SessionError(503, "llm_not_configured", str(exc))
    except llm.ModelRefused as exc:
        raise SessionError(422, "invalid_model", str(exc))


@dataclass
class StartPlan:
    session_id: str
    resume: bool
    model: str
    approval_mode: str
    max_turns: Optional[int]


def _plan_start(assessment_id: int, model: Optional[str], approval_mode: Optional[str],
                budget_usd: Optional[float], max_turns: Optional[int], resume: bool,
                session_id: Optional[str] = None) -> StartPlan:
    with SessionLocal() as db:
        _assessment(db, assessment_id)
        latest = events.latest_session(db, assessment_id)
        if latest is not None and latest.state == "held_by_terminal":
            raise SessionError(409, "session_busy", "The terminal holds the session: release it "
                               "first (DELETE .../agent/session/terminal).")
        if resume and session_id:
            # An earlier session of the console's list, not only the latest.
            target = db.get(AgentSession, session_id)
            if target is None or target.assessment_id != assessment_id:
                raise SessionError(404, "no_session", "No such session for this assessment.")
            latest = target
        if resume and latest is None:
            raise SessionError(404, "no_session", "There is no session to resume.")
        choice = _choice(db, assessment_id, model or (latest.model if resume and latest else None))
        if approval_mode is not None and approval_mode not in APPROVAL_MODES:
            raise SessionError(422, "invalid_request", "approval_mode must be settings or ask_all")
        if budget_usd is not None:
            llm.set_budget(db, assessment_id, budget_usd)
            db.commit()
        refusal = llm.budget_refusal(db, assessment_id)
        if refusal:
            raise SessionError(402, "budget_reached", f"AIDA {refusal}. Raise the assessment's "
                               "budget to continue.")
        if resume:
            mode = approval_mode or latest.approval_mode
            return StartPlan(latest.id, True, choice.model, mode,
                             max_turns if max_turns is not None else latest.max_turns)
        return StartPlan(str(uuid.uuid4()), False, choice.model, approval_mode or "settings",
                         max_turns)


def _prepare_start(assessment_id: int, user_id: Optional[int], plan: StartPlan) -> dict:
    """Token, session row and system prompt, committed together."""
    with SessionLocal() as db:
        assessment = _assessment(db, assessment_id)
        choice = _choice(db, assessment_id, plan.model)
        token_row, token = llm.issue_token(db, assessment_id, f"agent session {plan.session_id[:8]}",
                                           user_id)
        now = datetime.now(timezone.utc)
        latest = events.latest_session(db, assessment_id)
        if latest is not None and latest.id != plan.session_id \
                and latest.state not in ("ended", "held_by_terminal"):
            latest.state, latest.detail = "ended", {"reason": "replaced"}
            latest.ended_at = now
        row = db.get(AgentSession, plan.session_id)
        if row is None:
            row = AgentSession(id=plan.session_id, assessment_id=assessment_id,
                               created_by_user_id=user_id, started_at=now)
            db.add(row)
        row.state, row.detail, row.ended_at = "starting", None, None
        row.model, row.approval_mode, row.max_turns = plan.model, plan.approval_mode, plan.max_turns
        row.gateway_token_id = token_row.id
        if plan.resume:
            row.started_at = now  # the latest session is the one shown
        max_workers = agents.max_workers(db)
        system_prompt = build_system_prompt(assessment, container_name(assessment_id),
                                            max_workers=max_workers)
        db.commit()
        return {"token_id": token_row.id, "env": llm.session_env(choice, token),
                "system_prompt": system_prompt, "max_workers": max_workers}


def _revoke(token_id: Optional[int]) -> None:
    with SessionLocal() as db:
        if llm.revoke_token(db, token_id):
            db.commit()


async def _start(assessment_id: int, user_id: Optional[int], prompt: str,
                 model: Optional[str] = None, approval_mode: Optional[str] = None,
                 budget_usd: Optional[float] = None, max_turns: Optional[int] = None,
                 resume: bool = False, session_id: Optional[str] = None) -> dict:
    plan = await run_in_threadpool(_plan_start, assessment_id, model, approval_mode, budget_usd,
                                   max_turns, resume, session_id)
    live = hub.live_state(assessment_id)
    if live is not None and live.state in BUSY_STATES:
        raise SessionError(409, "session_busy", "A session is already running: interrupt or "
                           "stop it first, or send it a message.")
    if live is not None and live.state == "held_by_terminal":
        raise SessionError(409, "session_busy", "The terminal holds the session.")

    # Before the token: creating a container revokes the assessment's tokens.
    try:
        await get_agent_containers().ensure(assessment_id, user_id)
    except ContainerError as exc:
        # container_unavailable (503), or container_outdated (409): recreate it
        # first (POST .../agent/container?recreate=true).
        raise SessionError(exc.status, exc.code, exc.message, exc.extra)
    if await hub.wait_connected(assessment_id, settings.AGENTD_CONNECT_TIMEOUT) is None:
        raise SessionError(504, "agentd_unreachable", "The agent container's aida-agentd did not "
                           f"connect within {int(settings.AGENTD_CONNECT_TIMEOUT)} s.")

    prepared = await run_in_threadpool(_prepare_start, assessment_id, user_id, plan)
    data = {
        "session_id": plan.session_id,
        "resume": plan.resume,
        "prompt": prompt,
        "system_prompt": prepared["system_prompt"],
        "model": plan.model,
        "approval_mode": plan.approval_mode,
        "env": prepared["env"],
        # The workers the lead may launch, and how many at once (agents.py).
        "agents": agents.definitions(),
        "max_workers": prepared["max_workers"],
    }
    if plan.max_turns:
        data["max_turns"] = plan.max_turns
    if not await hub.send(assessment_id, "session.start", data, plan.session_id):
        await run_in_threadpool(_revoke, prepared["token_id"])
        await run_in_threadpool(events.apply_state, assessment_id, plan.session_id, "error",
                                {"code": "agentd_unreachable"})
        raise SessionError(504, "agentd_unreachable", "aida-agentd disconnected.")
    hub.live[assessment_id] = LiveState(state="starting", session_id=plan.session_id, live=True,
                                        model=plan.model, approval_mode=plan.approval_mode)
    logger.info("Agent session started", assessment_id=assessment_id, session_id=plan.session_id,
                resume=plan.resume, model=plan.model, approval_mode=plan.approval_mode)
    return await events.relay_status(assessment_id)


# --- routes ------------------------------------------------------------------------

async def start(assessment_id: int, user_id: Optional[int], prompt: str, **options) -> dict:
    async with _lock(assessment_id):
        return await _start(assessment_id, user_id, prompt, **options)


def _latest(assessment_id: int) -> Optional[dict]:
    with SessionLocal() as db:
        _assessment(db, assessment_id)
        row = events.latest_session(db, assessment_id)
        return events.session_view(row) | {"gateway_token_id": row.gateway_token_id} if row else None


async def message(assessment_id: int, user_id: Optional[int], text: str) -> dict:
    async with _lock(assessment_id):
        row = await run_in_threadpool(_latest, assessment_id)
        if row is None:
            raise SessionError(404, "no_session", "There is no session: start one first.")
        if row["state"] == "held_by_terminal":
            raise SessionError(409, "session_busy", "The terminal holds the session.")
        live = hub.live_state(assessment_id)
        if live is not None and live.session_id == row["id"] \
                and live.state not in ("ended", "held_by_terminal"):
            if await hub.send(assessment_id, "session.message", {"text": text}, row["id"]):
                return await events.build_status(assessment_id)
        # No Claude Code process for it any more: resume it with this message.
        return await _start(assessment_id, user_id, text, resume=True)


async def interrupt(assessment_id: int) -> dict:
    row = await run_in_threadpool(_latest, assessment_id)
    if row is not None:
        await hub.send(assessment_id, "session.interrupt", {}, row["id"])
        await approvals.cancel_session(assessment_id, row["id"], "interrupted")
    return await events.build_status(assessment_id)


def _update(assessment_id: int, model: Optional[str], approval_mode: Optional[str]) -> dict:
    with SessionLocal() as db:
        _assessment(db, assessment_id)
        row = events.latest_session(db, assessment_id)
        if row is None:
            raise SessionError(404, "no_session", "There is no session.")
        if model is not None:
            row.model = _choice(db, assessment_id, model).model
        if approval_mode is not None:
            if approval_mode not in APPROVAL_MODES:
                raise SessionError(422, "invalid_request", "approval_mode must be settings or ask_all")
            row.approval_mode = approval_mode
        db.commit()
        return {"id": row.id}


async def update(assessment_id: int, model: Optional[str], approval_mode: Optional[str]) -> dict:
    async with _lock(assessment_id):
        row = await run_in_threadpool(_update, assessment_id, model, approval_mode)
        if model is not None:
            await hub.send(assessment_id, "session.set_model", {"model": model}, row["id"])
        if approval_mode is not None:
            await hub.send(assessment_id, "session.set_approval_mode",
                           {"approval_mode": approval_mode}, row["id"])
        return await events.relay_status(assessment_id)


def _end(assessment_id: int, session_id: str, reason: str) -> None:
    with SessionLocal() as db:
        row = db.get(AgentSession, session_id)
        if row is None or row.assessment_id != assessment_id:
            return
        llm.revoke_token(db, row.gateway_token_id)
        if row.state != "ended":
            row.state, row.detail = "ended", {"reason": reason}
            row.ended_at = row.ended_at or datetime.now(timezone.utc)
        db.commit()


async def stop(assessment_id: int) -> dict:
    async with _lock(assessment_id):
        row = await run_in_threadpool(_latest, assessment_id)
        if row is None:
            return await events.build_status(assessment_id)
        if row["state"] == "held_by_terminal":
            raise SessionError(409, "session_busy", "The terminal holds the session: release it "
                               "with DELETE .../agent/session/terminal.")
        await hub.send(assessment_id, "session.stop", {}, row["id"])
        await approvals.cancel_session(assessment_id, row["id"], "session_stopped")
        await run_in_threadpool(_end, assessment_id, row["id"], "stopped")
        live = hub.live_state(assessment_id)
        if live is not None and live.session_id == row["id"]:
            live.state, live.detail, live.live = "ended", {"reason": "stopped"}, False
        logger.info("Agent session stopped", assessment_id=assessment_id, session_id=row["id"])
        return await events.relay_status(assessment_id)


def _take_for_terminal(assessment_id: int, user_id: Optional[int], new: bool) -> dict:
    with SessionLocal() as db:
        assessment = _assessment(db, assessment_id)
        latest = events.latest_session(db, assessment_id)
        resume = latest is not None and not new
        choice = _choice(db, assessment_id, latest.model if resume else None)
        token_row, token = llm.issue_token(db, assessment_id, "terminal", user_id)
        now = datetime.now(timezone.utc)
        if resume:
            row = latest
        else:
            if latest is not None and latest.state not in ("ended",):
                latest.state, latest.detail = "ended", {"reason": "replaced"}
                latest.ended_at = now
            row = AgentSession(id=str(uuid.uuid4()), assessment_id=assessment_id,
                               created_by_user_id=user_id, started_at=now,
                               model=choice.model, approval_mode="settings")
            db.add(row)
        row.state, row.detail, row.ended_at = "held_by_terminal", None, None
        row.gateway_token_id = token_row.id
        max_workers = agents.max_workers(db)
        system_prompt = build_system_prompt(assessment, container_name(assessment_id),
                                            max_workers=max_workers)
        db.commit()
        # `aida run` hands the workers to Claude Code (--agents). The cap is
        # only in the prompt there: no aida-agentd hook in the terminal.
        return {"session_id": row.id, "resume": resume, "model": row.model or choice.model,
                "env": llm.session_env(choice, token, row.model or choice.model),
                "system_prompt": system_prompt, "agents": agents.definitions(),
                "max_workers": max_workers}


async def take_for_terminal(assessment_id: int, user_id: Optional[int], new: bool = False) -> dict:
    """POST .../session/terminal: the web lets go, the terminal gets the session."""
    async with _lock(assessment_id):
        previous = await run_in_threadpool(_latest, assessment_id)
        result = await run_in_threadpool(_take_for_terminal, assessment_id, user_id, new)
        if previous is not None:
            await approvals.cancel_session(assessment_id, previous["id"], "terminal_handoff")
        if await hub.send(assessment_id, "terminal.handoff",
                          {"system_prompt": result["system_prompt"]}, result["session_id"]):
            # The terminal must not resume the session while the web's Claude
            # Code still writes to it: wait for aida-agentd to let go.
            await _wait_state(assessment_id, "held_by_terminal", HANDOFF_TIMEOUT)
        logger.info("Agent session handed to the terminal", assessment_id=assessment_id,
                    session_id=result["session_id"], resume=result["resume"])
        await events.relay_status(assessment_id)
        return result


async def _wait_state(assessment_id: int, state: str, timeout: float) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        live = hub.live_state(assessment_id)
        if live is None or live.state == state:
            return live is not None
        await asyncio.sleep(0.2)
    return False


async def release_terminal(assessment_id: int) -> dict:
    """DELETE .../session/terminal: stop the terminal's Claude, the web may resume."""
    async with _lock(assessment_id):
        row = await run_in_threadpool(_latest, assessment_id)
        try:
            await get_agent_containers().kill_terminal(assessment_id)
        except ContainerError as exc:
            raise SessionError(exc.status, exc.code, exc.message, exc.extra)
        if row is not None:
            await hub.send(assessment_id, "terminal.release", {}, row["id"])
            if row["state"] == "held_by_terminal":
                await run_in_threadpool(_end, assessment_id, row["id"], "terminal_released")
                live = hub.live_state(assessment_id)
                if live is not None and live.session_id == row["id"]:
                    live.state, live.detail = "ended", {"reason": "terminal_released"}
        return await events.relay_status(assessment_id)


def _system_prompt(assessment_id: int, base: Optional[str]) -> str:
    with SessionLocal() as db:
        assessment = _assessment(db, assessment_id)
        return build_system_prompt(assessment, container_name(assessment_id), base,
                                   max_workers=agents.max_workers(db))


async def system_prompt(assessment_id: int, base: Optional[str] = None) -> str:
    return await run_in_threadpool(_system_prompt, assessment_id, base)

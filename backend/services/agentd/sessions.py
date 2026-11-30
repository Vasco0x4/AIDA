"""
Steering an assessment's agent sessions from the web (contract, 3.2 and 3.3).

Several sessions of an assessment may run at once, all in its one container
(Settings > AI: ``max_sessions``). Starting one: the container (aida-runner),
aida-agentd's connection (60 s at most), a new gateway token, the system
prompt, then ``session.start``. Stopping one revokes its token. Every action
names its session; without one, it acts on the latest session (the first
routes of the console, and `aida run`).

A session's kind: ``pentest`` (a lead that may launch workers) or ``free``
(a plain conversation: no workers, no orchestration in its prompt). A new
session may start as a copy of another one's conversation (``fork_from``).
"""
import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional

from starlette.concurrency import run_in_threadpool

from config import settings
from database import SessionLocal
from models.agent import AgentSession
from models.assessment import Assessment
from services.agentd import agents, events, llm
from services.agentd.approvals import approvals
from services.agentd.containers import ContainerError, container_name, get_agent_containers
from services.agentd.events import ACTIVE_STATES, BUSY_STATES
from services.agentd.hub import hub
from services.agentd.prompt import build_system_prompt
from utils.logger import get_logger

logger = get_logger(__name__)

APPROVAL_MODES = ("settings", "ask_all")
KINDS = ("pentest", "free")
TITLE_LIMIT = 200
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


def _row(db, assessment_id: int, session_id: Optional[str]) -> AgentSession:
    """The session named, or the latest one."""
    _assessment(db, assessment_id)
    if session_id:
        row = db.get(AgentSession, session_id)
        if row is None or row.assessment_id != assessment_id:
            raise SessionError(404, "no_session", "No such session for this assessment.")
        return row
    row = events.latest_session(db, assessment_id)
    if row is None:
        raise SessionError(404, "no_session", "There is no session: start one first.")
    return row


def _row_view(assessment_id: int, session_id: Optional[str]) -> dict:
    with SessionLocal() as db:
        row = _row(db, assessment_id, session_id)
        return events.session_view(row) | {"gateway_token_id": row.gateway_token_id}


def default_title(prompt: str) -> str:
    """A session's name from its first message: its first line, shortened."""
    line = next((part.strip() for part in prompt.splitlines() if part.strip()), "")
    return line if len(line) <= 80 else line[:79].rstrip() + "…"


def _effective_state(assessment_id: int, session_id: str, stored: str) -> str:
    live = hub.live_state(assessment_id, session_id)
    return live.state if live is not None else stored


def _active_rows(assessment_id: int) -> List[dict]:
    with SessionLocal() as db:
        rows = (db.query(AgentSession)
                .filter(AgentSession.assessment_id == assessment_id, AgentSession.state != "ended")
                .all())
        cap = agents.max_sessions(db)
        return [{"id": r.id, "title": r.title, "state": r.state, "cap": cap} for r in rows]


async def _check_room(assessment_id: int, joining: Optional[str] = None) -> None:
    """409 too_many_sessions when ``max_sessions`` sessions are already active.

    ``joining``: a session about to become active (already counted if it is).
    """
    rows = await run_in_threadpool(_active_rows, assessment_id)
    cap = rows[0]["cap"] if rows else None
    active = [{"id": r["id"], "title": r["title"],
               "state": _effective_state(assessment_id, r["id"], r["state"])} for r in rows]
    active = [r for r in active if r["state"] in ACTIVE_STATES]
    if joining is not None and any(r["id"] == joining for r in active):
        return
    if cap is None:
        with SessionLocal() as db:
            cap = agents.max_sessions(db)
    if len(active) >= cap:
        raise SessionError(409, "too_many_sessions",
                           f"{len(active)} sessions already run on this assessment (limit {cap}): "
                           "pause or stop one first, or raise the limit in Settings > AI.",
                           {"active": active, "max_sessions": cap})


@dataclass
class StartPlan:
    session_id: str
    resume: bool
    model: str
    approval_mode: str
    max_turns: Optional[int]
    kind: str = "pentest"
    title: Optional[str] = None
    fork_from: Optional[str] = None


def _plan_start(assessment_id: int, prompt: str, model: Optional[str],
                approval_mode: Optional[str], budget_usd: Optional[float],
                max_turns: Optional[int], resume: bool, session_id: Optional[str] = None,
                kind: Optional[str] = None, title: Optional[str] = None,
                fork_from: Optional[str] = None) -> StartPlan:
    with SessionLocal() as db:
        _assessment(db, assessment_id)
        target = _row(db, assessment_id, session_id) if resume else None
        if target is not None and target.state == "held_by_terminal":
            raise SessionError(409, "session_busy", "The terminal holds this session: release it "
                               "first (DELETE .../agent/sessions/{id}/terminal).")
        source = None
        if fork_from and not resume:
            source = db.get(AgentSession, fork_from)
            if source is None or source.assessment_id != assessment_id:
                raise SessionError(404, "no_session", "No such session to copy for this assessment.")
        if kind is not None and kind not in KINDS:
            raise SessionError(422, "invalid_request", "kind must be pentest or free")
        if approval_mode is not None and approval_mode not in APPROVAL_MODES:
            raise SessionError(422, "invalid_request", "approval_mode must be settings or ask_all")
        before = target or source
        choice = _choice(db, assessment_id, model or (before.model if before else None))
        if budget_usd is not None:
            llm.set_budget(db, assessment_id, budget_usd)
            db.commit()
        refusal = llm.budget_refusal(db, assessment_id)
        if refusal:
            raise SessionError(402, "budget_reached", f"AIDA {refusal}. Raise the assessment's "
                               "budget to continue.")
        if target is not None:
            return StartPlan(target.id, True, choice.model, approval_mode or target.approval_mode,
                             max_turns if max_turns is not None else target.max_turns,
                             kind=target.kind or "pentest", title=target.title)
        return StartPlan(str(uuid.uuid4()), False, choice.model,
                         approval_mode or (source.approval_mode if source else "settings"),
                         max_turns,
                         kind=kind or (source.kind if source else None) or "pentest",
                         title=(title or "").strip()[:TITLE_LIMIT] or default_title(prompt),
                         fork_from=source.id if source else None)


def _prepare_start(assessment_id: int, user_id: Optional[int], plan: StartPlan) -> dict:
    """Token, session row and system prompt, committed together."""
    with SessionLocal() as db:
        assessment = _assessment(db, assessment_id)
        choice = _choice(db, assessment_id, plan.model)
        token_row, token = llm.issue_token(db, assessment_id, f"agent session {plan.session_id[:8]}",
                                           user_id)
        now = datetime.now(timezone.utc)
        row = db.get(AgentSession, plan.session_id)
        if row is None:
            row = AgentSession(id=plan.session_id, assessment_id=assessment_id,
                               created_by_user_id=user_id, started_at=now, kind=plan.kind,
                               title=plan.title, forked_from=plan.fork_from)
            db.add(row)
        elif row.gateway_token_id and row.gateway_token_id != token_row.id:
            llm.revoke_token(db, row.gateway_token_id)  # the previous (re)start's
        row.state, row.detail, row.ended_at = "starting", None, None
        row.model, row.approval_mode, row.max_turns = plan.model, plan.approval_mode, plan.max_turns
        row.gateway_token_id = token_row.id
        # A free session has no workers, and no orchestration in its prompt.
        max_workers = agents.max_workers(db) if plan.kind == "pentest" else None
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
                 resume: bool = False, session_id: Optional[str] = None,
                 kind: Optional[str] = None, title: Optional[str] = None,
                 fork_from: Optional[str] = None) -> dict:
    plan = await run_in_threadpool(_plan_start, assessment_id, prompt, model, approval_mode,
                                   budget_usd, max_turns, resume, session_id, kind, title, fork_from)
    live = hub.live_state(assessment_id, plan.session_id)
    if live is not None and live.state in BUSY_STATES:
        raise SessionError(409, "session_busy", "This session is running: interrupt or stop it "
                           "first, or send it a message.")
    if live is not None and live.state == "held_by_terminal":
        raise SessionError(409, "session_busy", "The terminal holds this session.")
    await _check_room(assessment_id, joining=plan.session_id)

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
        "agents": agents.definitions() if plan.kind == "pentest" else {},
        "max_workers": prepared["max_workers"],
    }
    if plan.fork_from and not plan.resume:
        data["fork_from"] = plan.fork_from
    if plan.max_turns:
        data["max_turns"] = plan.max_turns
    if not await hub.send(assessment_id, "session.start", data, plan.session_id):
        await run_in_threadpool(_revoke, prepared["token_id"])
        await run_in_threadpool(events.apply_state, assessment_id, plan.session_id, "error",
                                {"code": "agentd_unreachable"})
        raise SessionError(504, "agentd_unreachable", "aida-agentd disconnected.")
    hub.set_live(assessment_id, plan.session_id, state="starting", detail=None, live=True,
                 model=plan.model, approval_mode=plan.approval_mode)
    logger.info("Agent session started", assessment_id=assessment_id, session_id=plan.session_id,
                resume=plan.resume, kind=plan.kind, fork_from=plan.fork_from, model=plan.model,
                approval_mode=plan.approval_mode)
    return await events.relay_status(assessment_id, session_id=plan.session_id)


# --- routes ------------------------------------------------------------------------

async def start(assessment_id: int, user_id: Optional[int], prompt: str, **options) -> dict:
    async with _lock(assessment_id):
        return await _start(assessment_id, user_id, prompt, **options)


async def message(assessment_id: int, user_id: Optional[int], text: str,
                  session_id: Optional[str] = None) -> dict:
    async with _lock(assessment_id):
        row = await run_in_threadpool(_row_view, assessment_id, session_id)
        if row["state"] == "held_by_terminal":
            raise SessionError(409, "session_busy", "The terminal holds the session.")
        live = hub.live_state(assessment_id, row["id"])
        if live is not None and live.state not in ("ended", "held_by_terminal"):
            # A new turn for a session between turns makes it active again.
            await _check_room(assessment_id, joining=row["id"])
            if await hub.send(assessment_id, "session.message", {"text": text}, row["id"]):
                return await events.build_status(assessment_id, row["id"])
        # No Claude Code process for it any more: resume it with this message.
        return await _start(assessment_id, user_id, text, resume=True, session_id=row["id"])


async def interrupt(assessment_id: int, session_id: Optional[str] = None) -> dict:
    try:
        row = await run_in_threadpool(_row_view, assessment_id, session_id)
    except SessionError:
        if session_id:
            raise
        return await events.build_status(assessment_id)
    await hub.send(assessment_id, "session.interrupt", {}, row["id"])
    await approvals.cancel_session(assessment_id, row["id"], "interrupted")
    return await events.build_status(assessment_id, row["id"])


def _update(assessment_id: int, session_id: Optional[str], model: Optional[str],
            approval_mode: Optional[str], title: Optional[str], archived: Optional[bool]) -> dict:
    with SessionLocal() as db:
        row = _row(db, assessment_id, session_id)
        if model is not None:
            row.model = _choice(db, assessment_id, model).model
        if approval_mode is not None:
            if approval_mode not in APPROVAL_MODES:
                raise SessionError(422, "invalid_request", "approval_mode must be settings or ask_all")
            row.approval_mode = approval_mode
        if title is not None:
            title = title.strip()[:TITLE_LIMIT]
            if not title:
                raise SessionError(422, "invalid_request", "A session's title can't be empty")
            row.title = title
        if archived is not None:
            state = _effective_state(assessment_id, row.id, row.state)
            if archived and state in ACTIVE_STATES:
                raise SessionError(409, "session_busy", "Stop the session before archiving it.")
            row.archived_at = datetime.now(timezone.utc) if archived else None
        db.commit()
        return {"id": row.id}


async def update(assessment_id: int, model: Optional[str], approval_mode: Optional[str],
                 session_id: Optional[str] = None, title: Optional[str] = None,
                 archived: Optional[bool] = None) -> dict:
    async with _lock(assessment_id):
        row = await run_in_threadpool(_update, assessment_id, session_id, model, approval_mode,
                                      title, archived)
        if model is not None:
            await hub.send(assessment_id, "session.set_model", {"model": model}, row["id"])
        if approval_mode is not None:
            await hub.send(assessment_id, "session.set_approval_mode",
                           {"approval_mode": approval_mode}, row["id"])
        return await events.relay_status(assessment_id, session_id=row["id"])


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


async def stop(assessment_id: int, session_id: Optional[str] = None) -> dict:
    async with _lock(assessment_id):
        try:
            row = await run_in_threadpool(_row_view, assessment_id, session_id)
        except SessionError:
            if session_id:
                raise
            return await events.build_status(assessment_id)
        if row["state"] == "held_by_terminal":
            raise SessionError(409, "session_busy", "The terminal holds the session: release it "
                               "with DELETE .../agent/session/terminal.")
        await hub.send(assessment_id, "session.stop", {}, row["id"])
        await approvals.cancel_session(assessment_id, row["id"], "session_stopped")
        await run_in_threadpool(_end, assessment_id, row["id"], "stopped")
        hub.set_live(assessment_id, row["id"], state="ended", detail={"reason": "stopped"},
                     live=False)
        logger.info("Agent session stopped", assessment_id=assessment_id, session_id=row["id"])
        return await events.relay_status(assessment_id, session_id=row["id"])


async def stop_worker(assessment_id: int, session_id: str, agent_id: str) -> dict:
    """Every further action of the worker is refused: it ends and reports."""
    row = await run_in_threadpool(_row_view, assessment_id, session_id)
    if not await hub.send(assessment_id, "worker.stop", {"agent_id": agent_id}, row["id"]):
        raise SessionError(504, "agentd_unreachable", "aida-agentd is not connected.")
    logger.info("Agent worker stop requested", assessment_id=assessment_id, session_id=row["id"],
                agent_id=agent_id)
    return await events.build_status(assessment_id, row["id"])


def _take_for_terminal(assessment_id: int, user_id: Optional[int], new: bool,
                       session_id: Optional[str]) -> dict:
    with SessionLocal() as db:
        assessment = _assessment(db, assessment_id)
        target = None if new else (_row(db, assessment_id, session_id) if session_id
                                   else events.latest_session(db, assessment_id))
        resume = target is not None
        choice = _choice(db, assessment_id, target.model if resume else None)
        token_row, token = llm.issue_token(db, assessment_id, "terminal", user_id)
        now = datetime.now(timezone.utc)
        if resume:
            row = target
            llm.revoke_token(db, row.gateway_token_id)  # the web's
        else:
            row = AgentSession(id=str(uuid.uuid4()), assessment_id=assessment_id,
                               created_by_user_id=user_id, started_at=now, kind="pentest",
                               title="Terminal session", model=choice.model,
                               approval_mode="settings")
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


async def take_for_terminal(assessment_id: int, user_id: Optional[int], new: bool = False,
                            session_id: Optional[str] = None) -> dict:
    """The web lets go of a session (the latest one by default), the terminal gets it."""
    async with _lock(assessment_id):
        previous = None
        if not new:
            try:
                previous = await run_in_threadpool(_row_view, assessment_id, session_id)
            except SessionError:
                if session_id:
                    raise
        joining = previous["id"] if previous else None
        await _check_room(assessment_id, joining=joining)
        result = await run_in_threadpool(_take_for_terminal, assessment_id, user_id, new,
                                         session_id)
        if previous is not None:
            await approvals.cancel_session(assessment_id, previous["id"], "terminal_handoff")
        if await hub.send(assessment_id, "terminal.handoff",
                          {"system_prompt": result["system_prompt"]}, result["session_id"]):
            # The terminal must not resume the session while the web's Claude
            # Code still writes to it: wait for aida-agentd to let go.
            await _wait_state(assessment_id, result["session_id"], "held_by_terminal",
                              HANDOFF_TIMEOUT)
        logger.info("Agent session handed to the terminal", assessment_id=assessment_id,
                    session_id=result["session_id"], resume=result["resume"])
        await events.relay_status(assessment_id, session_id=result["session_id"])
        return result


async def _wait_state(assessment_id: int, session_id: str, state: str, timeout: float) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if not hub.is_connected(assessment_id):
            return False
        live = hub.live_state(assessment_id, session_id)
        if live is not None and live.state == state:
            return True
        await asyncio.sleep(0.2)
    return False


def _held(assessment_id: int, session_id: Optional[str]) -> List[str]:
    with SessionLocal() as db:
        _assessment(db, assessment_id)
        query = db.query(AgentSession.id).filter(AgentSession.assessment_id == assessment_id,
                                                 AgentSession.state == "held_by_terminal")
        if session_id:
            query = query.filter(AgentSession.id == session_id)
        return [sid for (sid,) in query.all()]


async def release_terminal(assessment_id: int, session_id: Optional[str] = None) -> dict:
    """Stop the terminal's Claude; the web may resume what it held."""
    async with _lock(assessment_id):
        held = await run_in_threadpool(_held, assessment_id, session_id)
        if not held and session_id is None:
            # An older terminal may hold the latest session without saying so.
            try:
                latest = await run_in_threadpool(_row_view, assessment_id, None)
                held = [latest["id"]]
            except SessionError:
                held = []
        try:
            await get_agent_containers().kill_terminal(assessment_id)
        except ContainerError as exc:
            raise SessionError(exc.status, exc.code, exc.message, exc.extra)
        for sid in held:
            await hub.send(assessment_id, "terminal.release", {}, sid)
            if await run_in_threadpool(_is_held, assessment_id, sid):
                await run_in_threadpool(_end, assessment_id, sid, "terminal_released")
                hub.set_live(assessment_id, sid, state="ended",
                             detail={"reason": "terminal_released"}, live=False)
        return await events.relay_status(assessment_id, session_id=held[0] if held else None)


def _is_held(assessment_id: int, session_id: str) -> bool:
    with SessionLocal() as db:
        row = db.get(AgentSession, session_id)
        return row is not None and row.assessment_id == assessment_id \
            and row.state == "held_by_terminal"


def _list(assessment_id: int, archived: bool) -> dict:
    with SessionLocal() as db:
        _assessment(db, assessment_id)
    return events._db_status(assessment_id, archived=archived)


async def list_sessions(assessment_id: int, archived: bool = False) -> dict:
    snapshot = await run_in_threadpool(_list, assessment_id, archived)
    events.merge_live(assessment_id, snapshot["sessions"])
    return {"sessions": snapshot["sessions"],
            "active_sessions": sum(1 for v in snapshot["sessions"] if v["state"] in ACTIVE_STATES),
            "max_sessions": snapshot["max_sessions"],
            "max_workers": snapshot["max_workers"]}


async def session_status(assessment_id: int, session_id: str) -> dict:
    await run_in_threadpool(_row_view, assessment_id, session_id)  # 404 when not this assessment's
    return await events.build_status(assessment_id, session_id)


def _system_prompt(assessment_id: int, base: Optional[str]) -> str:
    with SessionLocal() as db:
        assessment = _assessment(db, assessment_id)
        return build_system_prompt(assessment, container_name(assessment_id), base,
                                   max_workers=agents.max_workers(db))


async def system_prompt(assessment_id: int, base: Optional[str] = None) -> str:
    return await run_in_threadpool(_system_prompt, assessment_id, base)

"""
The agent console's REST API: /api/assessments/{id}/agent/... (admin only).

Sessions (several may run at once, Settings > AI: max_sessions):
    GET    /sessions                      the sessions, their numbers and workers
                                          (?archived=true: the archived ones)
    POST   /sessions                      a new session (pentest | free), or a
                                          copy of another one's conversation
    GET    /sessions/{sid}                the status, with that session
    PATCH  /sessions/{sid}                title, model, approval mode, archived
    DELETE /sessions/{sid}                stop it, revoke its gateway token
    POST   /sessions/{sid}/message        a message during the run, or a new
                                          turn (resumes a session without process)
    POST   /sessions/{sid}/interrupt      interrupt its current turn
    POST   /sessions/{sid}/terminal       the terminal takes it (`aida run --session`)
    DELETE /sessions/{sid}/terminal       stop the terminal's Claude
    POST   /sessions/{sid}/workers/{agent_id}/stop
                                          stop one worker: it ends and reports
    GET    /events                        stored events, in order
                                          (?after_id=&limit=&session_id=)

The latest session (contract, 3.2 and 3.3; the first console, `aida run`):
    GET    /session               status: container, aida-agentd, sessions, budget
    POST   /session               start (or resume) a session
    POST   /session/message       a message during the run, or a new turn
    POST   /session/interrupt     interrupt the current turn
    PATCH  /session               change the model or the approval mode
    DELETE /session               stop the session, revoke its gateway token
    POST   /session/terminal      the web lets go: session id + environment
    DELETE /session/terminal      stop the terminal's Claude; the web may resume

    POST   /system-prompt         the system prompt of the assessment's agents
                                  (prompt_router: any signed-in user, for `aida run`)

Errors carry {"detail": {"code", "message"}}, codes from the contract's
section 8 (container_unavailable 503, agentd_unreachable 504, session_busy
409, budget_reached 402, invalid_model 422) plus container_outdated (409,
from aida-runner), too_many_sessions (409, with the active sessions),
no_session (404), invalid_request (422) and llm_not_configured (503).
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from auth import get_current_user
from database import SessionLocal
from models.assessment import Assessment
from models.user import User
from services.agentd import events, sessions
from services.agentd.sessions import SessionError

router = APIRouter(prefix="/assessments/{assessment_id}/agent", tags=["agent"])
# Not admin-only: `aida run` fetches the prompt with the signed-in user's token.
prompt_router = APIRouter(prefix="/assessments/{assessment_id}/agent", tags=["agent"])

MAX_TEXT = 200_000
ID = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$"


class SessionStart(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=MAX_TEXT)
    model: Optional[str] = Field(None, max_length=200)
    approval_mode: Optional[str] = Field(None, pattern="^(settings|ask_all)$")
    # The assessment's hard budget at the gateway (Settings > AI), in $.
    budget_usd: Optional[float] = Field(None, ge=0, le=1_000_000)
    max_turns: Optional[int] = Field(None, ge=1, le=10_000)
    resume: bool = False
    # With resume: this session instead of the latest one.
    session_id: Optional[str] = Field(None, min_length=1, max_length=64)


class SessionCreate(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=MAX_TEXT)
    title: Optional[str] = Field(None, max_length=200)
    kind: Optional[str] = Field(None, pattern="^(pentest|free)$")
    # Start as a copy of this session's conversation.
    fork_from: Optional[str] = Field(None, pattern=ID)
    model: Optional[str] = Field(None, max_length=200)
    approval_mode: Optional[str] = Field(None, pattern="^(settings|ask_all)$")
    budget_usd: Optional[float] = Field(None, ge=0, le=1_000_000)
    max_turns: Optional[int] = Field(None, ge=1, le=10_000)


class SessionMessage(BaseModel):
    text: str = Field(..., min_length=1, max_length=MAX_TEXT)


class SessionUpdate(BaseModel):
    model: Optional[str] = Field(None, max_length=200)
    approval_mode: Optional[str] = Field(None, pattern="^(settings|ask_all)$")


class SessionPatch(SessionUpdate):
    title: Optional[str] = Field(None, min_length=1, max_length=200)
    archived: Optional[bool] = None


class TerminalTake(BaseModel):
    # True: a new session in the terminal instead of the current one.
    new: bool = False


class PromptRequest(BaseModel):
    # Replaces the default preprompt (aida run --preprompt FILE).
    base_prompt: Optional[str] = Field(None, max_length=MAX_TEXT)


def _error(exc: SessionError) -> HTTPException:
    return HTTPException(status_code=exc.status,
                         detail={"code": exc.code, "message": exc.message, **exc.extra})


def _exists(assessment_id: int) -> None:
    with SessionLocal() as db:
        if db.get(Assessment, assessment_id) is None:
            raise HTTPException(status_code=404,
                                detail={"code": "not_found", "message": "Assessment not found"})


# --- sessions ---------------------------------------------------------------------------

@router.get("/sessions")
async def list_sessions(assessment_id: int, archived: bool = Query(False)):
    try:
        return await sessions.list_sessions(assessment_id, archived=archived)
    except SessionError as exc:
        raise _error(exc)


@router.post("/sessions")
async def create_session(assessment_id: int, payload: SessionCreate,
                         user: User = Depends(get_current_user)):
    try:
        return await sessions.start(
            assessment_id, user.id, payload.prompt, model=payload.model,
            approval_mode=payload.approval_mode, budget_usd=payload.budget_usd,
            max_turns=payload.max_turns, kind=payload.kind, title=payload.title,
            fork_from=payload.fork_from)
    except SessionError as exc:
        raise _error(exc)


@router.get("/sessions/{session_id}")
async def read_one_session(assessment_id: int, session_id: str):
    try:
        return await sessions.session_status(assessment_id, session_id)
    except SessionError as exc:
        raise _error(exc)


@router.patch("/sessions/{session_id}")
async def patch_session(assessment_id: int, session_id: str, payload: SessionPatch):
    if all(v is None for v in (payload.model, payload.approval_mode, payload.title,
                                payload.archived)):
        raise HTTPException(status_code=422, detail={"code": "invalid_request",
                                                     "message": "Nothing to change"})
    try:
        return await sessions.update(assessment_id, payload.model, payload.approval_mode,
                                     session_id=session_id, title=payload.title,
                                     archived=payload.archived)
    except SessionError as exc:
        raise _error(exc)


@router.delete("/sessions/{session_id}")
async def stop_one_session(assessment_id: int, session_id: str):
    try:
        return await sessions.stop(assessment_id, session_id)
    except SessionError as exc:
        raise _error(exc)


@router.post("/sessions/{session_id}/message")
async def one_session_message(assessment_id: int, session_id: str, payload: SessionMessage,
                              user: User = Depends(get_current_user)):
    try:
        return await sessions.message(assessment_id, user.id, payload.text, session_id=session_id)
    except SessionError as exc:
        raise _error(exc)


@router.post("/sessions/{session_id}/interrupt")
async def one_session_interrupt(assessment_id: int, session_id: str):
    try:
        return await sessions.interrupt(assessment_id, session_id)
    except SessionError as exc:
        raise _error(exc)


@router.post("/sessions/{session_id}/terminal")
async def one_session_to_terminal(assessment_id: int, session_id: str,
                                  user: User = Depends(get_current_user)):
    try:
        return await sessions.take_for_terminal(assessment_id, user.id, session_id=session_id)
    except SessionError as exc:
        raise _error(exc)


@router.delete("/sessions/{session_id}/terminal")
async def one_session_from_terminal(assessment_id: int, session_id: str):
    try:
        return await sessions.release_terminal(assessment_id, session_id)
    except SessionError as exc:
        raise _error(exc)


@router.post("/sessions/{session_id}/workers/{agent_id}/stop")
async def stop_worker(assessment_id: int, session_id: str, agent_id: str):
    if not (0 < len(agent_id) <= 64):
        raise HTTPException(status_code=422, detail={"code": "invalid_request",
                                                     "message": "Invalid worker id"})
    try:
        return await sessions.stop_worker(assessment_id, session_id, agent_id)
    except SessionError as exc:
        raise _error(exc)


# --- the latest session ---------------------------------------------------------------------

@router.get("/session")
async def read_session(assessment_id: int):
    await run_in_threadpool(_exists, assessment_id)
    return await events.build_status(assessment_id)


@router.post("/session")
async def start_session(assessment_id: int, payload: SessionStart,
                        user: User = Depends(get_current_user)):
    try:
        return await sessions.start(
            assessment_id, user.id, payload.prompt, model=payload.model,
            approval_mode=payload.approval_mode, budget_usd=payload.budget_usd,
            max_turns=payload.max_turns, resume=payload.resume or payload.session_id is not None,
            session_id=payload.session_id)
    except SessionError as exc:
        raise _error(exc)


@router.post("/session/message")
async def session_message(assessment_id: int, payload: SessionMessage,
                          user: User = Depends(get_current_user)):
    try:
        return await sessions.message(assessment_id, user.id, payload.text)
    except SessionError as exc:
        raise _error(exc)


@router.post("/session/interrupt")
async def session_interrupt(assessment_id: int):
    try:
        return await sessions.interrupt(assessment_id)
    except SessionError as exc:
        raise _error(exc)


@router.patch("/session")
async def update_session(assessment_id: int, payload: SessionUpdate):
    if payload.model is None and payload.approval_mode is None:
        raise HTTPException(status_code=422, detail={"code": "invalid_request",
                                                     "message": "Nothing to change"})
    try:
        return await sessions.update(assessment_id, payload.model, payload.approval_mode)
    except SessionError as exc:
        raise _error(exc)


@router.delete("/session")
async def stop_session(assessment_id: int):
    try:
        return await sessions.stop(assessment_id)
    except SessionError as exc:
        raise _error(exc)


@router.get("/events")
async def list_events(assessment_id: int, after_id: int = Query(0, ge=0),
                      limit: int = Query(200, ge=1, le=1000),
                      session_id: Optional[str] = Query(None, min_length=1, max_length=64)):
    await run_in_threadpool(_exists, assessment_id)
    rows = await run_in_threadpool(events.list_events, assessment_id, after_id, limit + 1,
                                   session_id)
    has_more = len(rows) > limit
    rows = rows[:limit]
    return {"events": rows, "has_more": has_more,
            "last_id": rows[-1]["id"] if rows else after_id or None}


@router.post("/session/terminal")
async def take_for_terminal(assessment_id: int, payload: Optional[TerminalTake] = None,
                            user: User = Depends(get_current_user)):
    try:
        return await sessions.take_for_terminal(assessment_id, user.id,
                                                new=bool(payload and payload.new))
    except SessionError as exc:
        raise _error(exc)


@router.delete("/session/terminal")
async def release_terminal(assessment_id: int):
    try:
        return await sessions.release_terminal(assessment_id)
    except SessionError as exc:
        raise _error(exc)


@prompt_router.post("/system-prompt")
async def agent_system_prompt(assessment_id: int, payload: Optional[PromptRequest] = None):
    try:
        prompt = await sessions.system_prompt(assessment_id,
                                              payload.base_prompt if payload else None)
    except SessionError as exc:
        raise _error(exc)
    return {"system_prompt": prompt}

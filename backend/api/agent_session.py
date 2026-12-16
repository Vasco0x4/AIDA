"""
Agent sessions: /api/assessments/{id}/agent/... (admin only).

Claude Code runs each session in the terminal (`aida run`), in its own tmux
session in the assessment's agent container. These routes keep the list and
give `aida run` what a session needs; nothing here drives Claude.

    GET    /sessions                  the sessions, the latest first
                                      (?archived=true: the archived ones)
    POST   /sessions                  open a new session for the terminal
                                      ({title, model, context}: context is
                                      the model's window for this launch,
                                      "1m", "200k"..., else Settings > AI or
                                      detected)
    PATCH  /sessions/{sid}            title, model (from its next run), archived
    POST   /sessions/{sid}/terminal   reopen it for the terminal: new gateway
                                      token, environment, system prompt, workers
    DELETE /sessions/{sid}/terminal   its tmux session ended: revoke its token

    POST   /system-prompt             the system prompt of the assessment's agents
                                      (prompt_router: any signed-in user)

Errors carry {"detail": {"code", "message"}}: not_found and no_session (404),
invalid_model and invalid_request (422), llm_not_configured (503).
"""
from typing import Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from auth import get_current_user
from models.user import User
from services.agentd import sessions
from services.agentd.sessions import SessionError
from services.llm import context

router = APIRouter(prefix="/assessments/{assessment_id}/agent", tags=["agent"])
# Not admin-only: `aida run --preprompt` fetches the prompt with the user's token.
prompt_router = APIRouter(prefix="/assessments/{assessment_id}/agent", tags=["agent"])

MAX_TEXT = 200_000


class SessionOpen(BaseModel):
    title: Optional[str] = Field(None, max_length=200)
    model: Optional[str] = Field(None, max_length=200)
    context: Optional[Union[int, str]] = None


class SessionReopen(BaseModel):
    model: Optional[str] = Field(None, max_length=200)
    context: Optional[Union[int, str]] = None


class SessionPatch(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=200)
    model: Optional[str] = Field(None, max_length=200)
    archived: Optional[bool] = None


class PromptRequest(BaseModel):
    # Replaces the default preprompt (aida run --preprompt FILE).
    base_prompt: Optional[str] = Field(None, max_length=MAX_TEXT)


def _error(exc: SessionError) -> HTTPException:
    return HTTPException(status_code=exc.status,
                         detail={"code": exc.code, "message": exc.message, **exc.extra})


def _context(value) -> Optional[int]:
    try:
        return context.parse(value)
    except ValueError as exc:
        raise _error(SessionError(422, "invalid_request", str(exc)))


async def _call(fn, *args, **kwargs):
    try:
        return await run_in_threadpool(fn, *args, **kwargs)
    except SessionError as exc:
        raise _error(exc)


@router.get("/sessions")
async def list_sessions(assessment_id: int, archived: bool = Query(False)):
    return await _call(sessions.list_sessions, assessment_id, archived)


@router.post("/sessions")
async def open_session(assessment_id: int, payload: Optional[SessionOpen] = None,
                       user: User = Depends(get_current_user)):
    payload = payload or SessionOpen()
    return await _call(sessions.open_for_terminal, assessment_id, user.id,
                       model=payload.model, title=payload.title,
                       context_window=_context(payload.context))


@router.patch("/sessions/{session_id}")
async def patch_session(assessment_id: int, session_id: str, payload: SessionPatch):
    return await _call(sessions.update, assessment_id, session_id, title=payload.title,
                       model=payload.model, archived=payload.archived)


@router.post("/sessions/{session_id}/terminal")
async def reopen_session(assessment_id: int, session_id: str,
                         payload: Optional[SessionReopen] = None,
                         user: User = Depends(get_current_user)):
    payload = payload or SessionReopen()
    return await _call(sessions.open_for_terminal, assessment_id, user.id,
                       session_id=session_id, model=payload.model,
                       context_window=_context(payload.context))


@router.delete("/sessions/{session_id}/terminal")
async def close_session(assessment_id: int, session_id: str):
    return await _call(sessions.close_terminal, assessment_id, session_id)


@prompt_router.post("/system-prompt")
async def agent_system_prompt(assessment_id: int, payload: Optional[PromptRequest] = None):
    prompt = await _call(sessions.system_prompt, assessment_id,
                         payload.base_prompt if payload else None)
    return {"system_prompt": prompt}

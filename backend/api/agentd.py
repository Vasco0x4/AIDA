"""
The agent containers' endpoint (not for users).

``/api/agentd/command-log``: aida-hook, Claude Code's hook in the container,
logs each Bash command of the agent there, so Command History shows them.
When an active tool in it targets a host outside the scope, the answer carries
``agent_notice``, which aida-hook hands back to Claude Code (additionalContext),
and the user gets an out-of-scope alert (services/scope_alerts.py).

It takes the container's agent key (``Authorization: Bearer $AIDA_AGENT_KEY``)
from a private address only, never through the reverse proxy (which also
blocks /api/agentd/). See services/agentd/auth.py.
"""
import json
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from database import SessionLocal
from models import Assessment, CommandHistory
from services.agentd.auth import AgentIdentity, authenticate_agent_key, bearer, client_refusal
from services import scope_alerts
from services.agentd.containers import container_name
from utils.logger import get_logger
from websocket.events import event_command_completed, event_command_failed, event_scope_alert
from websocket.manager import manager

logger = get_logger(__name__)

router = APIRouter(prefix="/agentd", tags=["agentd"])

MAX_OUTPUT = 256 * 1024
MAX_LOG_BODY = 2 * 1024 * 1024


# --- command log (aida-hook) ------------------------------------------------------

class CommandLog(BaseModel):
    session_id: Optional[str] = Field(None, max_length=64)
    mode: str = Field("terminal", pattern="^(web|terminal)$")
    command: str = Field(..., min_length=1)
    stdout: str = ""
    stderr: str = ""
    interrupted: bool = False
    success: Optional[bool] = None
    tool_use_id: Optional[str] = Field(None, max_length=64)
    duration_ms: Optional[float] = Field(None, ge=0)
    background: bool = False
    # Set by Claude Code when a worker (sub-agent) ran the command.
    agent_id: Optional[str] = Field(None, max_length=64)
    agent_type: Optional[str] = Field(None, max_length=64)


def _clip(text: str) -> str:
    text = (text or "").replace("\x00", "")
    data = text.encode("utf-8", errors="replace")
    if len(data) <= MAX_OUTPUT:
        return text
    return data[:MAX_OUTPUT].decode("utf-8", errors="ignore") + "\n[truncated]"


def _write_command(identity: AgentIdentity, entry: CommandLog) -> dict:
    from schemas.command import CommandResponse

    success = entry.success if entry.success is not None else not entry.interrupted
    with SessionLocal() as db:
        assessment = db.get(Assessment, identity.assessment_id)
        row = CommandHistory(
            assessment_id=identity.assessment_id,
            container_name=container_name(identity.assessment_id),
            command=_clip(entry.command),
            stdout=_clip(entry.stdout),
            stderr=_clip(entry.stderr),
            returncode=0 if success else None,
            execution_time=entry.duration_ms / 1000.0 if entry.duration_ms is not None else None,
            success=success,
            phase="agent",
            status="completed" if success else "failed",
            command_type="shell",
            agent_id=entry.agent_id or None,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        data = CommandResponse.model_validate(row).model_dump(mode="json")
        data["assessment_name"] = assessment.name if assessment else None
        data["agent"] = {"mode": entry.mode, "session_id": entry.session_id,
                         "tool_use_id": entry.tool_use_id, "background": entry.background,
                         "agent_id": entry.agent_id, "agent_type": entry.agent_type}
        return data


def _scope_check(identity: AgentIdentity, entry: CommandLog):
    """(the agent's notice or None, new alerts); never fails the command log."""
    try:
        with SessionLocal() as db:
            assessment = db.get(Assessment, identity.assessment_id)
            if assessment is None:
                return None, []
            return scope_alerts.check(db, assessment, command=entry.command, source="terminal")
    except Exception as exc:
        logger.warning("Scope check failed", assessment_id=identity.assessment_id, error=str(exc))
        return None, []


@router.post("/command-log", status_code=status.HTTP_201_CREATED)
async def command_log(request: Request):
    host = request.client.host if request.client else None
    refusal = client_refusal(host, request.headers)
    if refusal:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=refusal)
    identity = await run_in_threadpool(authenticate_agent_key, bearer(request.headers))
    if identity is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid agent key")
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > MAX_LOG_BODY:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                            detail="Command log too large")
    body = bytearray()
    try:
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_LOG_BODY:
                raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                                    detail="Command log too large")
    except ClientDisconnect:
        # aida-hook went away mid-request (its Claude Code process exited).
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Client disconnected")
    try:
        entry = CommandLog.model_validate_json(bytes(body))
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=json.loads(exc.json(include_url=False)))
    command = await run_in_threadpool(_write_command, identity, entry)
    event = event_command_completed if command["success"] else event_command_failed
    await manager.broadcast(event(identity.assessment_id, command),
                            assessment_id=identity.assessment_id)
    notice, alerts = await run_in_threadpool(_scope_check, identity, entry)
    for alert in alerts:
        await manager.broadcast(event_scope_alert(identity.assessment_id, alert),
                                assessment_id=identity.assessment_id)
    if notice:
        return {"id": command["id"], "agent_notice": notice}
    return {"id": command["id"]}

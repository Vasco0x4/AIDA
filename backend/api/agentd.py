"""
Endpoints of aida-agentd, the daemon of the agent containers (not for users).

- ``/api/agentd/ws``: the WebSocket aida-agentd opens to the backend;
- ``/api/agentd/command-log``: aida-hook logs each Bash command there.

Both take the container's agent key (``Authorization: Bearer $AIDA_AGENT_KEY``)
from a private address only, never through the reverse proxy (which also
blocks /api/agentd/). See services/agentd/auth.py.
"""
import asyncio
import json
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from database import SessionLocal
from models import Assessment, CommandHistory
from services.agentd import channel
from services.agentd import workers as agent_workers
from services.agentd.auth import AgentIdentity, authenticate_agent_key, bearer, client_refusal
from services.agentd.containers import container_name
from services.agentd.hub import PROTOCOL_VERSION, Connection, envelope, hub
from utils.logger import get_logger
from websocket.events import event_command_completed, event_command_failed
from websocket.manager import manager

logger = get_logger(__name__)

router = APIRouter(prefix="/agentd", tags=["agentd"])

CLOSE_UNAUTHORIZED = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_BAD_HELLO = 4400
HELLO_TIMEOUT = 15.0
MAX_FRAME_CHARS = 8 * 1024 * 1024
MAX_OUTPUT = 256 * 1024
MAX_LOG_BODY = 2 * 1024 * 1024


def _parse(raw: str) -> Optional[dict]:
    if len(raw) > MAX_FRAME_CHARS:
        return None
    try:
        env = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(env, dict) or env.get("v") != PROTOCOL_VERSION:
        return None
    if not isinstance(env.get("type"), str) or not isinstance(env.get("data", {}), dict):
        return None
    env.setdefault("data", {})
    return env


def _approval_timeout() -> int:
    from api.pending_commands import get_command_settings

    with SessionLocal() as db:
        return int(get_command_settings(db).get("timeout_seconds") or 30)


@router.websocket("/ws")
async def agentd_channel(websocket: WebSocket):
    host = websocket.client.host if websocket.client else None
    refusal = client_refusal(host, websocket.headers)
    if refusal:
        logger.warning("agentd channel refused", client=host, reason=refusal)
        await websocket.close(code=CLOSE_FORBIDDEN)
        return
    identity: Optional[AgentIdentity] = await run_in_threadpool(
        authenticate_agent_key, bearer(websocket.headers))
    if identity is None:
        logger.warning("agentd channel: invalid agent key", client=host)
        await websocket.close(code=CLOSE_UNAUTHORIZED)
        return

    await websocket.accept()
    try:
        hello = _parse(await asyncio.wait_for(websocket.receive_text(), HELLO_TIMEOUT))
    except (asyncio.TimeoutError, WebSocketDisconnect, RuntimeError):
        hello = None
    if hello is None or hello["type"] != "hello":
        await websocket.close(code=CLOSE_BAD_HELLO, reason="expected hello")
        return

    conn = Connection(websocket=websocket, assessment_id=identity.assessment_id,
                      key_id=identity.key_id, hello=hello["data"])
    timeout = await run_in_threadpool(_approval_timeout)
    await conn.send(envelope("welcome", {"assessment_id": identity.assessment_id,
                                         "protocol": PROTOCOL_VERSION,
                                         "approval_timeout_seconds": timeout}))
    await hub.attach(conn)
    try:
        await channel.on_hello(conn, hello)
        while True:
            raw = await websocket.receive_text()
            env = _parse(raw)
            if env is None:
                logger.warning("agentd: invalid frame dropped", assessment_id=conn.assessment_id)
                continue
            try:
                await channel.on_frame(conn, env)
            except Exception:
                logger.exception("agentd: frame handling failed", assessment_id=conn.assessment_id,
                                 type=env.get("type"))
    except WebSocketDisconnect:
        pass
    except RuntimeError:
        pass  # closed while receiving (replaced by a newer connection)
    finally:
        if hub.detach(conn):
            await channel.on_disconnect(conn.assessment_id)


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
        mission = None
        if entry.agent_id:
            mission = agent_workers.missions(db, identity.assessment_id, [entry.agent_id]).get(
                entry.agent_id)
        data = CommandResponse.model_validate(row).model_dump(mode="json")
        data["assessment_name"] = assessment.name if assessment else None
        data["agent_mission"] = mission
        data["agent"] = {"mode": entry.mode, "session_id": entry.session_id,
                         "tool_use_id": entry.tool_use_id, "background": entry.background,
                         "agent_id": entry.agent_id, "agent_type": entry.agent_type,
                         "mission": mission}
        return data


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
    return {"id": command["id"]}

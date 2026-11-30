"""
Open aida-agentd connections, one per assessment.

A new connection for an assessment replaces the old one (closed with 4409).
Callers wait for a connection with ``wait_connected`` (session start) and
send commands with ``send``; a command to an assessment without a connection
is simply not delivered (``send`` returns False).
"""
import asyncio
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import WebSocket

from utils.logger import get_logger

logger = get_logger(__name__)

PROTOCOL_VERSION = 1
CLOSE_REPLACED = 4409


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def envelope(type_: str, data: Optional[dict] = None, session_id: Optional[str] = None) -> dict:
    env: Dict[str, Any] = {
        "v": PROTOCOL_VERSION, "type": type_, "id": str(uuid.uuid4()), "ts": now_iso(),
        "data": data or {},
    }
    if session_id:
        env["session_id"] = session_id
    return env


@dataclass
class LiveState:
    """What aida-agentd last said about one of its sessions."""
    state: str = "idle"
    session_id: Optional[str] = None
    detail: Optional[dict] = None
    live: bool = False  # a Claude Code process is running for the session
    model: Optional[str] = None
    approval_mode: Optional[str] = None


@dataclass
class Connection:
    websocket: WebSocket
    assessment_id: int
    key_id: int
    hello: dict = field(default_factory=dict)
    connected_at: str = field(default_factory=now_iso)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False

    async def send(self, env: dict) -> bool:
        async with self.lock:
            if self.closed:
                return False
            try:
                await self.websocket.send_text(json.dumps(env, default=str))
                return True
            except Exception as exc:  # the socket is going away
                logger.info("agentd send failed", assessment_id=self.assessment_id,
                            type=env.get("type"), error=type(exc).__name__)
                self.closed = True
                return False

    async def close(self, code: int, reason: str = "") -> None:
        self.closed = True
        try:
            await self.websocket.close(code=code, reason=reason)
        except Exception:
            pass


class AgentdHub:
    def __init__(self):
        self._connections: Dict[int, Connection] = {}
        self._waiters: Dict[int, asyncio.Event] = {}
        # assessment id -> session id -> what aida-agentd last said of it
        self.live: Dict[int, Dict[str, LiveState]] = {}

    def get(self, assessment_id: int) -> Optional[Connection]:
        conn = self._connections.get(assessment_id)
        return conn if conn is not None and not conn.closed else None

    def is_connected(self, assessment_id: int) -> bool:
        return self.get(assessment_id) is not None

    def live_sessions(self, assessment_id: int) -> Dict[str, LiveState]:
        """The sessions aida-agentd reported, while it is connected."""
        if not self.is_connected(assessment_id):
            return {}
        return self.live.get(assessment_id, {})

    def live_state(self, assessment_id: int, session_id: Optional[str]) -> Optional[LiveState]:
        if not session_id:
            return None
        return self.live_sessions(assessment_id).get(session_id)

    def set_live(self, assessment_id: int, session_id: str, **fields) -> LiveState:
        sessions = self.live.setdefault(assessment_id, {})
        live = sessions.get(session_id)
        if live is None:
            live = sessions[session_id] = LiveState(session_id=session_id)
        for name, value in fields.items():
            setattr(live, name, value)
        return live

    def _event(self, assessment_id: int) -> asyncio.Event:
        event = self._waiters.get(assessment_id)
        if event is None:
            event = self._waiters[assessment_id] = asyncio.Event()
        return event

    async def attach(self, conn: Connection) -> None:
        old = self._connections.get(conn.assessment_id)
        self._connections[conn.assessment_id] = conn
        self._event(conn.assessment_id).set()
        if old is not None and old is not conn and not old.closed:
            logger.info("agentd connection replaced", assessment_id=conn.assessment_id)
            await old.close(CLOSE_REPLACED, "replaced by a newer connection")

    def detach(self, conn: Connection) -> bool:
        """Forget ``conn``. True when it was the assessment's current connection."""
        conn.closed = True
        if self._connections.get(conn.assessment_id) is conn:
            del self._connections[conn.assessment_id]
            self._event(conn.assessment_id).clear()
            return True
        return False

    async def wait_connected(self, assessment_id: int, timeout: float) -> Optional[Connection]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            conn = self.get(assessment_id)
            if conn is not None:
                return conn
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            event = self._event(assessment_id)
            # Set by a connection that has closed since: wait for the next one.
            event.clear()
            try:
                await asyncio.wait_for(event.wait(), remaining)
            except asyncio.TimeoutError:
                return self.get(assessment_id)

    async def send(self, assessment_id: int, type_: str, data: Optional[dict] = None,
                   session_id: Optional[str] = None) -> bool:
        conn = self.get(assessment_id)
        if conn is None:
            return False
        return await conn.send(envelope(type_, data, session_id))

    async def close_all(self) -> None:
        for conn in list(self._connections.values()):
            await conn.close(1001, "backend shutting down")
        self._connections.clear()


hub = AgentdHub()

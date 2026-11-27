"""
Helpers for the aida-agentd tests: the backend served by a real uvicorn
(in a thread, with its own event loop), a fake aida-agentd client and a fake
container provider.

The server holds the agentd hub and the approval timers; tests run code in
its loop with ``BackendServer.call``.
"""
import asyncio
import json
import threading
import time
import uuid
from typing import Optional

import httpx
import uvicorn
from fastapi import Depends, FastAPI
from websockets.asyncio.client import connect

from api import agent_session, agentd, pending_commands, websocket
from auth import create_access_token, get_current_user, require_admin
from services.agentd.containers import AgentContainers, ContainerStatus, ContainerUnavailable


def build_app() -> FastAPI:
    app = FastAPI()
    app.include_router(websocket.router, prefix="/api")
    app.include_router(agentd.router, prefix="/api")
    app.include_router(agent_session.router, prefix="/api", dependencies=[Depends(require_admin)])
    app.include_router(agent_session.prompt_router, prefix="/api",
                       dependencies=[Depends(get_current_user)])
    app.include_router(pending_commands.router, prefix="/api", dependencies=[Depends(get_current_user)])
    app.include_router(pending_commands.settings_router, prefix="/api",
                       dependencies=[Depends(get_current_user)])
    return app


class BackendServer:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        config = uvicorn.Config(build_app(), host="127.0.0.1", port=0, lifespan="off",
                                log_level="warning", ws="websockets", loop="asyncio")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self.server.serve())

    def start(self) -> "BackendServer":
        self.thread.start()
        deadline = time.time() + 20
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("uvicorn did not start")
            time.sleep(0.05)
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        return self

    def stop(self):
        self.server.should_exit = True
        self.thread.join(10)

    @property
    def http(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def ws(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    def call(self, coro, timeout: float = 10):
        """Run a coroutine in the server's loop (hub, approval timers...)."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)


class FakeContainers(AgentContainers):
    def __init__(self, state: str = "running", fail: Optional[str] = None):
        self.state = state
        self.fail = fail
        self.ensured = 0
        self.killed = 0

    async def status(self, assessment_id: int) -> ContainerStatus:
        return ContainerStatus(state=self.state, name=f"aida-agent-{assessment_id}", sandbox="2")

    async def ensure(self, assessment_id: int, user_id=None) -> ContainerStatus:
        self.ensured += 1
        self.ensured_by = user_id
        if self.fail:
            raise ContainerUnavailable(self.fail)
        self.state = "running"
        return await self.status(assessment_id)

    async def kill_terminal(self, assessment_id: int) -> None:
        self.killed += 1


def envelope(type_: str, data: Optional[dict] = None, session_id: Optional[str] = None,
             event_id: Optional[str] = None) -> dict:
    env = {"v": 1, "type": type_, "id": event_id or str(uuid.uuid4()),
           "ts": "2026-11-27T12:00:00.000Z", "data": data or {}}
    if session_id:
        env["session_id"] = session_id
    return env


class FakeAgentd:
    """What aida-agentd does on the wire, driven by the test."""

    def __init__(self, server: BackendServer, key: str, headers: Optional[dict] = None):
        self.server = server
        self.key = key
        self.headers = headers or {}
        self.ws = None
        self.welcome = None
        self.received = []

    async def connect(self, state: str = "idle", session_id: Optional[str] = None,
                      **hello) -> dict:
        headers = {"Authorization": f"Bearer {self.key}", **self.headers}
        self.ws = await connect(self.server.ws + "/api/agentd/ws", additional_headers=headers,
                                proxy=None, open_timeout=10)
        data = {"agentd_version": "test", "sdk_version": "0", "claude_code_version": "0",
                "state": state, **hello}
        if session_id:
            data["session_id"] = session_id
        await self.ws.send(json.dumps(envelope("hello", data)))
        self.welcome = await self.recv("welcome")
        return self.welcome

    async def send(self, type_: str, data: Optional[dict] = None,
                   session_id: Optional[str] = None, event_id: Optional[str] = None) -> dict:
        env = envelope(type_, data, session_id, event_id)
        await self.ws.send(json.dumps(env))
        return env

    async def recv(self, type_: Optional[str] = None, timeout: float = 10) -> dict:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError(f"no {type_ or 'frame'} received")
            env = json.loads(await asyncio.wait_for(self.ws.recv(), remaining))
            self.received.append(env)
            if type_ is None or env["type"] == type_:
                return env

    async def no_frame(self, timeout: float = 0.5) -> bool:
        try:
            env = json.loads(await asyncio.wait_for(self.ws.recv(), timeout))
        except asyncio.TimeoutError:
            return True
        self.received.append(env)
        return False

    async def close(self):
        if self.ws is not None:
            await self.ws.close()


class Console:
    """The web UI's side: REST calls with the admin JWT, and its assessment WebSocket."""

    def __init__(self, server: BackendServer, user):
        self.server = server
        self.token = create_access_token(user.id, user.username)
        self.client = httpx.AsyncClient(base_url=server.http + "/api", timeout=30,
                                        headers={"Authorization": f"Bearer {self.token}"})
        self.ws = None

    async def watch(self, assessment_id: int):
        self.ws = await connect(f"{self.server.ws}/api/ws/assessment/{assessment_id}?token={self.token}",
                                proxy=None)
        await self.event("connected")

    async def event(self, type_: str, timeout: float = 10, where=None) -> dict:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError(f"no {type_} event on the assessment WebSocket")
            event = json.loads(await asyncio.wait_for(self.ws.recv(), remaining))
            if event.get("type") == type_ and (where is None or where(event)):
                return event

    async def close(self):
        await self.client.aclose()
        if self.ws is not None:
            await self.ws.close()

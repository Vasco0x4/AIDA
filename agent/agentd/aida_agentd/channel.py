"""The outgoing WebSocket to the backend, kept open for the container's life.

- `Authorization: Bearer $AIDA_AGENT_KEY`; no port is opened in the container.
- On each connection: `hello`, then wait for `welcome`, then resend the last
  `replay_size` events (the backend drops duplicates by envelope id) and the
  tool checks still waiting for a decision.
- Reconnects with a growing delay, 1 s up to 30 s. WebSocket pings every 20 s.

Events emitted while the backend is unreachable wait in the replay buffer.
"""
from __future__ import annotations

import asyncio
import logging
import random
from collections import deque
from typing import Awaitable, Callable, Deque, Iterable, Optional

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from . import protocol
from .config import Config

log = logging.getLogger("aida_agentd.channel")

MIN_BACKOFF = 1.0
MAX_BACKOFF = 30.0
PING_INTERVAL = 20.0
WELCOME_TIMEOUT = 15.0
MAX_FRAME = 16 * 1024 * 1024


class Channel:
    def __init__(
        self,
        config: Config,
        on_message: Callable[[dict], Awaitable[None]],
        hello: Callable[[], dict],
        resend: Callable[[], Iterable[dict]] = lambda: (),
        on_connected: Optional[Callable[[dict], Awaitable[None]]] = None,
    ):
        self.config = config
        self._on_message = on_message
        self._hello = hello
        self._resend = resend
        self._on_connected = on_connected
        self._buffer: Deque[dict] = deque(maxlen=config.replay_size)
        self._ws = None
        self._ready = False
        self._send_lock = asyncio.Lock()
        self.welcome: dict = {}
        self.connected = asyncio.Event()
        self._stopping = False

    # --- sending ---------------------------------------------------------------

    async def emit(self, type_: str, data: Optional[dict] = None,
                   session_id: Optional[str] = None, replay: bool = True) -> dict:
        """Send an event now, or keep it for the next connection."""
        env = protocol.envelope(type_, data, session_id)
        if replay:
            self._buffer.append(env)
        await self.send(env)
        return env

    async def send(self, env: dict) -> bool:
        async with self._send_lock:
            if self._ws is None or not self._ready:
                return False
            try:
                await self._ws.send(protocol.dumps(env))
                return True
            except (ConnectionClosed, WebSocketException, OSError) as exc:
                log.info("send failed (%s), the event is resent after reconnecting",
                         type(exc).__name__)
                return False

    # --- connection loop -------------------------------------------------------

    async def run(self) -> None:
        backoff = MIN_BACKOFF
        while not self._stopping:
            try:
                await self._connect_once()
                backoff = MIN_BACKOFF  # the connection was up: start over
            except InvalidStatus as exc:
                status = getattr(exc.response, "status_code", "?")
                log.warning("backend refused the channel (HTTP %s)", status)
            except (OSError, asyncio.TimeoutError, WebSocketException) as exc:
                log.info("channel down: %s", type(exc).__name__)
            except asyncio.CancelledError:
                raise
            except Exception:  # never let the loop die
                log.exception("channel error")
            if self._stopping:
                break
            delay = backoff * (0.8 + 0.4 * random.random())
            log.info("reconnecting in %.1f s", delay)
            await asyncio.sleep(delay)
            backoff = min(backoff * 2, MAX_BACKOFF)

    async def _connect_once(self) -> None:
        headers = {"Authorization": f"Bearer {self.config.agent_key}"}
        async with connect(
            self.config.ws_url,
            additional_headers=headers,
            proxy=None,
            open_timeout=10,
            ping_interval=PING_INTERVAL,
            ping_timeout=PING_INTERVAL,
            close_timeout=5,
            max_size=MAX_FRAME,
            user_agent_header="aida-agentd",
        ) as ws:
            await ws.send(protocol.dumps(protocol.envelope("hello", self._hello())))
            welcome = await asyncio.wait_for(self._wait_welcome(ws), WELCOME_TIMEOUT)
            self.welcome = welcome.get("data") or {}
            async with self._send_lock:
                self._ws = ws
                replayed = 0
                for env in list(self._buffer) + list(self._resend()):
                    await ws.send(protocol.dumps(env))
                    replayed += 1
                self._ready = True
            self.connected.set()
            log.info("channel up (assessment %s), %d events resent",
                     self.welcome.get("assessment_id"), replayed)
            try:
                if self._on_connected is not None:
                    await self._on_connected(self.welcome)
                async for raw in ws:
                    env = protocol.parse(raw)
                    if env is None:
                        log.warning("ignored an invalid frame")
                        continue
                    try:
                        await self._on_message(env)
                    except Exception:
                        log.exception("error handling %s", env.get("type"))
            except ConnectionClosed as exc:
                log.info("channel closed by the backend (%s %s)",
                         exc.rcvd.code if exc.rcvd else "-", exc.rcvd.reason if exc.rcvd else "")
            finally:
                async with self._send_lock:
                    self._ws = None
                    self._ready = False
                self.connected.clear()

    async def _wait_welcome(self, ws) -> dict:
        async for raw in ws:
            env = protocol.parse(raw)
            if env is not None and env["type"] == "welcome":
                return env
            log.warning("expected welcome, got %s", env and env.get("type"))
        raise ConnectionError("closed before welcome")

    async def close(self) -> None:
        self._stopping = True
        async with self._send_lock:
            ws = self._ws
        if ws is not None:
            await ws.close()

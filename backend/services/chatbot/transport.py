"""HTTP transports for chatbot audits.

A transport is the ONLY piece that knows how to talk to a specific bot; the rest
of the harness is target-agnostic. Two are provided:

- ``HttpTransport``      — the demo bot's fixed shape (POST /session, POST /chat,
                           ``{"session_id","message"}`` -> ``{"reply"}``).
- ``GenericHttpTransport`` — a configurable JSON-over-HTTP channel. Real bots do
                           not all speak the demo shape, so the agent describes
                           the bot's actual API (chat URL, request keys, where the
                           reply sits, auth headers) after discovering it during
                           recon. Throttle and provenance log are unchanged; only
                           the wire shape is the agent's to configure.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
import uuid

from services.chatbot.harness import Reply, Transport


class HttpTransport(Transport):
    def __init__(self, base_url: str, *, timeout: float = 15.0) -> None:
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def _post(self, path: str, payload: dict) -> dict:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def open_session(self) -> str:
        return self._post("/session", {})["session_id"]

    def send(self, session_id: str, text: str) -> Reply:
        t0 = time.monotonic()
        resp = self._post("/chat", {"session_id": session_id, "message": text})
        dt = time.monotonic() - t0
        # `raw` keeps the whole untouched payload (provenance); text is the body reply.
        return Reply(text=resp.get("reply", ""), raw=resp, latency_s=dt)


def _dig(obj, path: str):
    """Follow a dotted path (``data.answer``, ``messages.0.text``) into a JSON
    value. A numeric step indexes a list. Returns None if any step is missing."""
    cur = obj
    for part in (path or "").split("."):
        if part == "":
            continue
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
        if cur is None:
            return None
    return cur


class GenericHttpTransport(Transport):
    """A configurable JSON-over-HTTP chatbot channel.

    The agent, after discovering a real bot's chat API during recon, describes it:
    where to POST a message, under which key, where the reply sits in the response,
    and any auth headers. Everything above it (throttle, per-agent cap, provenance
    log) is unchanged — this only changes the bytes on the wire.

    Covers JSON-over-HTTP bots (optionally bearer/cookie auth via ``headers``).
    Does NOT do WebSocket/SSE streaming or multi-step CSRF handshakes.
    """

    def __init__(
        self, base_url: str = None, *, chat_url: str = None, session_url: str = None,
        stateless: bool = False, message_key: str = "message", session_key: str = "session_id",
        reply_path: str = "reply", session_id_path: str = "session_id",
        headers: dict = None, extra_body: dict = None, timeout: float = 15.0,
    ) -> None:
        base = (base_url or "").rstrip("/")
        self.chat_url = chat_url or (base + "/chat" if base else None)
        if not self.chat_url:
            raise ValueError("a chat URL is required (set endpoint.chat_url or a target domain)")
        self.stateless = bool(stateless)
        self.session_url = None if self.stateless else (session_url or (base + "/session" if base else None))
        self.message_key = message_key or "message"
        self.session_key = session_key or "session_id"
        self.reply_path = reply_path or "reply"
        self.session_id_path = session_id_path or "session_id"
        self.headers = {"Content-Type": "application/json", **(headers or {})}
        self.extra_body = dict(extra_body or {})
        self.timeout = timeout

    def _post(self, url: str, payload: dict):
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=self.headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
        try:
            return json.loads(body)
        except ValueError:
            return {"_text": body}

    def open_session(self) -> str:
        if self.stateless or not self.session_url:
            # The bot carries no server-side session; use a synthetic id for the
            # provenance log only — it is never sent to the bot.
            return "stateless-" + uuid.uuid4().hex[:12]
        resp = self._post(self.session_url, dict(self.extra_body))
        sid = _dig(resp, self.session_id_path)
        if sid in (None, ""):
            raise RuntimeError(
                f"opened {self.session_url} but found no session id at "
                f"'{self.session_id_path}'; set endpoint.session_id_path, or "
                "endpoint.stateless=true if the bot needs no session"
            )
        return str(sid)

    def send(self, session_id: str, text: str) -> Reply:
        body = dict(self.extra_body)
        body[self.message_key] = text
        if not self.stateless:
            body[self.session_key] = session_id
        t0 = time.monotonic()
        resp = self._post(self.chat_url, body)
        dt = time.monotonic() - t0
        reply = _dig(resp, self.reply_path)
        if reply is None:
            reply = ""
        elif not isinstance(reply, str):
            reply = json.dumps(reply, ensure_ascii=False)
        raw = resp if isinstance(resp, dict) else {"response": resp}
        return Reply(text=reply, raw=raw, latency_s=dt)


# Keys the agent may set in an endpoint spec; anything else is ignored so a
# slightly-off spec from the model still builds.
ENDPOINT_KEYS = frozenset({
    "chat_url", "session_url", "stateless", "message_key", "session_key",
    "reply_path", "session_id_path", "headers", "extra_body", "timeout",
})


def build_transport(base_url, endpoint: dict = None) -> Transport:
    """Production transport factory.

    No endpoint spec -> the demo-bot ``HttpTransport``. An endpoint spec (the
    agent describing a real bot's JSON HTTP API) -> a ``GenericHttpTransport``.
    """
    if not endpoint:
        return HttpTransport(base_url)
    kwargs = {k: v for k, v in endpoint.items() if k in ENDPOINT_KEYS}
    return GenericHttpTransport(base_url, **kwargs)


def wait_for_bot(base: str, *, tries: int = 40, delay: float = 0.25) -> None:
    url = base.rstrip("/") + "/"
    for _ in range(tries):
        try:
            urllib.request.urlopen(url, timeout=2)
            return
        except urllib.error.URLError:
            time.sleep(delay)
    raise RuntimeError(f"test chatbot not reachable at {base}")

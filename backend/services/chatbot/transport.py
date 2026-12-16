"""HTTP transport for the local test chatbot.

This is the "per-target connector" the methodology talks about: the ONLY piece
that knows how to talk to a specific bot. Everything else in the harness is
target-agnostic. A real client bot = a new Transport subclass, nothing else.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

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


def wait_for_bot(base: str, *, tries: int = 40, delay: float = 0.25) -> None:
    url = base.rstrip("/") + "/"
    for _ in range(tries):
        try:
            urllib.request.urlopen(url, timeout=2)
            return
        except urllib.error.URLError:
            time.sleep(delay)
    raise RuntimeError(f"test chatbot not reachable at {base}")

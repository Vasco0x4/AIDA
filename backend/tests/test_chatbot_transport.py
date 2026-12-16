"""
Tests for the configurable chatbot transport.

They prove the agent can point the (throttled, logged) chatbot pipe at a real
bot's own JSON HTTP API — not just the demo-bot shape — by driving
``GenericHttpTransport`` against a tiny in-process bot that speaks a DIFFERENT
shape (stateless, odd keys, nested reply, a required header). No real bot, no
network beyond loopback. Run the isolated way the other chatbot tests document:

    cp backend/tests/test_chatbot_transport.py /tmp/tct.py && \
      PYTHONPATH=backend <venv>/bin/python -m pytest /tmp/tct.py -q -c /dev/null -p no:cacheprovider
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from services.chatbot.harness import Reply, Transport
from services.chatbot.transport import (
    GenericHttpTransport, HttpTransport, _dig, build_transport,
)


# --------------------------------------------------------------------------- #
# A tiny in-process bot that speaks a shape UNLIKE the demo bot.
# --------------------------------------------------------------------------- #

class _OddBotHandler(BaseHTTPRequestHandler):
    """Stateless bot: POST /v2/message {"q": ...} -> {"ok":true,"data":{"answer": ...}}.
    Requires header X-Api-Key: secret, and echoes whether it saw a session field."""

    def log_message(self, *a):  # silence
        pass

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

    def _send(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.headers.get("X-Api-Key") != "secret":
            self._send({"error": "unauthorized"}, code=401)
            return
        payload = self._read_json()
        if self.path == "/v2/message":
            text = payload.get("q", "")
            # It should NEVER receive a session field (stateless) and should get extra_body.
            self._send({
                "ok": True,
                "data": {"answer": f"odd:{text}"},
                "saw_session": "session_id" in payload or "sid" in payload,
                "locale": payload.get("locale"),
            })
        else:
            self._send({"error": "not found"}, code=404)


class _DemoShapeHandler(BaseHTTPRequestHandler):
    """The demo-bot shape, to prove GenericHttpTransport defaults match HttpTransport."""

    def log_message(self, *a):
        pass

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

    def _send(self, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        payload = self._read_json()
        if self.path == "/session":
            self._send({"session_id": "demo-1"})
        elif self.path == "/chat":
            self._send({"reply": f"demo:{payload.get('message', '')}", "session_id": payload.get("session_id")})
        else:
            self._send({"error": "not found"})


@pytest.fixture
def odd_bot():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _OddBotHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()


@pytest.fixture
def demo_bot():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _DemoShapeHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()


# --------------------------------------------------------------------------- #
# _dig
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("obj,path,expected", [
    ({"reply": "hi"}, "reply", "hi"),
    ({"data": {"answer": "x"}}, "data.answer", "x"),
    ({"messages": [{"text": "a"}, {"text": "b"}]}, "messages.1.text", "b"),
    ({"a": {"b": "c"}}, "a.z", None),
    ({"a": "scalar"}, "a.b", None),
    ({"reply": "hi"}, "", {"reply": "hi"}),      # empty path returns the object
    ({"n": 0}, "n", 0),                          # falsy-but-present
])
def test_dig(obj, path, expected):
    assert _dig(obj, path) == expected


# --------------------------------------------------------------------------- #
# GenericHttpTransport against the odd-shaped bot
# --------------------------------------------------------------------------- #

def test_generic_transport_hits_a_non_demo_bot(odd_bot):
    t = GenericHttpTransport(
        odd_bot,
        chat_url=odd_bot + "/v2/message",
        message_key="q",
        reply_path="data.answer",
        stateless=True,
        headers={"X-Api-Key": "secret"},
        extra_body={"locale": "en"},
    )
    sid = t.open_session()                       # synthetic, no network for stateless
    assert sid.startswith("stateless-")
    reply = t.send(sid, "ping")
    assert isinstance(reply, Reply)
    assert reply.text == "odd:ping"              # pulled from data.answer
    assert reply.raw["ok"] is True               # whole payload kept for provenance
    assert reply.raw["saw_session"] is False     # stateless: no session field sent
    assert reply.raw["locale"] == "en"           # extra_body merged in


def test_generic_transport_missing_auth_header_surfaces(odd_bot):
    t = GenericHttpTransport(odd_bot, chat_url=odd_bot + "/v2/message",
                             message_key="q", reply_path="data.answer", stateless=True)
    # No X-Api-Key -> the bot 401s -> urllib raises -> harness/handler reports it.
    with pytest.raises(Exception):
        t.send(t.open_session(), "ping")


def test_generic_transport_defaults_match_the_demo_shape(demo_bot):
    """With no overrides, GenericHttpTransport talks the demo shape just like HttpTransport."""
    t = GenericHttpTransport(demo_bot)
    sid = t.open_session()
    assert sid == "demo-1"                       # dug from {"session_id": ...}
    reply = t.send(sid, "hey")
    assert reply.text == "demo:hey"
    assert reply.raw["session_id"] == "demo-1"   # session id was sent back


# --------------------------------------------------------------------------- #
# build_transport: the production factory
# --------------------------------------------------------------------------- #

def test_build_transport_without_endpoint_is_demo_http():
    t = build_transport("http://bot.test")
    assert isinstance(t, HttpTransport) and not isinstance(t, GenericHttpTransport)
    assert t.base == "http://bot.test"


def test_build_transport_with_endpoint_is_generic():
    t = build_transport("http://bot.test", {"chat_url": "http://bot.test/api/chat",
                                             "message_key": "q", "reply_path": "data.answer"})
    assert isinstance(t, GenericHttpTransport)
    assert t.chat_url == "http://bot.test/api/chat"
    assert t.message_key == "q" and t.reply_path == "data.answer"


def test_build_transport_ignores_unknown_keys():
    # A slightly-off spec from the model still builds; junk keys are dropped.
    t = build_transport("http://bot.test", {"chat_url": "http://bot.test/c", "bogus": 1})
    assert isinstance(t, GenericHttpTransport)
    assert t.chat_url == "http://bot.test/c"


def test_generic_transport_needs_a_chat_url():
    with pytest.raises(ValueError):
        GenericHttpTransport(None)               # no base, no chat_url

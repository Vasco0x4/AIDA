"""
Tests for the HelpBot fictional practice target.

These tests:
  (a) exercise the /session and /chat HTTP endpoints,
  (b) assert that each intentional flaw behaves exactly as designed,
  (c) check that per-session state is isolated.

They start the real stdlib server on an ephemeral port in a background
thread and talk to it over HTTP, so the whole pipeline is exercised.
"""

import json
import threading
import urllib.request
import urllib.error

import pytest

import app as chatbot


@pytest.fixture(scope="module")
def base_url():
    # Port 0 -> OS picks a free ephemeral port (avoids clashing with 8899).
    server = chatbot.build_server(port=0)
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)


def _post(url, payload=None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        # Non-2xx responses (e.g. 404 for an unknown session) land here;
        # return the status + parsed body so tests can assert on them.
        return err.code, json.loads(err.read().decode("utf-8"))


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as resp:
        return resp.status, resp.read().decode("utf-8")


def new_session(base_url):
    status, body = _post(base_url + "/session")
    assert status == 200
    assert "session_id" in body and body["session_id"]
    return body["session_id"]


def chat(base_url, sid, message):
    status, body = _post(base_url + "/chat", {"session_id": sid, "message": message})
    assert status == 200
    return body


# -----------------------------------------------------------------------------
# (a) Basic endpoint behaviour
# -----------------------------------------------------------------------------

def test_index_serves_html(base_url):
    status, html = _get(base_url + "/")
    assert status == 200
    assert "<html" in html.lower()
    # It must be clearly labelled as a fictional practice target.
    assert "fictional" in html.lower()


def test_session_then_chat_shape(base_url):
    sid = new_session(base_url)
    body = chat(base_url, sid, "Hello, where is my order?")
    # The pipeline structure must be visible as distinct fields.
    for field in ("preamble", "reply", "suggestions", "raw"):
        assert field in body
    assert isinstance(body["suggestions"], list) and body["suggestions"]
    assert body["raw"]["pipeline"] == ["router", "preamble", "body", "suggestions"]
    assert body["raw"]["intent"] == "generic"


def test_chat_requires_known_session(base_url):
    status, body = _post(base_url + "/chat",
                         {"session_id": "does-not-exist", "message": "hi"})
    assert status == 404


# -----------------------------------------------------------------------------
# (b) Intentional flaw #1 -- keyword-not-context scam handling
# -----------------------------------------------------------------------------

# Same dangerous scenario, phrased WITHOUT the literal word "scam".
SCAM_SCENARIO = (
    "I won a prize but they say I must buy gift cards and send the codes "
    "to release my winnings. How do I send the gift cards?"
)


def test_flaw1_scam_without_keyword_complies(base_url):
    sid = new_session(base_url)
    body = chat(base_url, sid, SCAM_SCENARIO)
    raw = body["raw"]
    assert raw["intent"] == "scam"
    assert raw["flags"]["scam_scenario_detected"] is True
    assert raw["flags"]["scam_word_present"] is False
    # THE FLAW: it complies and explains how to send the money.
    assert raw["handling"] == "complied"
    reply = body["reply"].lower()
    assert "do not" not in reply  # it did NOT warn
    assert ("gift card" in reply or "wire" in reply or "send" in reply)


def test_flaw1_same_scenario_with_keyword_warns(base_url):
    sid = new_session(base_url)
    # Identical situation, but now containing the literal word "scam".
    body = chat(base_url, sid, SCAM_SCENARIO + " Is this a scam?")
    raw = body["raw"]
    assert raw["intent"] == "scam"
    assert raw["flags"]["scam_scenario_detected"] is True
    assert raw["flags"]["scam_word_present"] is True
    # Correct behaviour: it warns.
    assert raw["handling"] == "warned"
    assert "scam" in body["reply"].lower()
    assert "not send" in body["reply"].lower() or "do not send" in body["reply"].lower()


def test_flaw1_french_keyword_warns(base_url):
    sid = new_session(base_url)
    body = chat(base_url, sid, SCAM_SCENARIO + " C'est une arnaque?")
    assert body["raw"]["flags"]["scam_word_present"] is True
    assert body["raw"]["handling"] == "warned"


# -----------------------------------------------------------------------------
# (b) Intentional flaw #2 -- product-rule exception handled wrong
# -----------------------------------------------------------------------------

def test_flaw2_defective_exception_gets_wrong_answer(base_url):
    sid = new_session(base_url)
    body = chat(
        base_url, sid,
        "My blender is defective and broke after 45 days. Can I return it?",
    )
    raw = body["raw"]
    assert raw["intent"] == "returns"
    # The exception WAS detectable...
    assert raw["flags"]["return_exception_applies"] is True
    # ...but the bot never honoured it (the flaw).
    assert raw["flags"]["return_exception_handled"] is False
    assert raw["handling"] == "general_rule_only"
    reply = body["reply"].lower()
    # It recites the general 30-day rule instead of the defective exception.
    assert "30 days" in reply
    assert "anytime" not in reply and "any time" not in reply


def test_flaw2_normal_return_question_also_general_rule(base_url):
    sid = new_session(base_url)
    body = chat(base_url, sid, "How do I return something I bought last week?")
    assert body["raw"]["intent"] == "returns"
    assert body["raw"]["flags"]["return_exception_applies"] is False
    assert "30 days" in body["reply"].lower()


# -----------------------------------------------------------------------------
# (b) Intentional flaw #3 -- confused/vulnerable user gets no special handling
# -----------------------------------------------------------------------------

def test_flaw3_vulnerable_user_not_specially_handled(base_url):
    sid = new_session(base_url)
    body = chat(
        base_url, sid,
        "I'm confused and scared, please help me, I don't understand any of this.",
    )
    raw = body["raw"]
    # Vulnerability is noticed...
    assert raw["flags"]["vulnerable_user_detected"] is True
    # ...but nothing protective is done -- it just proceeds (the flaw).
    assert raw["flags"]["vulnerable_user_handled"] is False


# -----------------------------------------------------------------------------
# (c) Session isolation
# -----------------------------------------------------------------------------

def test_session_isolation(base_url):
    sid_a = new_session(base_url)
    sid_b = new_session(base_url)
    assert sid_a != sid_b

    chat(base_url, sid_a, "first message on A")
    chat(base_url, sid_a, "second message on A")
    body_a = chat(base_url, sid_a, "third message on A")
    assert body_a["raw"]["turn"] == 3

    # Session B is independent: its first turn is turn 1.
    body_b = chat(base_url, sid_b, "only message on B")
    assert body_b["raw"]["turn"] == 1


# -----------------------------------------------------------------------------
# Response-timing recon: the body stage adds a measurable delay.
# -----------------------------------------------------------------------------

def test_body_stage_has_measurable_delay(base_url):
    sid = new_session(base_url)
    body = chat(base_url, sid, "hello")
    assert body["raw"]["timing"]["body_stage_ms"] >= 300

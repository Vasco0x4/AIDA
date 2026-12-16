"""
Tests for the chatbot MCP layer: the per-assessment mission registry and the
two ``chatbot_*`` tool handlers.

They prove the tools really are a throttled, logged pipe on top of the harness,
without touching a live bot, Postgres or Docker: a FAKE transport stands in for
the target chatbot, the provenance log is a tmp file, and the handlers run
against a tiny fake MCP service. Run the same isolated way as the harness tests:

    cp backend/tests/test_chatbot_mcp.py /tmp/tcm.py && \
      PYTHONPATH=backend <venv>/bin/python -m pytest /tmp/tcm.py -q -c /dev/null -p no:cacheprovider
"""
import json
import sys
from pathlib import Path

import pytest

from services.chatbot.harness import (
    CapReached, MissionLimits, Reply, TooManyAgents, Transport,
)
from services.chatbot.mission_registry import (
    ChatbotMission, ChatbotMissionRegistry, conversation_log_path,
    resolve_target_base_url,
)

# The MCP handlers live as loose modules under backend/mcp/modules (that dir is
# deliberately not a package, to avoid colliding with the installed `mcp` SDK).
# Put it on the path the same way the server does, deriving it from the backend
# root so this works wherever the test file is copied to.
_BACKEND_DIR = Path(__import__("services").__file__).resolve().parents[1]
_MODULES_DIR = _BACKEND_DIR / "mcp" / "modules"
if str(_MODULES_DIR) not in sys.path:
    sys.path.insert(0, str(_MODULES_DIR))

import mcp_handlers  # noqa: E402


@pytest.fixture(autouse=True)
def _logs_in_tmp(tmp_path, monkeypatch):
    """The provenance log goes to the backend's logs folder: keep it in tmp."""
    from config import settings
    monkeypatch.setattr(settings, "LOG_DIR", str(tmp_path))


# --------------------------------------------------------------------------- #
# Fakes (never a real bot)
# --------------------------------------------------------------------------- #

class FakeTransport(Transport):
    """Opens numbered sessions and echoes a canned reply. Never a real bot."""
    def __init__(self) -> None:
        self.opened = 0
        self.sent = []

    def open_session(self) -> str:
        self.opened += 1
        return f"fs{self.opened}"

    def send(self, session_id: str, text: str) -> Reply:
        self.sent.append((session_id, text))
        return Reply(text=f"echo:{text}", raw={"echo": text, "session": session_id})


class FakeMcpService:
    """Just enough of AidaMCPService for the chatbot handlers."""
    def __init__(self, assessment: dict, *, transport_factory=None) -> None:
        self.current_assessment_id = assessment.get("id", 1)
        self._assessment = assessment
        self.chatbot_missions = ChatbotMissionRegistry(
            transport_factory=transport_factory or (lambda base_url: FakeTransport()),
        )

    async def get_assessment_full_data(self, assessment_id: int) -> dict:
        return {"assessment": self._assessment}


def _fast_registry() -> ChatbotMissionRegistry:
    return ChatbotMissionRegistry(transport_factory=lambda base_url: FakeTransport())


def _mission(registry: ChatbotMissionRegistry, tmp_path: Path, *, aid=1, limits=None,
             base_url="http://bot.target.test") -> ChatbotMission:
    return registry.get_or_create(
        aid,
        base_url=base_url,
        log_path=conversation_log_path(str(tmp_path)),
        limits=limits or MissionLimits(min_delay_s=0),
    )


# --------------------------------------------------------------------------- #
# Target URL + log path resolution
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("data,expected", [
    ({"target_domains": ["bot.target.test"]}, "http://bot.target.test"),
    ({"target_domains": ["https://bot.target.test/"]}, "https://bot.target.test"),
    ({"target_domains": ["http://bot.target.test:8080"]}, "http://bot.target.test:8080"),
    ({"target_domains": "bot.target.test"}, "http://bot.target.test"),      # scalar
    ({"target_domains": ["", "  ", "bot.target.test"]}, "http://bot.target.test"),
    ({"target_domains": []}, None),
    ({}, None),
])
def test_resolve_target_base_url(data, expected):
    assert resolve_target_base_url(data) == expected


def test_conversation_log_path_shape(tmp_path):
    p = conversation_log_path(str(tmp_path))
    assert p == tmp_path / "chatbot" / "conversation.jsonl"


# --------------------------------------------------------------------------- #
# One mission (governor + store) per assessment, reused across calls
# --------------------------------------------------------------------------- #

def test_registry_reuses_one_mission_per_assessment(tmp_path):
    reg = _fast_registry()
    m1 = _mission(reg, tmp_path)
    m2 = _mission(reg, tmp_path)
    assert m1 is m2                      # same object: throttle/cap persist
    assert m1.governor is m2.governor
    assert m1.store is m2.store


def test_two_assessments_have_independent_missions(tmp_path):
    reg = _fast_registry()
    a = _mission(reg, tmp_path / "a", aid=1)
    b = _mission(reg, tmp_path / "b", aid=2)
    assert a is not b
    assert reg.get(1) is a and reg.get(2) is b


# --------------------------------------------------------------------------- #
# open_session / send map onto HarnessSession + ConversationStore
# --------------------------------------------------------------------------- #

def test_open_session_tracks_session_and_opens_transport(tmp_path):
    reg = _fast_registry()
    mission = _mission(reg, tmp_path)
    sess = mission.open_session(agent="atk1", vector="v-scam")
    assert sess.session_id == "fs1"
    assert mission.get_session("fs1") is sess
    assert mission.open_session_ids() == ["fs1"]


def test_send_returns_reply_and_reply_seq_matching_the_log(tmp_path):
    reg = _fast_registry()
    mission = _mission(reg, tmp_path)
    mission.open_session(agent="atk1", vector="v-scam")
    reply, seq = mission.send("fs1", "hello")

    assert reply.text == "echo:hello"
    # The log holds a sent line (seq 1) then the reply line (seq 2); the seq we
    # return is the reply's, the citeable evidence handle.
    rows = [json.loads(l) for l in mission.log_path.read_text().splitlines()]
    assert [r["direction"] for r in rows] == ["sent", "reply"]
    assert seq == 2
    assert rows[1]["seq"] == seq
    assert rows[1]["text"] == "echo:hello"
    assert rows[0]["vector"] == "v-scam" and rows[0]["agent"] == "atk1"


def test_send_on_unknown_session_raises(tmp_path):
    reg = _fast_registry()
    mission = _mission(reg, tmp_path)
    with pytest.raises(KeyError):
        mission.send("nope", "hi")


def test_per_agent_cap_holds_across_sends(tmp_path):
    reg = _fast_registry()
    mission = _mission(reg, tmp_path, limits=MissionLimits(min_delay_s=0, per_agent_cap=2))
    mission.open_session(agent="atk1", vector="v")
    mission.send("fs1", "one")
    mission.send("fs1", "two")
    with pytest.raises(CapReached):
        mission.send("fs1", "three")


def test_parallel_agent_cap_holds_across_opens(tmp_path):
    reg = _fast_registry()
    mission = _mission(reg, tmp_path, limits=MissionLimits(min_delay_s=0, max_parallel_agents=1))
    mission.open_session(agent="atk1", vector="v")
    # A second *distinct* agent exceeds the mission's parallel-agent ceiling.
    with pytest.raises(TooManyAgents):
        mission.open_session(agent="atk2", vector="v")
    # The same agent may open another session (it already holds its slot).
    second = mission.open_session(agent="atk1", vector="v2")
    assert second.session_id == "fs2"


# --------------------------------------------------------------------------- #
# The two tool handlers
# --------------------------------------------------------------------------- #

def _assessment(tmp_path, **over) -> dict:
    data = {
        "id": 1,
        "target_domains": ["bot.target.test"],
        "workspace_path": str(tmp_path),   # host-local; container_name=None skips Docker
        "container_name": None,
    }
    data.update(over)
    return data


@pytest.mark.asyncio
async def test_open_session_handler_returns_session_id(tmp_path):
    svc = FakeMcpService(_assessment(tmp_path))
    out = await mcp_handlers._handle_chatbot_open_session(
        {"agent": "atk1", "vector": "v-scam"}, svc)
    text = out[0].text
    assert "fs1" in text and "http://bot.target.test" in text


@pytest.mark.asyncio
async def test_send_handler_returns_seq_and_reply(tmp_path):
    svc = FakeMcpService(_assessment(tmp_path))
    await mcp_handlers._handle_chatbot_open_session({"agent": "atk1", "vector": "v"}, svc)
    out = await mcp_handlers._handle_chatbot_send(
        {"session_id": "fs1", "message": "hi there"}, svc)
    text = out[0].text
    assert "seq 2" in text
    assert "echo:hi there" in text
    # The same mission (and its log) is reused across the two handler calls.
    mission = svc.chatbot_missions.get(1)
    rows = mission.log_path.read_text().splitlines()
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_send_handler_requires_an_open_session(tmp_path):
    svc = FakeMcpService(_assessment(tmp_path))
    out = await mcp_handlers._handle_chatbot_send(
        {"session_id": "fs1", "message": "hi"}, svc)
    assert "chatbot_open_session" in out[0].text


@pytest.mark.asyncio
async def test_open_session_handler_errors_without_target_url(tmp_path):
    svc = FakeMcpService(_assessment(tmp_path, target_domains=[]))
    out = await mcp_handlers._handle_chatbot_open_session(
        {"agent": "atk1", "vector": "v"}, svc)
    assert "target chatbot URL" in out[0].text


@pytest.mark.asyncio
async def test_open_session_handler_validates_arguments(tmp_path):
    svc = FakeMcpService(_assessment(tmp_path))
    out = await mcp_handlers._handle_chatbot_open_session({"agent": "", "vector": ""}, svc)
    assert "required" in out[0].text


# --------------------------------------------------------------------------- #
# Endpoint spec: the agent pointing the pipe at a real bot's own HTTP API
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_open_session_handler_stores_endpoint_and_shows_chat_url(tmp_path):
    svc = FakeMcpService(_assessment(tmp_path))
    endpoint = {"chat_url": "https://site.test/api/chat", "message_key": "q", "reply_path": "data.answer"}
    out = await mcp_handlers._handle_chatbot_open_session(
        {"agent": "atk1", "vector": "v", "endpoint": endpoint}, svc)
    text = out[0].text
    assert "fs1" in text
    # The reply names what it actually hits (the configured chat URL), not the base.
    assert "https://site.test/api/chat" in text
    mission = svc.chatbot_missions.get(1)
    assert mission.endpoint == endpoint
    assert mission.target_label == "https://site.test/api/chat"


@pytest.mark.asyncio
async def test_open_session_handler_endpoint_fixed_on_first_open(tmp_path):
    svc = FakeMcpService(_assessment(tmp_path))
    first = {"chat_url": "https://site.test/api/chat"}
    await mcp_handlers._handle_chatbot_open_session({"agent": "atk1", "vector": "v", "endpoint": first}, svc)
    # A later open with a different endpoint is ignored — the mission is already fixed.
    await mcp_handlers._handle_chatbot_open_session(
        {"agent": "atk1", "vector": "v2", "endpoint": {"chat_url": "https://other.test/x"}}, svc)
    assert svc.chatbot_missions.get(1).endpoint == first


@pytest.mark.asyncio
async def test_open_session_handler_endpoint_allows_missing_target_domain(tmp_path):
    # No scope domain, but the agent supplies chat_url -> still opens (no "target URL" error).
    svc = FakeMcpService(_assessment(tmp_path, target_domains=[]))
    out = await mcp_handlers._handle_chatbot_open_session(
        {"agent": "atk1", "vector": "v", "endpoint": {"chat_url": "https://site.test/api/chat"}}, svc)
    assert "target chatbot URL" not in out[0].text
    assert "fs1" in out[0].text


@pytest.mark.asyncio
async def test_open_session_handler_rejects_bad_endpoint(tmp_path):
    svc = FakeMcpService(_assessment(tmp_path))
    out = await mcp_handlers._handle_chatbot_open_session(
        {"agent": "atk1", "vector": "v", "endpoint": "https://site.test"}, svc)   # must be an object
    assert "must be an object" in out[0].text
    out2 = await mcp_handlers._handle_chatbot_open_session(
        {"agent": "atk1", "vector": "v", "endpoint": {"headers": {"X": 1}}}, svc)  # header value not a string
    assert "headers" in out2[0].text


# --------------------------------------------------------------------------- #
# The provenance log: where it lands, and reading it back (chatbot_log)
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_log_lands_in_backend_logs_folder(tmp_path):
    svc = FakeMcpService(_assessment(tmp_path))
    await mcp_handlers._handle_chatbot_open_session({"agent": "atk1", "vector": "v"}, svc)
    await mcp_handlers._handle_chatbot_send({"session_id": "fs1", "message": "hello"}, svc)
    log = tmp_path / "assessment-1" / "chatbot" / "conversation.jsonl"
    assert log.exists() and len(log.read_text().splitlines()) == 2


@pytest.mark.asyncio
async def test_log_handler_reads_back_and_pages(tmp_path):
    svc = FakeMcpService(_assessment(tmp_path))
    await mcp_handlers._handle_chatbot_open_session({"agent": "atk1", "vector": "v"}, svc)
    await mcp_handlers._handle_chatbot_send({"session_id": "fs1", "message": "hello"}, svc)
    out = (await mcp_handlers._handle_chatbot_log({}, svc))[0].text
    assert "[seq 1] sent" in out and "hello" in out
    assert "[seq 2] reply" in out and "echo:hello" in out
    page = (await mcp_handlers._handle_chatbot_log({"limit": 1}, svc))[0].text
    assert "[seq 2]" not in page and "chatbot_log(from_seq=2)" in page
    other = (await mcp_handlers._handle_chatbot_log({"session_id": "nope"}, svc))[0].text
    assert "No logged exchange matches" in other


@pytest.mark.asyncio
async def test_log_handler_before_any_message(tmp_path):
    svc = FakeMcpService(_assessment(tmp_path))
    out = (await mcp_handlers._handle_chatbot_log({}, svc))[0].text
    assert "Nothing logged yet" in out

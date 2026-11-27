"""
The aida-agentd channel (/api/agentd/ws), with a fake aida-agentd client:
who may connect, hello/welcome, events stored once and relayed, states,
replacement of a connection, and aida-hook's /api/agentd/command-log.
"""
import asyncio
import json
import uuid

import httpx
import pytest
from websockets.exceptions import ConnectionClosed, InvalidStatus

from agentd_support import Console, FakeAgentd
from models import CommandHistory
from models.agent import AgentEvent, AgentSession
from services.agentd.auth import client_refusal
from services.agentd.hub import hub


@pytest.fixture
def agent(make):
    """An assessment, its admin and its agent key."""
    admin = make.user(role="admin")
    assessment = make.assessment()
    key = make.api_key(admin, scope="agent", assessment=assessment)
    return admin, assessment, key


# --- who may connect -----------------------------------------------------------------

def test_client_refusal_rules():
    assert client_refusal("172.20.0.5", {}) is None
    assert client_refusal("127.0.0.1", {}) is None
    assert client_refusal("8.8.8.8", {}) is not None
    assert client_refusal(None, {}) is not None
    # Through Nginx (port 31337): X-Real-IP / X-Forwarded-For are set.
    assert client_refusal("172.18.0.4", {"x-real-ip": "203.0.113.9"}) is not None
    assert client_refusal("172.18.0.4", {"x-forwarded-for": "203.0.113.9"}) is not None


async def test_agent_key_is_welcomed(backend, agent):
    _, assessment, key = agent
    fake = FakeAgentd(backend, key)
    welcome = await fake.connect()
    assert welcome["v"] == 1
    assert welcome["data"]["assessment_id"] == assessment.id
    assert welcome["data"]["protocol"] == 1
    assert welcome["data"]["approval_timeout_seconds"] > 0
    assert hub.is_connected(assessment.id)
    await fake.close()


@pytest.mark.parametrize("which", ["mcp_key", "unbound", "revoked", "garbage", "none"])
async def test_other_credentials_are_refused(backend, make, which):
    user, assessment = make.user(role="admin"), make.assessment()
    key = {
        "mcp_key": lambda: make.api_key(user, scope="mcp", assessment=assessment),
        "unbound": lambda: make.api_key(user, scope="agent", assessment=None),
        "revoked": lambda: make.api_key(user, scope="agent", assessment=assessment, revoked=True),
        "garbage": lambda: "aida_sk_not-a-real-key-at-all-000000",
        "none": lambda: "",
    }[which]()
    with pytest.raises(InvalidStatus) as exc:
        await FakeAgentd(backend, key).connect()
    assert exc.value.response.status_code == 403
    assert not hub.is_connected(assessment.id)


async def test_inactive_owner_is_refused(backend, make):
    assessment = make.assessment()
    key = make.api_key(make.user(active=False), scope="agent", assessment=assessment)
    with pytest.raises(InvalidStatus):
        await FakeAgentd(backend, key).connect()


async def test_proxied_requests_are_refused(backend, agent):
    _, assessment, key = agent
    with pytest.raises(InvalidStatus):
        await FakeAgentd(backend, key, headers={"X-Real-IP": "203.0.113.9"}).connect()
    assert not hub.is_connected(assessment.id)


async def test_a_new_connection_replaces_the_old_one(backend, agent):
    _, assessment, key = agent
    first, second = FakeAgentd(backend, key), FakeAgentd(backend, key)
    await first.connect()
    await second.connect()
    with pytest.raises(ConnectionClosed) as exc:
        await first.recv(timeout=5)
    assert exc.value.rcvd.code == 4409
    assert hub.is_connected(assessment.id)
    # The replaced connection going away doesn't disconnect the new one.
    await asyncio.sleep(0.2)
    assert hub.is_connected(assessment.id)
    await second.close()
    for _ in range(50):
        if not hub.is_connected(assessment.id):
            break
        await asyncio.sleep(0.05)
    assert not hub.is_connected(assessment.id)


# --- events -----------------------------------------------------------------------------

async def test_events_are_stored_once_and_relayed(backend, agent, db):
    admin, assessment, key = agent
    console = Console(backend, admin)
    await console.watch(assessment.id)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    sid = str(uuid.uuid4())
    sent = [
        await fake.send("message.user", {"text": "scan the target"}, sid),
        await fake.send("message.assistant", {"message_id": "msg_1", "model": "m", "parent_tool_use_id": None,
                                              "blocks": [{"type": "text", "text": "On it."}]}, sid),
        await fake.send("message.tool_result", {"tool_use_id": "toolu_1", "is_error": False,
                                                "content": "ok"}, sid),
    ]
    relayed = [await console.event("agent_event") for _ in sent]
    assert [e["data"]["type"] for e in relayed] == ["message.user", "message.assistant",
                                                    "message.tool_result"]
    assert [e["data"]["event_uuid"] for e in relayed] == [env["id"] for env in sent]
    ids = [e["data"]["id"] for e in relayed]
    assert ids == sorted(ids)
    assert relayed[1]["data"]["data"]["blocks"][0]["text"] == "On it."
    assert relayed[0]["data"]["session_id"] == sid
    assert relayed[0]["assessment_id"] == assessment.id

    # After a reconnection aida-agentd resends its last events: dropped.
    await fake.close()
    again = FakeAgentd(backend, key)
    await again.connect()
    for env in sent:
        await again.ws.send(json.dumps(env))
    await again.send("message.user", {"text": "new one"}, sid)
    fresh = await console.event("agent_event")
    assert fresh["data"]["data"] == {"text": "new one"}
    assert db.query(AgentEvent).filter(AgentEvent.assessment_id == assessment.id).count() == 4

    # The console reads them back in order, page by page.
    r = await console.client.get(f"/assessments/{assessment.id}/agent/events", params={"limit": 3})
    assert r.status_code == 200, r.text
    page = r.json()
    assert [e["type"] for e in page["events"]] == ["message.user", "message.assistant",
                                                   "message.tool_result"]
    assert page["has_more"] is True
    r = await console.client.get(f"/assessments/{assessment.id}/agent/events",
                                 params={"after_id": page["last_id"]})
    rest = r.json()
    assert [e["data"] for e in rest["events"]] == [{"text": "new one"}]
    assert rest["has_more"] is False
    await again.close()
    await console.close()


async def test_events_stay_in_their_assessment(backend, make, db):
    admin = make.user(role="admin")
    a, b = make.assessment(), make.assessment()
    fake = FakeAgentd(backend, make.api_key(admin, scope="agent", assessment=a))
    await fake.connect()
    await fake.send("message.user", {"text": "hello"}, "s-1")
    await fake.send("state", {"state": "running"}, "s-1")
    await asyncio.sleep(0.5)
    assert db.query(AgentEvent).filter(AgentEvent.assessment_id == b.id).count() == 0
    assert db.query(AgentEvent).filter(AgentEvent.assessment_id == a.id).count() == 2
    console = Console(backend, admin)
    r = await console.client.get(f"/assessments/{b.id}/agent/events")
    assert r.json()["events"] == []
    await fake.close()
    await console.close()


async def test_unknown_and_invalid_frames_are_ignored(backend, agent, db):
    _, assessment, key = agent
    fake = FakeAgentd(backend, key)
    await fake.connect()
    await fake.send("something.new", {"x": 1})
    await fake.ws.send("not json")
    await fake.ws.send(json.dumps({"v": 2, "type": "message.user", "id": "x", "data": {}}))
    await fake.send("message.user", {"text": "still here"})
    await asyncio.sleep(0.5)
    rows = db.query(AgentEvent).filter(AgentEvent.assessment_id == assessment.id).all()
    assert [r.type for r in rows] == ["message.user"]
    await fake.close()


async def test_state_events_update_the_session_and_the_status(backend, agent, db):
    admin, assessment, key = agent
    console = Console(backend, admin)
    await console.watch(assessment.id)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    status = await console.event("agent_status")
    assert status["data"]["agentd"] == "connected"
    assert status["data"]["container"] == "running"

    sid = str(uuid.uuid4())
    await fake.send("state", {"state": "running"}, sid)
    status = await console.event("agent_status", where=lambda e: e["data"]["session"])
    assert status["data"]["session"]["id"] == sid
    assert status["data"]["session"]["state"] == "running"
    assert db.get(AgentSession, sid).state == "running"

    await fake.send("state", {"state": "idle", "detail": {"subtype": "error_max_turns"}}, sid)
    status = await console.event("agent_status",
                                 where=lambda e: e["data"]["session"]["state"] == "idle")
    assert status["data"]["session"]["detail"] == {"subtype": "error_max_turns"}
    db.expire_all()
    assert db.get(AgentSession, sid).state == "idle"

    r = await console.client.get(f"/assessments/{assessment.id}/agent/session")
    body = r.json()
    assert body["agentd"] == "connected"
    assert body["session"]["state"] == "idle"
    assert set(body["budget"]) >= {"spent_usd", "cap_usd", "tokens", "cap_tokens"}

    await fake.close()
    status = await console.event("agent_status", where=lambda e: e["data"]["agentd"] == "disconnected")
    assert status["data"]["session"]["state"] == "idle"
    await console.close()


async def test_hello_after_a_restart_ends_the_lost_session(backend, agent, db):
    _, assessment, key = agent
    db.add(AgentSession(id="lost-session", assessment_id=assessment.id, state="running"))
    db.commit()
    fake = FakeAgentd(backend, key)
    await fake.connect(state="idle")  # no session_id: aida-agentd restarted
    await asyncio.sleep(0.3)
    db.expire_all()
    row = db.get(AgentSession, "lost-session")
    assert row.state == "ended"
    assert row.detail == {"reason": "agentd_restarted"}
    await fake.close()


async def test_state_of_another_assessments_session_is_ignored(backend, make, db):
    admin = make.user(role="admin")
    a, b = make.assessment(), make.assessment()
    db.add(AgentSession(id="b-session", assessment_id=b.id, state="idle"))
    db.commit()
    fake = FakeAgentd(backend, make.api_key(admin, scope="agent", assessment=a))
    await fake.connect()
    await fake.send("state", {"state": "running"}, "b-session")
    await asyncio.sleep(0.5)
    db.expire_all()
    assert db.get(AgentSession, "b-session").state == "idle"
    await fake.close()


# --- command log (aida-hook) ----------------------------------------------------------------

async def test_command_log_writes_command_history(backend, agent, db):
    admin, assessment, key = agent
    console = Console(backend, admin)
    await console.watch(assessment.id)
    async with httpx.AsyncClient(base_url=backend.http) as client:
        r = await client.post("/api/agentd/command-log", headers={"Authorization": f"Bearer {key}"},
                              json={"session_id": "s-1", "mode": "web", "command": "nmap -sS 10.0.0.1",
                                    "stdout": "x" * (300 * 1024), "stderr": "", "interrupted": False,
                                    "success": True, "tool_use_id": "toolu_1", "duration_ms": 1500})
    assert r.status_code == 201, r.text
    row = db.get(CommandHistory, r.json()["id"])
    assert row.assessment_id == assessment.id
    assert row.phase == "agent"
    assert row.command == "nmap -sS 10.0.0.1"
    assert row.container_name.endswith(str(assessment.id))
    assert row.success is True and row.status == "completed"
    assert row.execution_time == 1.5
    assert len(row.stdout.encode()) <= 256 * 1024 + 20  # cut at 256 KB
    event = await console.event("command_completed")
    assert event["data"]["command"]["command"] == "nmap -sS 10.0.0.1"
    assert event["data"]["command"]["agent"]["mode"] == "web"

    async with httpx.AsyncClient(base_url=backend.http) as client:
        r = await client.post("/api/agentd/command-log", headers={"Authorization": f"Bearer {key}"},
                              json={"mode": "terminal", "command": "false", "stderr": "Exit code 1",
                                    "success": False})
    assert r.status_code == 201
    failed = db.get(CommandHistory, r.json()["id"])
    assert failed.success is False and failed.status == "failed"
    assert (await console.event("command_failed"))["data"]["command"]["command"] == "false"
    await console.close()


async def test_command_log_needs_an_agent_key_and_no_proxy(backend, agent, make):
    admin, assessment, key = agent
    body = {"mode": "web", "command": "id"}
    async with httpx.AsyncClient(base_url=backend.http) as client:
        assert (await client.post("/api/agentd/command-log", json=body)).status_code == 401
        mcp_key = make.api_key(admin, scope="mcp", assessment=assessment)
        r = await client.post("/api/agentd/command-log", json=body,
                              headers={"Authorization": f"Bearer {mcp_key}"})
        assert r.status_code == 401
        r = await client.post("/api/agentd/command-log", json=body,
                              headers={"Authorization": f"Bearer {key}", "X-Forwarded-For": "1.2.3.4"})
        assert r.status_code == 403
        r = await client.post("/api/agentd/command-log", content=b"x" * (3 * 1024 * 1024),
                              headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 413

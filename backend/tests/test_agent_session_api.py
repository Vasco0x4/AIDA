"""
The agent console's session routes (/api/assessments/{id}/agent/...) and the
terminal hand-over, with a fake aida-agentd and a fake container provider.
"""
import asyncio

import pytest

from agentd_support import Console, FakeAgentd
from config import settings as app_settings
from database import SessionLocal
from models.agent import AgentSession
from models.llm import LlmAssessmentPolicy
from services.llm.policy import find_active_token, get_settings


@pytest.fixture
def setup(make):
    admin = make.user(role="admin")
    assessment = make.assessment(name="Client Alpha")
    key = make.api_key(admin, scope="agent", assessment=assessment)
    make.llm_provider(kind="custom", agent_model="claude-sonnet-5-5", retest_model="claude-haiku-5-5")
    return admin, assessment, key


@pytest.fixture
def quick_connect(monkeypatch):
    monkeypatch.setattr(app_settings, "AGENTD_CONNECT_TIMEOUT", 1.0)


def token_active(token: str) -> bool:
    with SessionLocal() as db:
        return find_active_token(db, token) is not None


def cap(db, sessions: int) -> None:
    """Settings > AI: how many sessions of an assessment may run at once."""
    get_settings(db).max_sessions = sessions
    db.commit()


def url(assessment, path="session"):
    return f"/assessments/{assessment.id}/agent/{path}"


async def start(console, assessment, **body):
    return await console.client.post(url(assessment), json={"prompt": "Recon the scope", **body})


# --- refusals --------------------------------------------------------------------------

async def test_errors_carry_the_contract_codes(backend, setup, make, quick_connect):
    admin, assessment, key = setup
    console = Console(backend, admin)

    r = await start(console, assessment, model="gpt-5")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_model"

    r = await start(console, assessment)  # no aida-agentd connected
    assert r.status_code == 504 and r.json()["detail"]["code"] == "agentd_unreachable"

    backend.containers.fail = "runner down"
    r = await start(console, assessment)
    assert r.status_code == 503
    assert r.json()["detail"] == {"code": "container_unavailable", "message": "runner down"}
    backend.containers.fail = None

    r = await start(console, assessment, budget_usd=0)
    assert r.status_code == 402 and r.json()["detail"]["code"] == "budget_reached"

    r = await console.client.post(url(assessment, "session/message"), json={"text": "hi"})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "no_session"
    await console.close()


async def test_llm_must_be_configured(backend, make):
    admin, assessment = make.user(role="admin"), make.assessment()
    console = Console(backend, admin)
    r = await start(console, assessment)
    assert r.status_code == 503 and r.json()["detail"]["code"] == "llm_not_configured"
    await console.close()


async def test_admin_only(backend, setup, make):
    _, assessment, _ = setup
    console = Console(backend, make.user(role="user"))
    assert (await console.client.get(url(assessment))).status_code == 403
    await console.close()


# --- a session ----------------------------------------------------------------------------

async def test_start_sends_the_session_to_agentd(backend, setup, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    fake = FakeAgentd(backend, key)
    await fake.connect()

    r = await start(console, assessment, model="claude-sonnet-5-5", approval_mode="ask_all",
                    budget_usd=5, max_turns=40)
    assert r.status_code == 200, r.text
    status = r.json()
    assert status["agentd"] == "connected" and status["container"] == "running"
    assert status["session"]["state"] == "starting"
    assert status["budget"]["cap_usd"] == 5.0
    assert backend.containers.ensured == 1

    msg = await fake.recv("session.start")
    data = msg["data"]
    sid = status["session"]["id"]
    assert msg["session_id"] == sid == data["session_id"]
    assert data["resume"] is False
    assert data["prompt"] == "Recon the scope"
    assert data["model"] == "claude-sonnet-5-5"
    assert data["approval_mode"] == "ask_all"
    assert data["max_turns"] == 40
    assert "## **Assessment Loaded**" in data["system_prompt"]
    assert "Client Alpha" in data["system_prompt"]
    env = data["env"]
    assert token_active(env["ANTHROPIC_AUTH_TOKEN"])
    assert env["ANTHROPIC_API_KEY"] == ""
    assert env["ANTHROPIC_BASE_URL"].endswith("/llm")
    for slot in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                 "ANTHROPIC_DEFAULT_FABLE_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL"):
        assert env[slot] == "claude-sonnet-5-5"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "claude-haiku-5-5"
    assert env["CLAUDE_CODE_ATTRIBUTION_HEADER"] == "0"  # not Anthropic

    row = db.get(AgentSession, sid)
    assert (row.state, row.model, row.approval_mode, row.max_turns) == \
        ("starting", "claude-sonnet-5-5", "ask_all", 40)
    assert db.get(LlmAssessmentPolicy, assessment.id).budget_usd == 5

    # While it runs, a new session past Settings > AI's max_sessions is refused,
    # and so is resuming the running one.
    await fake.send("state", {"state": "running"}, sid)
    await asyncio.sleep(0.3)
    cap(db, 1)
    r = await start(console, assessment)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "too_many_sessions"
    assert [s["id"] for s in r.json()["detail"]["active"]] == [sid]
    assert r.json()["detail"]["max_sessions"] == 1
    r = await start(console, assessment, resume=True, session_id=sid)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "session_busy"

    # A message during the run goes to the live session.
    r = await console.client.post(url(assessment, "session/message"), json={"text": "also port 8443"})
    assert r.status_code == 200
    msg = await fake.recv("session.message")
    assert msg["data"] == {"text": "also port 8443"} and msg["session_id"] == sid

    # Stopping revokes the session's token.
    r = await console.client.delete(url(assessment))
    assert r.status_code == 200
    assert (await fake.recv("session.stop"))["session_id"] == sid
    assert not token_active(env["ANTHROPIC_AUTH_TOKEN"])
    assert r.json()["session"]["state"] == "ended"
    await fake.close()
    await console.close()


async def test_message_resumes_a_session_without_process(backend, setup, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    first = (await start(console, assessment)).json()["session"]["id"]
    old_env = (await fake.recv("session.start"))["data"]["env"]
    await fake.send("state", {"state": "ended", "detail": {"reason": "stopped"}}, first)
    await asyncio.sleep(0.3)

    r = await console.client.post(url(assessment, "session/message"), json={"text": "continue"})
    assert r.status_code == 200, r.text
    msg = await fake.recv("session.start")
    assert msg["data"]["session_id"] == first
    assert msg["data"]["resume"] is True
    assert msg["data"]["prompt"] == "continue"
    # A new token per (re)start, the previous one revoked.
    assert token_active(msg["data"]["env"]["ANTHROPIC_AUTH_TOKEN"])
    assert not token_active(old_env["ANTHROPIC_AUTH_TOKEN"])
    await fake.close()
    await console.close()


async def test_resume_and_a_new_session(backend, setup, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    first = (await start(console, assessment, approval_mode="ask_all")).json()["session"]["id"]
    await fake.recv("session.start")
    await fake.send("state", {"state": "idle"}, first)
    await asyncio.sleep(0.3)

    r = await start(console, assessment, resume=True, prompt="go on")
    assert r.status_code == 200, r.text
    msg = await fake.recv("session.start")
    assert (msg["data"]["session_id"], msg["data"]["resume"]) == (first, True)
    assert msg["data"]["approval_mode"] == "ask_all"  # kept from the session
    await fake.send("state", {"state": "idle"}, first)
    await asyncio.sleep(0.3)

    second = (await start(console, assessment)).json()["session"]["id"]
    assert second != first
    msg = await fake.recv("session.start")
    assert (msg["data"]["session_id"], msg["data"]["resume"]) == (second, False)
    # The first session is left as it was: sessions live side by side.
    db.expire_all()
    assert db.get(AgentSession, first).state == "idle"
    await fake.close()
    await console.close()


async def test_patch_changes_model_and_approval_mode(backend, setup, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    sid = (await start(console, assessment)).json()["session"]["id"]
    await fake.recv("session.start")

    r = await console.client.patch(url(assessment), json={"model": "not-allowed"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_model"
    r = await console.client.patch(url(assessment), json={"model": "claude-haiku-5-5",
                                                          "approval_mode": "ask_all"})
    assert r.status_code == 200, r.text
    assert (await fake.recv("session.set_model"))["data"] == {"model": "claude-haiku-5-5"}
    assert (await fake.recv("session.set_approval_mode"))["data"] == {"approval_mode": "ask_all"}
    db.expire_all()
    row = db.get(AgentSession, sid)
    assert (row.model, row.approval_mode) == ("claude-haiku-5-5", "ask_all")
    assert r.json()["session"]["approval_mode"] == "ask_all"
    await fake.close()
    await console.close()


# --- terminal --------------------------------------------------------------------------------

async def test_terminal_takes_and_gives_back_the_session(backend, setup, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    sid = (await start(console, assessment)).json()["session"]["id"]
    web_env = (await fake.recv("session.start"))["data"]["env"]
    await fake.send("state", {"state": "idle"}, sid)
    await asyncio.sleep(0.3)

    take = asyncio.ensure_future(console.client.post(url(assessment, "session/terminal")))
    handoff = await fake.recv("terminal.handoff")
    assert handoff["session_id"] == sid
    assert "## **Assessment Loaded**" in handoff["data"]["system_prompt"]
    await fake.send("state", {"state": "held_by_terminal"}, sid)
    r = await take
    assert r.status_code == 200, r.text
    held = r.json()
    assert (held["session_id"], held["resume"]) == (sid, True)
    assert token_active(held["env"]["ANTHROPIC_AUTH_TOKEN"])
    assert not token_active(web_env["ANTHROPIC_AUTH_TOKEN"])
    assert held["env"]["ANTHROPIC_MODEL"] == "claude-sonnet-5-5"
    assert "Assessment Loaded" in held["system_prompt"]

    status = (await console.client.get(url(assessment))).json()
    assert status["session"]["state"] == "held_by_terminal"
    cap(db, 1)  # the session the terminal holds counts as running
    r = await start(console, assessment)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "too_many_sessions"
    r = await console.client.post(url(assessment, "session/message"), json={"text": "x"})
    assert r.status_code == 409
    r = await console.client.delete(url(assessment))
    assert r.status_code == 409

    r = await console.client.delete(url(assessment, "session/terminal"))
    assert r.status_code == 200, r.text
    assert backend.containers.killed == 1
    assert (await fake.recv("terminal.release"))["session_id"] == sid
    assert not token_active(held["env"]["ANTHROPIC_AUTH_TOKEN"])
    db.expire_all()
    assert db.get(AgentSession, sid).state == "ended"

    # The web resumes what the terminal did.
    r = await start(console, assessment, resume=True, prompt="back in the web")
    assert r.status_code == 200, r.text
    msg = await fake.recv("session.start")
    assert (msg["data"]["session_id"], msg["data"]["resume"]) == (sid, True)
    await fake.close()
    await console.close()


async def test_terminal_without_agentd_and_new_session(backend, setup, db):
    admin, assessment, _ = setup
    console = Console(backend, admin)
    r = await console.client.post(url(assessment, "session/terminal"), json={"new": True})
    assert r.status_code == 200, r.text
    held = r.json()
    assert held["resume"] is False
    row = db.get(AgentSession, held["session_id"])
    assert row.state == "held_by_terminal"
    await console.close()


async def test_reconnecting_agentd_learns_the_terminal_holds_the_session(backend, setup, db):
    _, assessment, key = setup
    db.add(AgentSession(id="held", assessment_id=assessment.id, state="held_by_terminal"))
    db.commit()
    fake = FakeAgentd(backend, key)
    await fake.connect(state="idle")
    assert (await fake.recv("terminal.handoff"))["session_id"] == "held"
    await fake.close()


# --- system prompt ------------------------------------------------------------------------------

async def test_system_prompt_route(backend, setup, make, db):
    admin, assessment, _ = setup
    console = Console(backend, admin)
    r = await console.client.post(url(assessment, "system-prompt"))
    assert r.status_code == 200
    prompt = r.json()["system_prompt"]
    assert "Client Alpha" in prompt and f"(ID: {assessment.id})" in prompt
    assert "AIDA" in prompt.split("## **Assessment Loaded**")[0]  # the PrePrompt itself

    r = await console.client.post(url(assessment, "system-prompt"), json={"base_prompt": "CUSTOM BASE"})
    assert r.json()["system_prompt"].startswith("CUSTOM BASE")

    asvs = make.assessment(name="ASVS one")
    asvs.methodology = "asvs"
    db.merge(asvs)
    db.commit()
    asvs_prompt = (await console.client.post(f"/assessments/{asvs.id}/agent/system-prompt")).json()
    assert "ASVS" in asvs_prompt["system_prompt"].split("## **Assessment Loaded**")[0]

    assert (await console.client.post("/assessments/99999/agent/system-prompt")).status_code == 404
    await console.close()

    # `aida run` signs in as whoever uses it: not admin-only, unlike the sessions.
    user_console = Console(backend, make.user(role="user"))
    assert (await user_console.client.post(url(assessment, "system-prompt"))).status_code == 200
    assert (await user_console.client.get(url(assessment))).status_code == 403
    await user_console.close()


async def test_resume_a_chosen_earlier_session(backend, setup, make, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    first = (await start(console, assessment)).json()["session"]["id"]
    await fake.recv("session.start")
    assert backend.containers.ensured_by == admin.id  # the runner mints keys for this admin
    await fake.send("state", {"state": "idle"}, first)
    await asyncio.sleep(0.3)
    second = (await start(console, assessment)).json()["session"]["id"]
    await fake.recv("session.start")
    await fake.send("state", {"state": "idle"}, second)
    await asyncio.sleep(0.3)

    # The console's "Earlier sessions" list: resume the first one, not the latest.
    r = await start(console, assessment, resume=True, session_id=first, prompt="back to the first")
    assert r.status_code == 200, r.text
    msg = await fake.recv("session.start")
    assert (msg["data"]["session_id"], msg["data"]["resume"]) == (first, True)
    assert r.json()["session"]["id"] == first
    db.expire_all()
    assert db.get(AgentSession, second).state == "idle"  # untouched

    other = make.assessment()
    db.add(AgentSession(id="not-yours", assessment_id=other.id, state="idle"))
    db.commit()
    r = await start(console, assessment, resume=True, session_id="not-yours")
    assert r.status_code == 404 and r.json()["detail"]["code"] == "no_session"
    await fake.close()
    await console.close()

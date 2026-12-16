"""
Agent session routes (api/agent_session.py): `aida run` opens, reopens and
closes the sessions it runs in the terminal; nothing drives Claude from here.
"""
import asyncio

import httpx
import pytest
from fastapi import Depends, FastAPI

from api import agent_session
from auth import create_access_token, require_admin
from models.agent import AgentSession
from models.llm import LlmGatewayToken


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(agent_session.router, prefix="/api", dependencies=[Depends(require_admin)])
    app.include_router(agent_session.prompt_router, prefix="/api")
    return app


def call(user, method, path, **kwargs):
    async def go():
        transport = httpx.ASGITransport(app=_app())
        headers = {"authorization": f"Bearer {create_access_token(user.id, user.username)}"}
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            return await http.request(method, path, headers=headers, **kwargs)
    return asyncio.run(go())


@pytest.fixture
def setup(make):
    admin = make.user(role="admin")
    assessment = make.assessment(name="Client Alpha")
    make.llm_provider(kind="deepinfra", agent_model="deepseek-ai/DeepSeek-V4.1-Flash",
                      retest_model=None)
    return admin, assessment


def base(assessment):
    return f"/api/assessments/{assessment.id}/agent"


def token_active(db, token_id):
    db.expire_all()
    return db.get(LlmGatewayToken, token_id).revoked_at is None


def test_open_a_new_session_for_the_terminal(setup, db):
    admin, assessment = setup
    r = call(admin, "POST", f"{base(assessment)}/sessions", json={})
    assert r.status_code == 200, r.text
    data = r.json()
    sid = data["session_id"]
    assert data["resume"] is False
    assert data["tmux"] == f"aida-{sid[:8]}"
    assert data["title"] == "Session 1"
    assert data["model"] == "deepseek-ai/DeepSeek-V4.1-Flash"
    assert "Client Alpha" in data["system_prompt"]
    env = data["env"]
    assert env["ANTHROPIC_BASE_URL"].endswith("/llm")
    assert env["ANTHROPIC_API_KEY"] == ""
    # The session's model everywhere: lead, workers, compaction, background calls.
    for slot in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                 "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
                 "CLAUDE_CODE_SUBAGENT_MODEL"):
        assert env[slot] == "deepseek-ai/DeepSeek-V4.1-Flash"
    assert env["CLAUDE_CODE_NO_MODEL_FALLBACK"] == "1"

    row = db.get(AgentSession, sid)
    assert row.state == "terminal" and token_active(db, row.gateway_token_id)


def test_reopen_revokes_the_previous_token_and_keeps_the_others(setup, db):
    admin, assessment = setup
    first = call(admin, "POST", f"{base(assessment)}/sessions", json={"title": "Recon"}).json()
    second = call(admin, "POST", f"{base(assessment)}/sessions", json={}).json()
    old_token = db.get(AgentSession, first["session_id"]).gateway_token_id

    r = call(admin, "POST", f"{base(assessment)}/sessions/{first['session_id']}/terminal")
    assert r.status_code == 200, r.text
    assert r.json()["resume"] is True and r.json()["title"] == "Recon"
    assert not token_active(db, old_token)
    # Opening one session never touches another.
    assert token_active(db, db.get(AgentSession, second["session_id"]).gateway_token_id)


def test_close_revokes_its_token(setup, db):
    admin, assessment = setup
    sid = call(admin, "POST", f"{base(assessment)}/sessions", json={}).json()["session_id"]
    r = call(admin, "DELETE", f"{base(assessment)}/sessions/{sid}/terminal")
    assert r.status_code == 200 and r.json()["state"] == "ended"
    assert not token_active(db, db.get(AgentSession, sid).gateway_token_id)


def test_a_model_the_provider_no_longer_serves_moves_to_its_agent_model(setup, db, make):
    admin, assessment = setup
    sid = call(admin, "POST", f"{base(assessment)}/sessions", json={}).json()["session_id"]
    row = db.get(AgentSession, sid)
    row.model = "vertex_ai/claude-opus-4-7"  # the provider before the change
    db.commit()
    data = call(admin, "POST", f"{base(assessment)}/sessions/{sid}/terminal").json()
    assert data["model"] == "deepseek-ai/DeepSeek-V4.1-Flash"
    assert data["previous_model"] == "vertex_ai/claude-opus-4-7"


def test_list_rename_archive(setup):
    admin, assessment = setup
    sid = call(admin, "POST", f"{base(assessment)}/sessions", json={}).json()["session_id"]
    assert call(admin, "PATCH", f"{base(assessment)}/sessions/{sid}",
                json={"title": "Login flow"}).json()["title"] == "Login flow"
    listed = call(admin, "GET", f"{base(assessment)}/sessions").json()["sessions"]
    assert [s["id"] for s in listed] == [sid]
    call(admin, "PATCH", f"{base(assessment)}/sessions/{sid}", json={"archived": True})
    assert call(admin, "GET", f"{base(assessment)}/sessions").json()["sessions"] == []
    assert len(call(admin, "GET", f"{base(assessment)}/sessions",
                    params={"archived": "true"}).json()["sessions"]) == 1


def test_errors_carry_a_code(setup, make):
    admin, assessment = setup
    r = call(admin, "POST", f"{base(assessment)}/sessions/nope/terminal")
    assert r.status_code == 404 and r.json()["detail"]["code"] == "no_session"
    r = call(admin, "POST", f"{base(assessment)}/sessions", json={"model": "gpt-unknown"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_model"
    r = call(admin, "GET", "/api/assessments/999999/agent/sessions")
    assert r.status_code == 404


def test_admin_only_but_the_prompt_is_for_any_user(setup, make):
    _, assessment = setup
    user = make.user()
    assert call(user, "GET", f"{base(assessment)}/sessions").status_code == 403
    r = call(user, "POST", f"{base(assessment)}/system-prompt", json={})
    assert r.status_code == 200 and "Client Alpha" in r.json()["system_prompt"]


def test_llm_must_be_configured(make):
    admin = make.user(role="admin")
    assessment = make.assessment()
    r = call(admin, "POST", f"{base(assessment)}/sessions", json={})
    assert r.status_code == 503 and r.json()["detail"]["code"] == "llm_not_configured"


def test_the_context_window_reaches_claude_code(setup, db, make):
    admin, assessment = setup
    data = call(admin, "POST", f"{base(assessment)}/sessions", json={}).json()
    assert (data["context_window"], data["context_source"]) == (128_000, "family")
    assert data["env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "128000"

    # Settings > AI, for the provider
    from models.llm import LlmProvider
    db.query(LlmProvider).filter(LlmProvider.kind == "deepinfra").update({"context_window": 1_000_000})
    db.commit()
    data = call(admin, "POST", f"{base(assessment)}/sessions/{data['session_id']}/terminal").json()
    assert (data["context_window"], data["context_source"]) == (1_000_000, "set")
    assert data["env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "1000000"

    # `aida run --context`, for this launch
    data = call(admin, "POST", f"{base(assessment)}/sessions", json={"context": "200k"}).json()
    assert data["context_window"] == 200_000
    assert data["env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "200000"

    r = call(admin, "POST", f"{base(assessment)}/sessions", json={"context": "huge"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_request"

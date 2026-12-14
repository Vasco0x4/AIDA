"""
Settings › AI API (api/llm.py): write-only provider keys, compatibility test,
policies, usage and the gateway-token API that agent containers rely on.
"""
import json

import httpx
import pytest
from fastapi import Depends, FastAPI

from api import llm as llm_api
from auth import create_access_token, require_admin
from llm_gateway import gateway_app
from models.llm import LlmProvider, LlmUsage
from services.llm.crypto import decrypt_secret

REAL_LOOKING_KEY = "sk-ant-api03-" + "A1b2C3d4" * 10 + "-wxyz"


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(llm_api.router, prefix="/api", dependencies=[Depends(require_admin)])
    return app


@pytest.fixture
def admin(make):
    return make.user(role="admin")


async def api(method, path, user, **kwargs):
    transport = httpx.ASGITransport(app=_app())
    headers = {"authorization": f"Bearer {create_access_token(user.id, user.username)}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://aida") as client:
        return await client.request(method, path, headers=headers, **kwargs)


async def gateway(token, payload):
    transport = httpx.ASGITransport(app=gateway_app, client=("172.20.0.5", 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://aida-backend:8000") as client:
        return await client.post("/llm/v1/messages", content=json.dumps(payload),
                                 headers={"authorization": f"Bearer {token}"})


# --- provider keys ------------------------------------------------------------------

async def test_key_is_write_only_and_encrypted(admin, db):
    resp = await api("PUT", "/api/llm/providers/anthropic", admin,
                     json={"api_key": REAL_LOOKING_KEY, "agent_model": "claude-haiku-5-5"})
    assert resp.status_code == 200, resp.text
    assert REAL_LOOKING_KEY not in resp.text
    anthropic = next(p for p in resp.json()["providers"] if p["kind"] == "anthropic")
    assert anthropic["has_key"] is True
    assert REAL_LOOKING_KEY[-4:] not in resp.text  # not even a hint of it

    listing = await api("GET", "/api/llm/settings", admin)
    assert REAL_LOOKING_KEY not in listing.text
    assert REAL_LOOKING_KEY[:20] not in listing.text

    row = db.query(LlmProvider).filter_by(kind="anthropic").one()
    assert REAL_LOOKING_KEY not in row.api_key_encrypted  # ciphertext at rest
    assert decrypt_secret(row.api_key_encrypted) == REAL_LOOKING_KEY


async def test_updating_other_fields_keeps_the_key(admin, db):
    await api("PUT", "/api/llm/providers/openrouter", admin, json={"api_key": REAL_LOOKING_KEY})
    await api("PUT", "/api/llm/providers/openrouter", admin,
              json={"agent_model": "anthropic/claude-haiku-5.5", "api_key": None})
    db.expire_all()
    row = db.query(LlmProvider).filter_by(kind="openrouter").one()
    assert decrypt_secret(row.api_key_encrypted) == REAL_LOOKING_KEY
    assert row.agent_model == "anthropic/claude-haiku-5.5"


async def test_key_can_be_removed(admin, db):
    await api("PUT", "/api/llm/providers/anthropic", admin, json={"api_key": REAL_LOOKING_KEY})
    resp = await api("DELETE", "/api/llm/providers/anthropic/key", admin)
    anthropic = next(p for p in resp.json()["providers"] if p["kind"] == "anthropic")
    assert anthropic["has_key"] is False


async def test_bad_keys_are_rejected_without_echo(admin):
    bad = "sk-ant with spaces 123456789"
    resp = await api("PUT", "/api/llm/providers/anthropic", admin, json={"api_key": bad})
    assert resp.status_code == 400
    assert bad not in resp.text


async def test_only_admins(make):
    user = make.user(role="user")
    assert (await api("GET", "/api/llm/settings", user)).status_code == 403
    assert (await api("PUT", "/api/llm/providers/anthropic", user,
                      json={"api_key": REAL_LOOKING_KEY})).status_code == 403


async def test_preset_endpoints_are_fixed_and_custom_is_validated(admin):
    resp = await api("PUT", "/api/llm/providers/anthropic", admin,
                     json={"base_url": "https://evil.example"})
    assert resp.status_code == 400
    for url in ("ftp://x", "https://llm.lan/v1", "not a url"):
        resp = await api("PUT", "/api/llm/providers/custom", admin, json={"base_url": url})
        assert resp.status_code == 400, url
    resp = await api("PUT", "/api/llm/providers/custom", admin,
                     json={"base_url": "http://litellm.lan:4000/", "auth_type": "x-api-key"})
    custom = next(p for p in resp.json()["providers"] if p["kind"] == "custom")
    assert custom["base_url"] == "http://litellm.lan:4000"
    assert custom["auth_type"] == "x-api-key"
    assert (await api("PUT", "/api/llm/providers/custom", admin,
                      json={"auth_type": "basic"})).status_code == 400
    assert (await api("PUT", "/api/llm/providers/nope", admin, json={})).status_code == 404


async def test_settings_and_prices_view(admin):
    await api("PUT", "/api/llm/providers/deepinfra", admin, json={
        "api_key": REAL_LOOKING_KEY, "agent_model": "zai-org/GLM-4.6",
        "retest_model": "claude-haiku-5-5",
        "manual_prices": {"zai-org/GLM-4.6": {"input": 0.5, "output": 2}},
    })
    resp = await api("PUT", "/api/llm/settings", admin, json={"active_provider": "deepinfra"})
    data = resp.json()
    assert data["active_provider"] == "deepinfra"
    assert not any("budget" in key for key in data)
    deepinfra = next(p for p in data["providers"] if p["kind"] == "deepinfra")
    assert deepinfra["experimental"] == {"zai-org/GLM-4.6": True, "claude-haiku-5-5": False}
    assert deepinfra["model_prices"]["zai-org/GLM-4.6"]["source"] == "manual"
    assert deepinfra["model_prices"]["claude-haiku-5-5"]["source"] == "anthropic"
    assert (await api("PUT", "/api/llm/settings", admin,
                      json={"active_provider": "nope"})).status_code == 404


async def test_context_window_per_provider(admin):
    await api("PUT", "/api/llm/providers/anthropic", admin, json={"agent_model": "claude-opus-4-6"})
    view = lambda data: next(p for p in data["providers"] if p["kind"] == "anthropic")  # noqa: E731
    data = (await api("GET", "/api/llm/settings", admin)).json()
    assert (view(data)["context_window"], view(data)["context_window_detected"]) == (None, 200_000)
    data = (await api("PUT", "/api/llm/providers/anthropic", admin, json={"context_window": "1m"})).json()
    assert (view(data)["context_window"], view(data)["context_window_effective"]) == (1_000_000, 1_000_000)
    data = (await api("PUT", "/api/llm/providers/anthropic", admin, json={"context_window": "auto"})).json()
    assert view(data)["context_window"] is None
    assert (await api("PUT", "/api/llm/providers/anthropic", admin,
                      json={"context_window": "lots"})).status_code == 400


# --- compatibility test -------------------------------------------------------------

def _tool_stream(model):
    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_t", "type": "message", "role": "assistant", "model": model, "content": [],
            "usage": {"input_tokens": 400, "output_tokens": 1}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {
            "type": "tool_use", "id": "toolu_t", "name": "aida_ping", "input": {}}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {
            "type": "input_json_delta", "partial_json": "{\"value\": \"aida\"}"}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
                           "usage": {"output_tokens": 30}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    raw = b"".join(f"event: {n}\ndata: {json.dumps(d)}\n\n".encode() for n, d in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=raw)


async def test_compatibility_test_badges(admin, make, fake_provider, db):
    make.llm_provider("anthropic", agent_model="claude-haiku-5-5")
    fake_provider.on("/v1/messages", lambda r: _tool_stream("claude-haiku-5-5"))
    fake_provider.on("/v1/messages/count_tokens", httpx.Response(200, json={"input_tokens": 412}))
    fake_provider.on("/v1/models", httpx.Response(200, json={"data": [
        {"type": "model", "id": "claude-haiku-5-5", "display_name": "Claude Haiku 5.5"},
        {"type": "model", "id": "claude-opus-5-5", "display_name": "Claude Opus 5.5"},
    ]}))
    resp = await api("POST", "/api/llm/providers/anthropic/test", admin, json={})
    assert resp.status_code == 200, resp.text
    result = resp.json()
    badges = {c["id"]: c["status"] for c in result["checks"]}
    assert badges == {"stream": "ok", "tool_use": "ok", "count_tokens": "ok", "models": "ok"}
    assert result["ok"] is True and result["cost_usd"] > 0

    sent = json.loads(fake_provider.requests[0].content)
    assert sent["stream"] is True and sent["tools"][0]["name"] == "aida_ping"
    assert sent["tool_choice"] == {"type": "auto"}  # forced tool use 400s on recent models
    assert fake_provider.requests[0].headers["x-api-key"]

    [row] = db.query(LlmUsage).all()
    assert (row.source, row.assessment_id, row.input_tokens, row.output_tokens) == ("test", None, 400, 30)
    db.expire_all()
    provider = db.query(LlmProvider).filter_by(kind="anthropic").one()
    assert provider.count_tokens_supported is True and provider.last_test["ok"] is True


async def test_compatibility_test_flags_gaps(admin, make, fake_provider):
    make.llm_provider("deepinfra", agent_model="zai-org/GLM-4.6")
    fake_provider.on("/anthropic/v1/messages", lambda r: _tool_stream("zai-org/GLM-4.6"))
    fake_provider.on("/anthropic/v1/models", httpx.Response(200, json={"data": [{"id": "zai-org/GLM-4.6"}]}))
    resp = await api("POST", "/api/llm/providers/deepinfra/test", admin, json={})
    badges = {c["id"]: c["status"] for c in resp.json()["checks"]}
    assert badges["count_tokens"] == "warn"          # 404: estimated instead
    assert badges["experimental"] == "warn"          # not a Claude model
    assert badges["price"] == "warn"                 # no price: the token cap applies
    assert resp.json()["count_tokens_supported"] is False


async def test_compatibility_test_reports_provider_errors_without_the_key(admin, make, fake_provider):
    make.llm_provider("anthropic", key=REAL_LOOKING_KEY)
    fake_provider.on("/v1/messages", httpx.Response(401, json={"type": "error", "error": {
        "type": "authentication_error", "message": f"invalid x-api-key {REAL_LOOKING_KEY}"}}))
    resp = await api("POST", "/api/llm/providers/anthropic/test", admin, json={})
    assert resp.status_code == 200
    stream = next(c for c in resp.json()["checks"] if c["id"] == "stream")
    assert stream["status"] == "fail" and "401" in stream["detail"]
    assert REAL_LOOKING_KEY not in resp.text


async def test_test_needs_a_saved_key(admin, make):
    make.llm_provider("anthropic", key=None)
    resp = await api("POST", "/api/llm/providers/anthropic/test", admin, json={})
    assert resp.status_code == 400


async def test_provider_model_list(admin, make, fake_provider):
    make.llm_provider("openrouter", agent_model="anthropic/claude-haiku-5.5")
    fake_provider.on("/api/v1/models", httpx.Response(200, json={"data": [
        {"id": "z-ai/glm-4.6", "name": "GLM 4.6",
         "pricing": {"prompt": "0.0000005", "completion": "0.000002"}},
        {"id": "anthropic/claude-haiku-5.5", "name": "Claude Haiku 5.5",
         "pricing": {"prompt": "0.0000001", "completion": "0.0000005", "input_cache_read": "0.00000001"}},
    ]}))
    resp = await api("GET", "/api/llm/providers/openrouter/models", admin)
    models = resp.json()["models"]
    assert [m["id"] for m in models] == ["anthropic/claude-haiku-5.5", "z-ai/glm-4.6"]  # Claude first
    assert models[0]["experimental"] is False and models[1]["experimental"] is True
    assert models[0]["price"]["input"] == pytest.approx(0.1)


# --- gateway tokens (used by aida-runner) ---------------------------------------------

async def test_token_lifecycle(admin, make, fake_provider, db):
    make.llm_provider("anthropic")
    assessment = make.assessment()
    fake_provider.on("/v1/messages", lambda r: _tool_stream("claude-haiku-5-5"))

    created = await api("POST", "/api/llm/tokens", admin,
                        json={"assessment_id": assessment.id, "name": "aida-agent-1"})
    assert created.status_code == 201
    token = created.json()["token"]
    assert token.startswith("aida_gw_") and created.json()["token_prefix"] == token[:12]

    listing = await api("GET", f"/api/llm/tokens?assessment_id={assessment.id}", admin)
    assert token not in listing.text and listing.json()[0]["name"] == "aida-agent-1"

    ok = await gateway(token, {"model": "claude-haiku-5-5", "max_tokens": 10, "stream": True,
                               "messages": [{"role": "user", "content": "hi"}]})
    assert ok.status_code == 200

    assert (await api("DELETE", f"/api/llm/tokens/{created.json()['id']}", admin)).status_code == 204
    refused = await gateway(token, {"model": "claude-haiku-5-5", "messages": []})
    assert refused.status_code == 401
    assert refused.json()["error"]["type"] == "authentication_error"


async def test_new_token_can_replace_the_old_ones(admin, make):
    assessment = make.assessment()
    first = (await api("POST", "/api/llm/tokens", admin, json={"assessment_id": assessment.id})).json()
    second = (await api("POST", "/api/llm/tokens", admin,
                        json={"assessment_id": assessment.id, "revoke_existing": True})).json()
    active = (await api("GET", f"/api/llm/tokens?assessment_id={assessment.id}", admin)).json()
    assert [t["id"] for t in active] == [second["id"]]
    every = (await api("GET", f"/api/llm/tokens?assessment_id={assessment.id}&include_revoked=true",
                       admin)).json()
    assert {t["id"] for t in every} == {first["id"], second["id"]}


async def test_revoke_all_tokens_of_an_assessment(admin, make):
    assessment, other = make.assessment(), make.assessment()
    for a in (assessment, assessment, other):
        await api("POST", "/api/llm/tokens", admin, json={"assessment_id": a.id})
    resp = await api("POST", "/api/llm/tokens/revoke", admin, json={"assessment_id": assessment.id})
    assert resp.json() == {"revoked": 2}
    assert len((await api("GET", f"/api/llm/tokens?assessment_id={other.id}", admin)).json()) == 1


async def test_tokens_need_an_existing_assessment(admin):
    resp = await api("POST", "/api/llm/tokens", admin, json={"assessment_id": 999999})
    assert resp.status_code == 404


async def test_deleting_the_assessment_deletes_its_tokens(admin, make, db):
    from models.assessment import Assessment
    from models.llm import LlmGatewayToken

    assessment = make.assessment()
    await api("POST", "/api/llm/tokens", admin, json={"assessment_id": assessment.id})
    db.delete(db.get(Assessment, assessment.id))
    db.commit()
    assert db.query(LlmGatewayToken).count() == 0


# --- policies and usage ---------------------------------------------------------------

async def test_policy_defaults_override_and_spend(admin, make, fake_provider):
    make.llm_provider("anthropic", agent_model="claude-haiku-5-5", retest_model="claude-sonnet-5-5")
    assessment = make.assessment()
    view = (await api("GET", f"/api/llm/assessments/{assessment.id}/policy", admin)).json()
    assert view["allowed_models"] == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    assert (view["models_overridden"], view["spent_usd"]) == (False, 0.0)
    assert not any("budget" in key for key in view)

    view = (await api("PUT", f"/api/llm/assessments/{assessment.id}/policy", admin,
                      json={"allowed_models": ["claude-opus-5-5"]})).json()
    assert view["allowed_models"] == ["claude-opus-5-5"]

    token = make.gateway_token(assessment)
    fake_provider.on("/v1/messages", lambda r: _tool_stream("claude-opus-5-5"))
    await gateway(token, {"model": "claude-opus-5-5", "max_tokens": 10, "stream": True, "messages": []})
    view = (await api("GET", f"/api/llm/assessments/{assessment.id}/policy", admin)).json()
    assert view["calls"] == 1 and view["spent_usd"] > 0

    view = (await api("PUT", f"/api/llm/assessments/{assessment.id}/policy", admin,
                      json={"allowed_models": None})).json()
    assert view["models_overridden"] is False

    summary = (await api("GET", "/api/llm/usage/summary", admin)).json()["assessments"]
    [entry] = [e for e in summary if e["assessment_id"] == assessment.id]
    assert entry["calls"] == 1 and entry["spent_usd"] > 0

    rows = (await api("GET", f"/api/llm/usage?assessment_id={assessment.id}", admin)).json()
    assert rows[0]["model"] == "claude-opus-5-5" and rows[0]["output_tokens"] == 30

"""
The LLM gateway (llm_gateway.py) against a fake provider: container tokens,
transparent relay, model allowlist, hard budget and usage metering.
"""
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from conftest import PROVIDER_KEY
from llm_gateway import gateway_app, retry_after_seconds
from models.llm import LlmAssessmentPolicy, LlmProvider, LlmUsage

AGENT_NET = "172.20.0.5"
PUBLIC = "8.8.8.8"


def sse(*events) -> bytes:
    return b"".join(
        f"event: {name}\ndata: {json.dumps(data)}\n\n".encode() for name, data in events
    )


def message_stream(model="claude-haiku-5-5", input_tokens=1000, output_tokens=42,
                   cache_write=2000, cache_write_1h=500, cache_read=30000, final=True) -> bytes:
    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": model,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": input_tokens, "cache_creation_input_tokens": cache_write,
                      "cache_read_input_tokens": cache_read,
                      "cache_creation": {"ephemeral_5m_input_tokens": cache_write - cache_write_1h,
                                         "ephemeral_1h_input_tokens": cache_write_1h},
                      "output_tokens": 1}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {
            "type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}}),
        ("ping", {"type": "ping"}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {
            "type": "input_json_delta", "partial_json": "{\"command\": \"nmap -sV 10.0.0.1\"}"}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
    ]
    if final:
        events += [
            ("message_delta", {"type": "message_delta",
                               "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                               "usage": {"output_tokens": output_tokens}}),
            ("message_stop", {"type": "message_stop"}),
        ]
    return sse(*events)


def stream_response(body: bytes, chunk: int = 7, **headers) -> httpx.Response:
    async def chunks():
        # Small chunks that split events and lines, like a real network.
        for i in range(0, len(body), chunk):
            yield body[i:i + chunk]
    return httpx.Response(200, headers={"content-type": "text/event-stream", **headers},
                          content=chunks())


async def call(method, path, token=None, client_ip=AGENT_NET, header="bearer", **kwargs):
    headers = kwargs.pop("headers", {})
    if token is not None:
        if header == "bearer":
            headers["authorization"] = f"Bearer {token}"
        else:
            headers["x-api-key"] = token
    transport = httpx.ASGITransport(app=gateway_app, client=(client_ip, 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://aida-backend:8000") as client:
        return await client.request(method, path, headers=headers, **kwargs)


def body(model="claude-haiku-5-5", stream=True, **extra) -> bytes:
    # Not json.dumps(sort_keys): the gateway must forward these exact bytes.
    return json.dumps({"model": model, "max_tokens": 64000, "stream": stream,
                       "system": [{"type": "text", "text": "x-anthropic-billing-header: cc"},
                                  {"type": "text", "text": "You are an agent.",
                                   "cache_control": {"type": "ephemeral"}}],
                       "messages": [{"role": "user", "content": "scan"}], **extra},
                      separators=(", ", ": ")).encode()


def assert_anthropic_error(resp, status, error_type, retry="false"):
    assert resp.status_code == status, resp.text
    payload = resp.json()
    assert payload["type"] == "error"
    assert payload["error"]["type"] == error_type
    assert payload["error"]["message"]
    assert resp.headers.get("x-should-retry") == retry


@pytest.fixture
def setup(make, fake_provider):
    """An active Anthropic provider, an assessment and its container token."""
    make.llm_provider("anthropic")
    assessment = make.assessment()
    token = make.gateway_token(assessment)
    fake_provider.on("/v1/messages", lambda r: stream_response(message_stream()))
    return make, fake_provider, assessment, token


def usage_rows(db, assessment_id=None):
    db.expire_all()
    query = db.query(LlmUsage)
    if assessment_id is not None:
        query = query.filter(LlmUsage.assessment_id == assessment_id)
    return query.order_by(LlmUsage.id).all()


# --- probes and authentication ---------------------------------------------------

async def test_hello_probe_answers_200():
    resp = await call("HEAD", "/llm/api/hello")
    assert resp.status_code == 200


async def test_missing_token_is_refused():
    resp = await call("POST", "/llm/v1/messages", content=body())
    assert_anthropic_error(resp, 401, "authentication_error")


@pytest.mark.parametrize("state", ["unknown", "revoked", "expired"])
async def test_invalid_tokens_are_refused(setup, state):
    make, provider, assessment, _ = setup
    if state == "unknown":
        token = "aida_gw_" + "x" * 43
    elif state == "revoked":
        token = make.gateway_token(assessment, revoked=True)
    else:
        token = make.gateway_token(
            assessment, expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    resp = await call("POST", "/llm/v1/messages", token, content=body())
    assert_anthropic_error(resp, 401, "authentication_error")
    assert provider.requests == []


async def test_token_accepted_in_x_api_key(setup):
    _, _, _, token = setup
    resp = await call("POST", "/llm/v1/messages", token, header="x-api-key", content=body())
    assert resp.status_code == 200, resp.text


async def test_public_clients_are_refused(setup):
    _, provider, _, token = setup
    resp = await call("POST", "/llm/v1/messages", token, client_ip=PUBLIC, content=body())
    assert_anthropic_error(resp, 403, "permission_error")
    assert provider.requests == []


async def test_no_provider_configured(make, fake_provider):
    token = make.gateway_token(make.assessment())
    resp = await call("POST", "/llm/v1/messages", token, content=body())
    assert_anthropic_error(resp, 503, "api_error")


# --- transparent relay --------------------------------------------------------------

async def test_stream_is_relayed_byte_for_byte(setup, db):
    _, _, assessment, token = setup
    resp = await call("POST", "/llm/v1/messages?beta=true", token, content=body(),
                      headers={"x-claude-code-session-id": "sess-1",
                               "x-claude-code-agent-id": "agent-7",
                               "x-claude-code-request-class": "subagent"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.content == message_stream()  # pings included, nothing rewritten

    [row] = usage_rows(db, assessment.id)
    assert (row.session_id, row.agent_id, row.request_class) == ("sess-1", "agent-7", "subagent")
    assert (row.input_tokens, row.output_tokens) == (1000, 42)
    assert (row.cache_creation_input_tokens, row.cache_creation_1h_input_tokens,
            row.cache_read_input_tokens) == (2000, 500, 30000)
    assert row.complete is True and row.status_code == 200 and row.stream is True
    assert row.response_model == "claude-haiku-5-5"
    # Claude Haiku 5.5: 0.10 in, 0.50 out, 0.01 cache read, 0.125 / 0.20 cache writes ($/MTok)
    expected = (Decimal(1000) * Decimal("0.10") + 42 * Decimal("0.50") + 30000 * Decimal("0.01")
                + 1500 * Decimal("0.125") + 500 * Decimal("0.20")) / 1_000_000
    assert row.cost_usd == expected.quantize(Decimal("0.000001"), rounding="ROUND_UP")
    assert row.price_source == "anthropic"


async def test_upstream_gets_the_request_unchanged_with_the_real_key(setup):
    _, provider, _, token = setup
    sent = body()
    await call("POST", "/llm/v1/messages?beta=true", token, content=sent, headers={
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "claude-code-20250219,interleaved-thinking-2025-05-14,extended-cache-ttl-2025-04-11",
        "anthropic-dangerous-direct-browser-access": "true",
        "x-app": "cli", "user-agent": "claude-cli/2.1.330 (external, cli)",
        "x-claude-code-session-id": "sess-1", "x-stainless-retry-count": "0",
        "cookie": "a=b", "x-forwarded-for": "1.2.3.4",
    })
    [req] = provider.requests
    assert str(req.url) == "https://api.anthropic.com/v1/messages?beta=true"
    assert req.content == sent
    h = req.headers
    assert h["x-api-key"] == PROVIDER_KEY
    assert "authorization" not in h  # the container token stays here
    assert h["anthropic-version"] == "2023-06-01"
    assert h["anthropic-beta"] == ("claude-code-20250219,interleaved-thinking-2025-05-14,"
                                   "extended-cache-ttl-2025-04-11")
    assert h["anthropic-dangerous-direct-browser-access"] == "true"
    assert h["x-app"] == "cli" and h["user-agent"].startswith("claude-cli/")
    assert h["accept-encoding"] == "identity"
    for name in ("x-claude-code-session-id", "x-stainless-retry-count", "cookie", "x-forwarded-for"):
        assert name not in h


async def test_anthropic_version_is_added_when_missing(setup):
    _, provider, _, token = setup
    await call("POST", "/llm/v1/messages", token, content=body())
    assert provider.requests[0].headers["anthropic-version"] == "2023-06-01"


@pytest.mark.parametrize("kind, url, path", [
    ("openrouter", "https://openrouter.ai/api/v1/messages", "/api/v1/messages"),
    ("deepinfra", "https://api.deepinfra.com/anthropic/v1/messages", "/anthropic/v1/messages"),
])
async def test_bearer_providers(make, fake_provider, kind, url, path):
    make.llm_provider(kind, agent_model="anthropic/claude-haiku-5.5")
    token = make.gateway_token(make.assessment())
    fake_provider.on(path, lambda r: stream_response(message_stream(model="anthropic/claude-haiku-5.5")))
    resp = await call("POST", "/llm/v1/messages", token, content=body("anthropic/claude-haiku-5.5"))
    assert resp.status_code == 200, resp.text
    [req] = fake_provider.requests
    assert str(req.url) == url
    assert req.headers["authorization"] == f"Bearer {PROVIDER_KEY}"
    assert "x-api-key" not in req.headers


async def test_custom_provider_with_x_api_key(make, fake_provider):
    make.llm_provider("custom", base_url="http://litellm.lan:4000", auth_type="x-api-key")
    token = make.gateway_token(make.assessment())
    fake_provider.on("/v1/messages", lambda r: stream_response(message_stream()))
    await call("POST", "/llm/v1/messages", token, content=body())
    [req] = fake_provider.requests
    assert str(req.url) == "http://litellm.lan:4000/v1/messages"
    assert req.headers["x-api-key"] == PROVIDER_KEY


async def test_upstream_errors_are_relayed_intact(setup, db):
    _, provider, assessment, token = setup
    error = {"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"},
             "request_id": "req_1"}
    when = email_date(datetime.now(timezone.utc) + timedelta(seconds=30))
    provider.on("/v1/messages", httpx.Response(429, json=error, headers={
        "retry-after": when, "x-should-retry": "true", "request-id": "req_1",
        "anthropic-ratelimit-unified-status": "rejected",
        "anthropic-ratelimit-unified-reset": "1795000000",
        "anthropic-ratelimit-input-tokens-remaining": "0",
        "set-cookie": "cf=1", "anthropic-organization-id": "org-123",
    }))
    resp = await call("POST", "/llm/v1/messages", token, content=body())
    assert resp.status_code == 429
    assert resp.json() == error
    assert 28 <= int(resp.headers["retry-after"]) <= 31  # HTTP date -> whole seconds
    assert resp.headers["x-should-retry"] == "true"
    assert resp.headers["anthropic-ratelimit-unified-status"] == "rejected"
    assert resp.headers["anthropic-ratelimit-unified-reset"] == "1795000000"
    assert resp.headers["anthropic-ratelimit-input-tokens-remaining"] == "0"
    assert resp.headers["request-id"] == "req_1"
    assert "set-cookie" not in resp.headers and "anthropic-organization-id" not in resp.headers
    [row] = usage_rows(db, assessment.id)
    assert (row.status_code, row.error_type, row.cost_usd) == (429, "rate_limit_error", 0)


def email_date(when: datetime) -> str:
    import email.utils
    return email.utils.format_datetime(when, usegmt=True)


def test_retry_after_is_whole_seconds():
    assert retry_after_seconds("3") == 3
    assert retry_after_seconds("1.2") == 2
    assert retry_after_seconds("-5") == 0
    assert retry_after_seconds("not a date") is None
    assert retry_after_seconds(email_date(datetime.now(timezone.utc) - timedelta(hours=1))) == 0


async def test_non_streamed_message_is_metered(setup, db):
    _, provider, assessment, token = setup
    message = {"id": "msg_2", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
               "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
               "usage": {"input_tokens": 200, "output_tokens": 10}}
    provider.on("/v1/messages", httpx.Response(200, json=message))
    resp = await call("POST", "/llm/v1/messages", token, content=body(stream=False))
    assert resp.status_code == 200 and resp.json() == message
    [row] = usage_rows(db, assessment.id)
    assert (row.input_tokens, row.output_tokens, row.stream) == (200, 10, False)


async def test_stream_cut_short_is_metered_as_incomplete(setup, db):
    _, provider, assessment, token = setup
    provider.on("/v1/messages", lambda r: stream_response(message_stream(final=False)))
    resp = await call("POST", "/llm/v1/messages", token, content=body())
    assert resp.status_code == 200
    [row] = usage_rows(db, assessment.id)
    assert row.complete is False
    assert row.input_tokens == 1000
    assert row.output_tokens >= len('{"command": "nmap -sV 10.0.0.1"}') // 4  # estimated


async def test_unreachable_provider(setup):
    _, provider, _, token = setup

    def boom(request):
        raise httpx.ConnectError("connection refused", request=request)
    provider.on("/v1/messages", boom)
    resp = await call("POST", "/llm/v1/messages", token, content=body())
    assert_anthropic_error(resp, 502, "api_error", retry=None)  # the client retries


async def test_unknown_route_answers_in_anthropic_format():
    resp = await call("GET", "/llm/v1/batches")
    assert_anthropic_error(resp, 404, "not_found_error")


async def test_invalid_json_body(setup):
    _, provider, _, token = setup
    resp = await call("POST", "/llm/v1/messages", token, content=b"{not json")
    assert_anthropic_error(resp, 400, "invalid_request_error")
    assert provider.requests == []


async def test_repeated_model_key_is_refused(setup):
    """The allowed model must be the one the provider reads, whichever key it keeps."""
    _, provider, _, token = setup
    smuggled = b'{"model": "claude-opus-5-5", "max_tokens": 10, "model": "claude-haiku-5-5"}'
    resp = await call("POST", "/llm/v1/messages", token, content=smuggled)
    assert_anthropic_error(resp, 400, "invalid_request_error")
    assert provider.requests == []


# --- allowed models -----------------------------------------------------------------

async def test_model_outside_the_list_is_refused_not_rewritten(setup, db):
    _, provider, assessment, token = setup
    resp = await call("POST", "/llm/v1/messages", token, content=body("claude-opus-5-5"))
    assert_anthropic_error(resp, 404, "not_found_error")
    assert resp.json()["error"]["message"].startswith("model: claude-opus-5-5")
    assert provider.requests == []
    [row] = usage_rows(db, assessment.id)
    assert (row.status_code, row.model, row.cost_usd) == (404, "claude-opus-5-5", 0)


async def test_default_list_is_agents_and_retest_models(setup):
    _, provider, _, token = setup
    for model in ("claude-haiku-5-5", "claude-sonnet-5-5", "CLAUDE-HAIKU-5-5[1m]"):
        resp = await call("POST", "/llm/v1/messages", token, content=body(model))
        assert resp.status_code == 200, (model, resp.text)
    # Forwarded as sent: the [1m] spelling is the client's business.
    assert json.loads(provider.requests[-1].content)["model"] == "CLAUDE-HAIKU-5-5[1m]"


async def test_assessment_policy_overrides_the_list(setup, db):
    make, provider, assessment, token = setup
    db.add(LlmAssessmentPolicy(assessment_id=assessment.id, allowed_models=["claude-opus-5-5"]))
    db.commit()
    assert (await call("POST", "/llm/v1/messages", token, content=body("claude-opus-5-5"))).status_code == 200
    refused = await call("POST", "/llm/v1/messages", token, content=body("claude-haiku-5-5"))
    assert refused.status_code == 404


async def test_tokens_only_see_their_assessment_policy(setup, db):
    make, provider, assessment, token = setup
    other = make.assessment()
    other_token = make.gateway_token(other)
    db.add(LlmAssessmentPolicy(assessment_id=other.id, allowed_models=["claude-opus-5-5"]))
    db.commit()
    assert (await call("POST", "/llm/v1/messages", token, content=body("claude-opus-5-5"))).status_code == 404
    assert (await call("POST", "/llm/v1/messages", other_token, content=body("claude-opus-5-5"))).status_code == 200
    assert {r.assessment_id for r in usage_rows(db) if r.status_code == 200} == {other.id}


# --- hard budget --------------------------------------------------------------------

async def test_budget_stops_the_next_call(setup, db):
    _, provider, assessment, token = setup
    db.add(LlmAssessmentPolicy(assessment_id=assessment.id, budget_usd=Decimal("0.0005")))
    db.commit()
    first = await call("POST", "/llm/v1/messages", token, content=body())
    assert first.status_code == 200  # under budget when it started
    second = await call("POST", "/llm/v1/messages", token, content=body())
    assert_anthropic_error(second, 429, "rate_limit_error")
    assert "budget reached: $0.0007 spent of $0.0005" in second.json()["error"]["message"]
    assert "retry-after" not in second.headers
    assert len(provider.requests) == 1


async def test_default_budget_applies(setup, db):
    from models.llm import LlmSettings
    _, provider, assessment, token = setup
    settings = db.get(LlmSettings, 1)
    settings.default_budget_usd = Decimal("0")
    db.commit()
    resp = await call("POST", "/llm/v1/messages", token, content=body())
    assert_anthropic_error(resp, 429, "rate_limit_error")
    assert provider.requests == []


async def test_unknown_price_counts_against_the_token_cap(make, fake_provider, db):
    make.llm_provider("deepinfra", agent_model="zai-org/GLM-4.6", retest_model=None)
    assessment = make.assessment()
    token = make.gateway_token(assessment)
    db.add(LlmAssessmentPolicy(assessment_id=assessment.id, budget_tokens=30_000))
    db.commit()
    fake_provider.on("/anthropic/v1/messages",
                     lambda r: stream_response(message_stream(model="zai-org/GLM-4.6")))
    assert (await call("POST", "/llm/v1/messages", token, content=body("zai-org/GLM-4.6"))).status_code == 200
    [row] = usage_rows(db, assessment.id)
    assert row.cost_usd is None and row.price_source is None  # 33,042 tokens at unknown price
    refused = await call("POST", "/llm/v1/messages", token, content=body("zai-org/GLM-4.6"))
    assert_anthropic_error(refused, 429, "rate_limit_error")
    assert "token cap" in refused.json()["error"]["message"]


async def test_manual_price_turns_tokens_into_dollars(make, fake_provider, db):
    make.llm_provider("deepinfra", agent_model="zai-org/GLM-4.6", retest_model=None,
                      manual_prices={"zai-org/GLM-4.6": {"input": 0.5, "output": 2.0}})
    assessment = make.assessment()
    token = make.gateway_token(assessment)
    fake_provider.on("/anthropic/v1/messages",
                     lambda r: stream_response(message_stream(model="zai-org/GLM-4.6")))
    await call("POST", "/llm/v1/messages", token, content=body("zai-org/GLM-4.6"))
    [row] = usage_rows(db, assessment.id)
    assert row.price_source == "manual"
    # Cache tokens without a manual cache price are billed at the input price.
    assert row.cost_usd == Decimal("0.016584")  # (33000 * 0.5 + 42 * 2) / 1e6


# --- count_tokens and models ------------------------------------------------------

async def test_count_tokens_is_relayed(setup, db):
    _, provider, assessment, token = setup
    provider.on("/v1/messages/count_tokens", httpx.Response(200, json={"input_tokens": 1234}))
    resp = await call("POST", "/llm/v1/messages/count_tokens?beta=true", token,
                      content=json.dumps({"model": "claude-haiku-5-5", "messages": []}))
    assert resp.status_code == 200 and resp.json() == {"input_tokens": 1234}
    assert provider.requests[0].headers["x-api-key"] == PROVIDER_KEY
    assert usage_rows(db, assessment.id) == []  # free: not metered


async def test_count_tokens_404_when_the_provider_lacks_it(setup, db):
    _, provider, _, token = setup
    count = json.dumps({"model": "claude-haiku-5-5", "messages": []})
    resp = await call("POST", "/llm/v1/messages/count_tokens", token, content=count)
    assert_anthropic_error(resp, 404, "not_found_error")  # upstream 404
    db.query(LlmProvider).update({"count_tokens_supported": False})
    db.commit()
    provider.requests.clear()
    resp = await call("POST", "/llm/v1/messages/count_tokens", token, content=count)
    assert_anthropic_error(resp, 404, "not_found_error")
    assert provider.requests == []  # known unsupported: not even asked


async def test_count_tokens_still_works_over_budget(setup, db):
    _, provider, assessment, token = setup
    db.add(LlmAssessmentPolicy(assessment_id=assessment.id, budget_usd=Decimal("0")))
    db.commit()
    provider.on("/v1/messages/count_tokens", httpx.Response(200, json={"input_tokens": 9}))
    resp = await call("POST", "/llm/v1/messages/count_tokens", token,
                      content=json.dumps({"model": "claude-haiku-5-5", "messages": []}))
    assert resp.status_code == 200


async def test_models_lists_the_assessment_models(setup):
    _, _, _, token = setup
    resp = await call("GET", "/llm/v1/models?limit=1000", token)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert [m["id"] for m in data] == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    assert data[0]["display_name"] == "Claude Haiku 5.5"
    assert data[0]["description"] == "AIDA agents model"
    one = await call("GET", "/llm/v1/models/claude-sonnet-5-5", token)
    assert one.json()["id"] == "claude-sonnet-5-5"
    assert (await call("GET", "/llm/v1/models/claude-opus-5-5", token)).status_code == 404
    assert (await call("GET", "/llm/v1/models")).status_code == 401


# --- in the real app ----------------------------------------------------------------

async def test_main_app_routes_llm_past_the_api_middlewares(setup):
    """No request logger (X-Request-ID), CORS or rate limiter around the gateway."""
    from main import app

    _, _, _, token = setup
    transport = httpx.ASGITransport(app=app, client=(AGENT_NET, 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://aida-backend:8000") as client:
        resp = await client.post("/llm/v1/messages", content=body(),
                                 headers={"authorization": f"Bearer {token}",
                                          "origin": "http://localhost:5173"})
        api = await client.get("/health")
    assert resp.status_code == 200 and resp.content == message_stream()
    assert "x-request-id" not in resp.headers
    assert "access-control-allow-origin" not in resp.headers
    assert "x-request-id" in api.headers  # the API itself still goes through them

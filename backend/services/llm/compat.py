"""
Compatibility test behind the "Test" button of Settings › AI, and the
provider's model list.

The test calls the provider directly with the stored key, the way the gateway
will: a streamed message that must come back with a tool call, a
count_tokens call, and the model list. Each check becomes a badge.
"""
import json
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from services.llm.pricing import parse_openrouter_pricing, price_summary
from services.llm.providers import ANTHROPIC_VERSION, auth_headers, is_claude_model, upstream_url
from services.llm.usage import StreamMeter, Usage

TEST_TOOL = {
    "name": "aida_ping",
    "description": "Connectivity check. Call it with the value you were given.",
    "input_schema": {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
    },
}
TEST_MESSAGES = [{
    "role": "user",
    "content": "Automated connectivity check: call the aida_ping tool with value \"aida\". "
               "Do not write any text.",
}]
# Room for a short thought before the tool call on always-thinking models.
TEST_MAX_TOKENS = 2048


def _headers(auth_type: str, api_key: str) -> Dict[str, str]:
    return {
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": "application/json",
        "accept-encoding": "identity",
        **auth_headers(auth_type, api_key),
    }


def _error_message(body: bytes, api_key: str) -> str:
    """The provider's error message, without the key should it echo it back."""
    text = body.decode("utf-8", errors="replace")
    try:
        payload = json.loads(text)
        err = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(err, dict) and err.get("message"):
            text = str(err["message"])
        elif isinstance(err, str):
            text = err
    except ValueError:
        pass
    if api_key:
        text = text.replace(api_key, "***")
    return text.strip()[:300] or "no details"


def make_check(id_: str, label: str, status: str, detail: str) -> Dict[str, str]:
    return {"id": id_, "label": label, "status": status, "detail": detail}


async def run_compat_test(client: httpx.AsyncClient, base_url: str, auth_type: str,
                          api_key: str, model: str) -> Dict[str, Any]:
    headers = _headers(auth_type, api_key)
    checks: List[Dict[str, str]] = []

    # 1. Streamed message with a tool call: what every agent turn needs.
    meter = StreamMeter()
    stream_status: Optional[int] = None
    stream_error: Optional[str] = None
    started = time.monotonic()
    first_byte_ms: Optional[int] = None
    body = {"model": model, "max_tokens": TEST_MAX_TOKENS, "stream": True,
            "tools": [TEST_TOOL], "tool_choice": {"type": "auto"}, "messages": TEST_MESSAGES}
    try:
        async with client.stream("POST", upstream_url(base_url, "/v1/messages"),
                                 headers={**headers, "accept": "text/event-stream"},
                                 content=json.dumps(body), timeout=90.0) as resp:
            stream_status = resp.status_code
            if resp.status_code == 200 and resp.headers.get("content-type", "").startswith("text/event-stream"):
                async for chunk in resp.aiter_bytes():
                    if first_byte_ms is None:
                        first_byte_ms = int((time.monotonic() - started) * 1000)
                    meter.feed(chunk)
            else:
                stream_error = f"HTTP {resp.status_code}: {_error_message(await resp.aread(), api_key)}"
    except httpx.HTTPError as exc:
        stream_error = f"{type(exc).__name__}: could not reach {base_url}"

    if stream_error:
        checks.append(make_check("stream", "Streaming", "fail", stream_error))
        checks.append(make_check("tool_use", "Tool use", "fail", "not tested: the message failed"))
    elif not (meter.started and meter.finished):
        checks.append(make_check("stream", "Streaming", "fail",
                             "the stream ended before message_stop"))
        checks.append(make_check("tool_use", "Tool use", "fail", "not tested: incomplete stream"))
    else:
        detail = f"first event after {first_byte_ms} ms" if first_byte_ms is not None else "ok"
        checks.append(make_check("stream", "Streaming", "ok", detail))
        if TEST_TOOL["name"] in meter.tool_names:
            checks.append(make_check("tool_use", "Tool use", "ok", "the model called the test tool"))
        else:
            got = ", ".join(meter.block_types) or "nothing"
            checks.append(make_check("tool_use", "Tool use", "fail",
                                 f"no tool call (got: {got}; stop reason: {meter.stop_reason})"))

    # 2. Token counting: optional; without it the agent estimates its context.
    count_supported: Optional[bool] = None
    try:
        resp = await client.post(
            upstream_url(base_url, "/v1/messages/count_tokens"), headers=headers,
            content=json.dumps({"model": model, "tools": [TEST_TOOL], "messages": TEST_MESSAGES}),
            timeout=30.0)
        if resp.status_code == 200 and isinstance(resp.json().get("input_tokens"), int):
            count_supported = True
            checks.append(make_check("count_tokens", "Token counting", "ok",
                                 f"{resp.json()['input_tokens']} input tokens"))
        elif resp.status_code in (404, 405, 501):
            count_supported = False
            checks.append(make_check("count_tokens", "Token counting", "warn",
                                 "not offered by this provider: context size will be estimated"))
        else:
            checks.append(make_check("count_tokens", "Token counting", "fail",
                                 f"HTTP {resp.status_code}: {_error_message(resp.content, api_key)}"))
    except (httpx.HTTPError, ValueError) as exc:
        checks.append(make_check("count_tokens", "Token counting", "fail", type(exc).__name__))

    # 3. Model list.
    models_ok = False
    try:
        listed = await list_models(client, base_url, auth_type, api_key)
        models_ok = True
        found = any(m["id"].lower() == model.lower() for m in listed)
        checks.append(make_check("models", "Model list", "ok" if found else "warn",
                             f"{len(listed)} models" + ("" if found else f", {model} not among them")))
    except ProviderError as exc:
        checks.append(make_check("models", "Model list", "fail", str(exc)))

    if not is_claude_model(model):
        checks.append(make_check("experimental", "Experimental", "warn",
                             "not a Claude model: agents may misbehave; Anthropic doesn't support "
                             "it with Claude Agent"))

    stream_ok = all(c["status"] == "ok" for c in checks if c["id"] in ("stream", "tool_use"))
    return {
        "model": model,
        "ok": stream_ok,
        "checks": checks,
        "count_tokens_supported": count_supported,
        "models_listed": models_ok,
        "tested_at": datetime.now(timezone.utc).isoformat(),
        "usage": meter.final_usage() if meter.started else Usage(),
        "response_model": meter.response_model,
        "stream_status": stream_status,
    }


class ProviderError(Exception):
    pass


async def list_models(client: httpx.AsyncClient, base_url: str, auth_type: str,
                      api_key: str) -> List[Dict[str, Any]]:
    """The provider's models, normalized: id, display_name, experimental, price."""
    try:
        resp = await client.get(upstream_url(base_url, "/v1/models", "limit=1000"),
                                headers=_headers(auth_type, api_key), timeout=30.0)
    except httpx.HTTPError as exc:
        raise ProviderError(f"{type(exc).__name__}: could not reach {base_url}") from exc
    if resp.status_code != 200:
        raise ProviderError(f"HTTP {resp.status_code}: {_error_message(resp.content, api_key)}")
    try:
        data = resp.json().get("data")
    except (ValueError, AttributeError) as exc:
        raise ProviderError("the model list is not JSON") from exc
    if not isinstance(data, list):
        raise ProviderError("the model list has no data array")
    models = []
    for entry in data:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        price = parse_openrouter_pricing(entry["pricing"]) if isinstance(entry.get("pricing"), dict) else None
        models.append({
            "id": entry["id"],
            "display_name": entry.get("display_name") or entry.get("name") or entry["id"],
            "experimental": not is_claude_model(entry["id"]),
            "price": price_summary(price),
        })
    # Claude models first, then by id.
    models.sort(key=lambda m: (m["experimental"], m["id"]))
    return models

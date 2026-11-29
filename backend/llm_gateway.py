"""
LLM gateway: an Anthropic Messages endpoint for agent containers, at /llm.

An agent container is started with

    ANTHROPIC_BASE_URL=http://aida-backend:8000/llm
    ANTHROPIC_AUTH_TOKEN=aida_gw_...   # its own token, bound to its assessment
    ANTHROPIC_API_KEY=                 # empty

and never sees the provider key: the gateway swaps the token for the real key
(in the header the provider expects) on the way out.

Routes: POST /llm/v1/messages (with or without ?beta=true),
POST /llm/v1/messages/count_tokens, GET /llm/v1/models, HEAD /llm/api/hello.

It is a transparent relay, per Claude Code's gateway compatibility guide:
- anthropic-* request headers and the request body go upstream unchanged;
- the SSE stream is relayed chunk by chunk as it arrives, pings included;
- upstream errors keep their status and body, retry-after is sent as whole
  seconds, x-should-retry and anthropic-ratelimit-* are passed through.
On the way it refuses a model outside the assessment's list (it never rewrites
one), refuses the next call once the assessment's hard budget is reached, and
records one usage row per call, read from message_start / message_delta.

It runs as its own ASGI app, in front of the API middlewares: the request
logger and the rate limiter must not wrap long-lived streams.
"""
import email.utils
import json
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from auth import _ip_matches_policy
from database import SessionLocal
from models.llm import LlmUsage
from services.llm import policy as llm_policy
from services.llm.policy import GatewayContext, GatewayRefusal, ModelListing
from services.llm.pricing import ANTHROPIC_PRICES, compute_cost, resolve_price
from services.llm.providers import ANTHROPIC_VERSION, auth_headers, normalize_model, upstream_url
from services.llm.http import upstream_client as _upstream
from services.llm.usage import StreamMeter, Usage, usage_from_message
from utils.logger import get_logger

logger = get_logger(__name__)

PREFIX = "/llm"
MAX_BODY_BYTES = 64 * 1024 * 1024
# Request headers sent upstream besides anthropic-*. The credential headers
# are rebuilt; x-claude-code-* and the SDK's x-stainless-* stay here.
_FORWARD_REQUEST_HEADERS = ("content-type", "accept", "user-agent", "x-app")
_PASS_RESPONSE_HEADERS = ("content-type", "request-id", "x-request-id", "x-should-retry",
                          "retry-after-ms")


# --- helpers ---------------------------------------------------------------------

def anthropic_error(status: int, error_type: str, message: str,
                    retry: Optional[bool] = False) -> Response:
    """An error in the Messages API format. retry=False adds x-should-retry: false."""
    headers = {} if retry is None else {"x-should-retry": "true" if retry else "false"}
    body = {"type": "error", "error": {"type": error_type, "message": message}}
    return Response(json.dumps(body), status_code=status, media_type="application/json",
                    headers=headers)


def _gateway_token(request: Request) -> Optional[str]:
    """Accept the token as Authorization: Bearer (ANTHROPIC_AUTH_TOKEN) or x-api-key."""
    bearer = ""
    auth = request.headers.get("authorization", "")
    if auth[:7].lower() == "bearer ":
        bearer = auth[7:].strip()
    api_key = request.headers.get("x-api-key", "").strip()
    for candidate in (bearer, api_key):
        if llm_policy.looks_like_token(candidate):
            return candidate
    return bearer or api_key or None


def _client_refusal(request: Request) -> Optional[Response]:
    # Same rule as agent MCP keys: agent containers come from a Docker bridge.
    host = request.client.host if request.client else None
    if not _ip_matches_policy(host, "lan"):
        return anthropic_error(403, "permission_error",
                               "The AIDA gateway only accepts private network clients.")
    return None


def retry_after_seconds(value: str) -> Optional[int]:
    """retry-after as whole seconds (Claude Code ignores HTTP dates)."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        return max(0, math.ceil(float(value)))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0, math.ceil((when - datetime.now(timezone.utc)).total_seconds()))


def _response_headers(upstream: httpx.Response) -> List[Tuple[str, str]]:
    headers = []
    for name, value in upstream.headers.multi_items():
        name = name.lower()
        if name in _PASS_RESPONSE_HEADERS or name.startswith("anthropic-ratelimit-"):
            headers.append((name, value))
        elif name == "retry-after":
            seconds = retry_after_seconds(value)
            if seconds is not None:
                headers.append(("retry-after", str(seconds)))
    return headers


def _upstream_request_headers(request: Request, ctx: GatewayContext) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for name in request.headers.keys():
        if name in headers:
            continue
        if name.startswith("anthropic-") or name in _FORWARD_REQUEST_HEADERS:
            # Repeated headers (rare) are joined, as HTTP allows.
            headers[name] = ", ".join(request.headers.getlist(name))
    headers.setdefault("anthropic-version", ANTHROPIC_VERSION)
    # The relayed bytes are parsed for usage: no compression upstream.
    headers["accept-encoding"] = "identity"
    headers.update(auth_headers(ctx.auth_type, ctx.api_key))
    return headers


def _clip(value: Optional[str], size: int = 128) -> Optional[str]:
    return value[:size] if value else None


@dataclass
class CallMeta:
    model: Optional[str]
    stream: bool
    session_id: Optional[str]
    agent_id: Optional[str]
    request_class: Optional[str]
    started: float


def _call_meta(request: Request, model: Optional[str], stream: bool) -> CallMeta:
    h = request.headers
    return CallMeta(
        model=_clip(model, 200), stream=stream,
        session_id=_clip(h.get("x-claude-code-session-id")),
        agent_id=_clip(h.get("x-claude-code-agent-id")),
        request_class=_clip(h.get("x-claude-code-request-class"), 32),
        started=time.monotonic(),
    )


def _error_type(body: bytes) -> Optional[str]:
    try:
        err = json.loads(body).get("error")
        return err.get("type") if isinstance(err, dict) else None
    except (ValueError, AttributeError):
        return None


def _no_duplicate_keys(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


async def _read_json_body(request: Request) -> "Tuple[bytes, dict] | Response":
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return anthropic_error(413, "request_too_large", "Request exceeds the gateway's size limit.")
    try:
        # The body is forwarded as is, so it must read the same here and
        # upstream: with a repeated "model" key, parsers may keep either one.
        payload = json.loads(body, object_pairs_hook=_no_duplicate_keys)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return anthropic_error(400, "invalid_request_error",
                               "The request body must be a JSON object without repeated keys.")
    return body, payload


# --- metering ----------------------------------------------------------------

def _record(ctx: "GatewayContext | GatewayRefusal", meta: CallMeta, *, status: int,
            usage: Optional[Usage] = None, response_model: Optional[str] = None,
            error_type: Optional[str] = None, complete: bool = True,
            request_id: Optional[str] = None) -> None:
    """Write the call's usage row (runs in a worker thread)."""
    usage = usage or Usage()
    cost: Optional[Decimal] = Decimal("0")
    price_source = None
    if status == 200:
        kind = ctx.provider_kind
        manual = ctx.manual_prices if isinstance(ctx, GatewayContext) else None
        price = resolve_price(kind, manual, response_model, meta.model)
        cost = compute_cost(price, usage) if price else None
        price_source = price.source if price else None
    duration_ms = int((time.monotonic() - meta.started) * 1000)
    row = LlmUsage(
        assessment_id=ctx.assessment_id, token_id=ctx.token_id, source="gateway",
        provider=ctx.provider_kind, session_id=meta.session_id, agent_id=meta.agent_id,
        request_class=meta.request_class, model=meta.model,
        response_model=_clip(response_model, 200), stream=meta.stream, status_code=status,
        error_type=_clip(error_type, 64),
        input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
        cache_creation_input_tokens=usage.cache_creation_input_tokens,
        cache_creation_1h_input_tokens=usage.cache_creation_1h_input_tokens,
        cache_read_input_tokens=usage.cache_read_input_tokens,
        web_search_requests=usage.web_search_requests, cost_usd=cost,
        price_source=price_source, complete=complete, duration_ms=duration_ms,
        upstream_request_id=_clip(request_id),
    )
    try:
        with SessionLocal() as db:
            db.add(row)
            db.commit()
    except Exception as exc:  # metering must never break the relayed response
        logger.error("Could not record LLM usage", error=str(exc), assessment_id=ctx.assessment_id)
    logger.info(
        "LLM gateway call", assessment_id=ctx.assessment_id, provider=ctx.provider_kind,
        model=meta.model, status=status, stream=meta.stream, error=error_type,
        usage_in=usage.input_tokens, usage_out=usage.output_tokens,
        usage_cache_read=usage.cache_read_input_tokens,
        usage_cache_write=usage.cache_creation_input_tokens,
        cost_usd=str(cost) if cost is not None else None, complete=complete,
        duration_ms=duration_ms, session=meta.session_id, agent=meta.agent_id,
    )


def _resolve(token: str, model: Optional[str], check_budget: bool):
    with SessionLocal() as db:
        return llm_policy.resolve_call(db, token, model, check_budget)


def _list_models(token: str):
    with SessionLocal() as db:
        return llm_policy.resolve_models_listing(db, token)


async def _refuse(refusal: GatewayRefusal, meta: Optional[CallMeta]) -> Response:
    if meta is not None and refusal.assessment_id is not None:
        # The token was valid: keep a trace of what the assessment was refused.
        await run_in_threadpool(_record, refusal, meta, status=refusal.status,
                                error_type=refusal.error_type)
    return anthropic_error(refusal.status, refusal.error_type, refusal.message)


async def _send(request: Request, ctx: GatewayContext, path: str, body: bytes) -> httpx.Response:
    upstream_req = _upstream().build_request(
        "POST", upstream_url(ctx.base_url, path, request.url.query),
        headers=_upstream_request_headers(request, ctx), content=body,
    )
    return await _upstream().send(upstream_req, stream=True)


def _unreachable(ctx: GatewayContext, exc: Exception) -> Response:
    # No x-should-retry: the client's usual retry with backoff applies.
    logger.warning("LLM provider unreachable", provider=ctx.provider_kind,
                   error=type(exc).__name__)
    status = 504 if isinstance(exc, httpx.TimeoutException) else 502
    return anthropic_error(status, "api_error",
                           f"AIDA gateway could not reach the provider ({type(exc).__name__}).",
                           retry=None)


class _SSERelay(Response):
    """Relays an upstream SSE response chunk by chunk, metering it on the way.

    A Response subclass so FastAPI hands it to the server as is; it writes the
    ASGI messages itself instead of using StreamingResponse, to know whether
    the client left before the end and to always close the upstream stream.
    """

    def __init__(self, upstream: httpx.Response, ctx: GatewayContext, meta: CallMeta):
        self.status_code = 200
        self.background = None
        self.upstream, self.ctx, self.meta = upstream, ctx, meta
        self.raw_headers = [(k.encode("latin-1"), v.encode("latin-1"))
                            for k, v in _response_headers(upstream)]

    async def __call__(self, scope, receive, send) -> None:
        meter = StreamMeter()
        client_gone = False
        body_sent = False
        upstream_error: Optional[str] = None
        try:
            async with anyio.create_task_group() as tg:
                async def watch_disconnect() -> None:
                    # Servers also report http.disconnect once the response is
                    # complete; only an earlier one means the client left.
                    nonlocal client_gone
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            client_gone = not body_sent
                            tg.cancel_scope.cancel()
                            return

                tg.start_soon(watch_disconnect)
                await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
                try:
                    async for chunk in self.upstream.aiter_bytes():
                        meter.feed(chunk)
                        await send({"type": "http.response.body", "body": chunk, "more_body": True})
                except httpx.HTTPError as exc:
                    # Ending the body without message_stop tells the client the
                    # connection dropped, so it retries as it would for Anthropic.
                    upstream_error = type(exc).__name__
                body_sent = True
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                tg.cancel_scope.cancel()
        except OSError:  # the server reports a client that went away (ASGI 2.4)
            client_gone = True
        finally:
            with anyio.CancelScope(shield=True):
                # Closing the upstream response stops the generation (and its cost).
                await self.upstream.aclose()
                complete = meter.finished and not client_gone and upstream_error is None
                error = meter.error_type or upstream_error or ("client_disconnected" if client_gone else None)
                await anyio.to_thread.run_sync(lambda: _record(
                    self.ctx, self.meta, status=200, usage=meter.final_usage(),
                    response_model=meter.response_model, error_type=error, complete=complete,
                    request_id=self.upstream.headers.get("request-id"),
                ))


# --- the app ---------------------------------------------------------------------

gateway_app = FastAPI(title="AIDA LLM gateway", docs_url=None, redoc_url=None, openapi_url=None)


@gateway_app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
    error_type = {404: "not_found_error", 405: "invalid_request_error"}.get(exc.status_code, "api_error")
    return anthropic_error(exc.status_code, error_type, str(exc.detail))


@gateway_app.exception_handler(Exception)
async def _unexpected(request: Request, exc: Exception) -> Response:
    logger.error("LLM gateway error", error=str(exc), error_class=type(exc).__name__)
    return anthropic_error(500, "api_error", "AIDA gateway internal error.", retry=None)


@gateway_app.api_route(PREFIX + "/api/hello", methods=["GET", "HEAD"])
async def hello() -> Response:
    """Claude Code's connection-warming probe."""
    return Response(status_code=200)


@gateway_app.post(PREFIX + "/v1/messages")
async def messages(request: Request) -> Response:
    refused = _client_refusal(request)
    if refused:
        return refused
    token = _gateway_token(request)
    if not token:
        return anthropic_error(401, "authentication_error",
                               "Missing AIDA gateway token (Authorization: Bearer or x-api-key).")
    parsed = await _read_json_body(request)
    if isinstance(parsed, Response):
        return parsed
    body, payload = parsed
    model = payload.get("model") if isinstance(payload.get("model"), str) else None
    meta = _call_meta(request, model, payload.get("stream") is True)

    ctx = await run_in_threadpool(_resolve, token, model, True)
    if isinstance(ctx, GatewayRefusal):
        return await _refuse(ctx, meta)
    try:
        upstream = await _send(request, ctx, "/v1/messages", body)
    except httpx.HTTPError as exc:
        await run_in_threadpool(_record, ctx, meta, status=502, error_type=type(exc).__name__)
        return _unreachable(ctx, exc)

    content_type = upstream.headers.get("content-type", "")
    if upstream.status_code == 200 and content_type.startswith("text/event-stream"):
        return _SSERelay(upstream, ctx, meta)

    # Errors and non-streamed messages are small: read, meter, pass through.
    try:
        content = await upstream.aread()
    except httpx.HTTPError as exc:
        await run_in_threadpool(_record, ctx, meta, status=502, error_type=type(exc).__name__)
        return _unreachable(ctx, exc)
    finally:
        await upstream.aclose()
    if upstream.status_code == 200:
        usage, response_model = usage_from_message(content)
        await run_in_threadpool(_record, ctx, meta, status=200, usage=usage,
                                response_model=response_model,
                                request_id=upstream.headers.get("request-id"))
    else:
        await run_in_threadpool(_record, ctx, meta, status=upstream.status_code,
                                error_type=_error_type(content),
                                request_id=upstream.headers.get("request-id"))
    return Response(content, status_code=upstream.status_code,
                    headers=dict(_response_headers(upstream)))


@gateway_app.post(PREFIX + "/v1/messages/count_tokens")
async def count_tokens(request: Request) -> Response:
    """Relayed when the provider has it; 404 otherwise, and Claude Code estimates."""
    refused = _client_refusal(request)
    if refused:
        return refused
    token = _gateway_token(request)
    if not token:
        return anthropic_error(401, "authentication_error",
                               "Missing AIDA gateway token (Authorization: Bearer or x-api-key).")
    parsed = await _read_json_body(request)
    if isinstance(parsed, Response):
        return parsed
    body, payload = parsed
    model = payload.get("model") if isinstance(payload.get("model"), str) else None

    # Token counting is free: no budget check, no usage row.
    ctx = await run_in_threadpool(_resolve, token, model, False)
    if isinstance(ctx, GatewayRefusal):
        return anthropic_error(ctx.status, ctx.error_type, ctx.message)
    not_supported = anthropic_error(
        404, "not_found_error", "count_tokens is not supported by this provider.")
    if ctx.count_tokens_supported is False:
        return not_supported
    try:
        upstream = await _send(request, ctx, "/v1/messages/count_tokens", body)
    except httpx.HTTPError as exc:
        return _unreachable(ctx, exc)
    try:
        content = await upstream.aread()
    except httpx.HTTPError as exc:
        return _unreachable(ctx, exc)
    finally:
        await upstream.aclose()
    if upstream.status_code in (404, 405, 501):
        return not_supported
    return Response(content, status_code=upstream.status_code,
                    headers=dict(_response_headers(upstream)))


def display_name(model: str) -> str:
    """claude-opus-5-5 -> Claude Opus 5.5; other ids are shown as they are."""
    m = normalize_model(model)
    if m in ANTHROPIC_PRICES:
        parts = m.split("-")
        return " ".join([parts[0].capitalize(), parts[1].capitalize(), ".".join(parts[2:])])
    return model


def _model_entry(model: str, listing: ModelListing) -> dict:
    roles = [role for role, value in (("agents", listing.agent_model), ("retest", listing.retest_model))
             if value and normalize_model(value) == normalize_model(model)]
    return {
        "type": "model",
        "id": model,
        "display_name": display_name(model),
        "description": "AIDA " + (" and ".join(roles) + " model" if roles else "allowed model"),
        "created_at": "2026-01-01T00:00:00Z",
    }


async def _allowed_models(request: Request) -> "ModelListing | Response":
    refused = _client_refusal(request)
    if refused:
        return refused
    token = _gateway_token(request)
    if not token:
        return anthropic_error(401, "authentication_error", "Missing AIDA gateway token.")
    result = await run_in_threadpool(_list_models, token)
    if isinstance(result, GatewayRefusal):
        return anthropic_error(result.status, result.error_type, result.message)
    return result


@gateway_app.get(PREFIX + "/v1/models")
async def list_models(request: Request) -> Response:
    """The assessment's allowed models (Claude Code model discovery)."""
    listing = await _allowed_models(request)
    if isinstance(listing, Response):
        return listing
    data = [_model_entry(m, listing) for m in listing.allowed_models]
    return JSONResponse({
        "data": data, "has_more": False,
        "first_id": data[0]["id"] if data else None,
        "last_id": data[-1]["id"] if data else None,
    })


@gateway_app.get(PREFIX + "/v1/models/{model_id:path}")
async def get_model(model_id: str, request: Request) -> Response:
    listing = await _allowed_models(request)
    if isinstance(listing, Response):
        return listing
    for m in listing.allowed_models:
        if normalize_model(m) == normalize_model(model_id):
            return JSONResponse(_model_entry(m, listing))
    return anthropic_error(404, "not_found_error", f"model: {model_id}")


@gateway_app.api_route(PREFIX + "/{path:path}",
                       methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
async def not_found(path: str) -> Response:
    return anthropic_error(404, "not_found_error", f"Not found: {PREFIX}/{path}")


class LLMGatewayRouter:
    """ASGI middleware: hand /llm/* to the gateway app, everything else to the API.

    Added last in main.py so it is the outermost user middleware: gateway
    streams skip the request logger, CORS and the rate limiter.
    """

    def __init__(self, app, gateway=None):
        self.app = app
        self.gateway = gateway or gateway_app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and (scope["path"] == PREFIX or scope["path"].startswith(PREFIX + "/")):
            await self.gateway(scope, receive, send)
            return
        await self.app(scope, receive, send)

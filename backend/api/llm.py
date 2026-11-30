"""
Settings › AI and the gateway's control API (admin only, under /api/llm).

- providers: profile per provider kind; the API key is write-only (encrypted,
  never returned, even in part, nor logged);
- settings: active provider and default budgets;
- assessment policies: allowed models and hard budget per assessment;
- tokens: the per-container gateway tokens (minted for agent containers,
  revocable; the plaintext is returned once, at creation);
- usage: what each assessment has spent.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from auth import get_current_user
from database import SessionLocal, get_db
from models.assessment import Assessment
from models.llm import LlmAssessmentPolicy, LlmGatewayToken, LlmProvider, LlmUsage
from models.user import User
from services.llm import compat
from services.llm.crypto import SecretDecryptionError, decrypt_secret, encrypt_secret
from services.llm.http import upstream_client
from services.llm.policy import (
    assessment_spend, effective_policy, get_provider, get_settings, mint_token,
)
from services.llm.pricing import compute_cost, price_summary, resolve_price
from services.llm.providers import AUTH_TYPES, PRESETS, is_claude_model, validate_base_url
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/llm", tags=["llm"])

MAX_KEY_LENGTH = 1000
MAX_MODEL_LENGTH = 200


# --- schemas ---------------------------------------------------------------

class ManualPrice(BaseModel):
    input: float = Field(..., ge=0, le=10_000)
    output: float = Field(..., ge=0, le=10_000)
    cache_read: Optional[float] = Field(None, ge=0, le=10_000)
    cache_write: Optional[float] = Field(None, ge=0, le=10_000)


class ProviderUpdate(BaseModel):
    # Write-only. Omitted or null: keep the stored key.
    api_key: Optional[str] = None
    base_url: Optional[str] = None      # custom provider only
    auth_type: Optional[str] = None     # custom provider only
    assistant_model: Optional[str] = None
    agent_model: Optional[str] = None
    retest_model: Optional[str] = None
    manual_prices: Optional[Dict[str, ManualPrice]] = None


class SettingsUpdate(BaseModel):
    active_provider: Optional[str] = None
    default_budget_usd: Optional[float] = Field(None, ge=0, le=1_000_000)
    default_budget_tokens: Optional[int] = Field(None, ge=0, le=10**12)
    # Workers a session's lead may run at once (services/agentd/agents.py).
    max_workers: Optional[int] = Field(None, ge=1, le=10)
    # Sessions of an assessment running at once (services/agentd/sessions.py).
    max_sessions: Optional[int] = Field(None, ge=1, le=5)
    # The model's context window in tokens; 0 goes back to the known value.
    context_window: Optional[int] = Field(None, ge=0, le=10_000_000)


class TestRequest(BaseModel):
    model: Optional[str] = None  # default: the agents model


class PolicyUpdate(BaseModel):
    # null: back to the defaults (provider's agents + retest models, default budgets)
    allowed_models: Optional[List[str]] = None
    budget_usd: Optional[float] = Field(None, ge=0, le=1_000_000)
    budget_tokens: Optional[int] = Field(None, ge=0, le=10**12)


class TokenCreate(BaseModel):
    assessment_id: int
    name: str = Field("agent", min_length=1, max_length=100)
    expires_in_hours: Optional[int] = Field(None, ge=1, le=24 * 365)
    # One container per assessment: revoke the assessment's other tokens.
    revoke_existing: bool = False


class TokenRevokeAll(BaseModel):
    assessment_id: int


# --- helpers ---------------------------------------------------------------

def _kind(kind: str) -> str:
    if kind not in PRESETS:
        raise HTTPException(status_code=404, detail=f"Unknown provider '{kind}'")
    return kind


def _clean_model(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = value.strip()
    if len(value) > MAX_MODEL_LENGTH:
        raise HTTPException(status_code=400, detail="Model name is too long")
    return value or None


def _clean_key(value: str) -> str:
    """Validate a pasted key without ever echoing it back."""
    value = value.strip()
    if not value:
        raise HTTPException(status_code=400, detail="The API key is empty")
    if len(value) > MAX_KEY_LENGTH:
        raise HTTPException(status_code=400, detail="The API key is too long")
    if any(c.isspace() or not c.isprintable() for c in value):
        raise HTTPException(status_code=400, detail="The API key contains spaces or invalid characters")
    return value


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def _provider_view(kind: str, row: Optional[LlmProvider]) -> Dict[str, Any]:
    preset = PRESETS[kind]
    models = {
        "assistant_model": row.assistant_model if row else None,
        "agent_model": row.agent_model if row else None,
        "retest_model": row.retest_model if row else None,
    }
    manual = (row.manual_prices or {}) if row else {}
    prices = {}
    for model in {m for m in models.values() if m}:
        prices[model] = price_summary(resolve_price(kind, manual, model))
    return {
        "kind": kind,
        "label": preset.label,
        "description": preset.description,
        "base_url": row.base_url if row else preset.base_url,
        "auth_type": row.auth_type if row else preset.auth_type,
        "editable_endpoint": kind == "custom",
        "pricing_source": preset.pricing,
        "has_key": bool(row and row.api_key_encrypted),
        "key_updated_at": _iso(row.key_updated_at) if row else None,
        **models,
        "experimental": {m: not is_claude_model(m) for m in models.values() if m},
        "model_prices": prices,
        "manual_prices": manual,
        "count_tokens_supported": row.count_tokens_supported if row else None,
        "last_test": row.last_test if row else None,
        "last_tested_at": _iso(row.last_tested_at) if row else None,
    }


def _settings_view(db: Session) -> Dict[str, Any]:
    settings = get_settings(db)
    rows = {r.kind: r for r in db.query(LlmProvider).all()}
    return {
        "active_provider": settings.active_provider,
        "default_budget_usd": float(settings.default_budget_usd),
        "default_budget_tokens": int(settings.default_budget_tokens),
        "max_workers": settings.max_workers if settings.max_workers is not None else 3,
        "max_sessions": settings.max_sessions if settings.max_sessions is not None else 2,
        "context_window": settings.context_window,
        "providers": [_provider_view(kind, rows.get(kind)) for kind in PRESETS],
    }


def _provider_key(row: Optional[LlmProvider]) -> str:
    if row is None or not row.api_key_encrypted:
        raise HTTPException(status_code=400, detail="Save an API key for this provider first")
    if row.kind == "custom" and not row.base_url:
        raise HTTPException(status_code=400, detail="Set the custom provider's base URL first")
    try:
        return decrypt_secret(row.api_key_encrypted)
    except SecretDecryptionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


# --- settings and providers ------------------------------------------------

@router.get("/settings")
def read_settings(db: Session = Depends(get_db)):
    return _settings_view(db)


@router.put("/settings")
def update_settings(payload: SettingsUpdate, db: Session = Depends(get_db)):
    settings = get_settings(db, create=True)
    fields = payload.model_fields_set
    if "active_provider" in fields:
        if payload.active_provider is not None:
            _kind(payload.active_provider)
            get_provider(db, payload.active_provider, create=True)
        settings.active_provider = payload.active_provider
    if payload.default_budget_usd is not None:
        settings.default_budget_usd = Decimal(str(payload.default_budget_usd))
    if payload.default_budget_tokens is not None:
        settings.default_budget_tokens = payload.default_budget_tokens
    if payload.max_workers is not None:
        settings.max_workers = payload.max_workers
    if payload.max_sessions is not None:
        settings.max_sessions = payload.max_sessions
    if payload.context_window is not None:
        settings.context_window = payload.context_window or None
    db.commit()
    return _settings_view(db)


@router.put("/providers/{kind}")
def update_provider(kind: str, payload: ProviderUpdate, db: Session = Depends(get_db)):
    kind = _kind(kind)
    row = get_provider(db, kind, create=True)
    fields = payload.model_fields_set
    if kind == "custom":
        if payload.base_url is not None:
            try:
                row.base_url = validate_base_url(payload.base_url)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        if payload.auth_type is not None:
            if payload.auth_type not in AUTH_TYPES:
                raise HTTPException(status_code=400, detail="auth_type must be x-api-key or bearer")
            row.auth_type = payload.auth_type
    elif payload.base_url is not None or payload.auth_type is not None:
        raise HTTPException(status_code=400,
                            detail="Only the custom provider's endpoint can be changed")
    for name in ("assistant_model", "agent_model", "retest_model"):
        if name in fields:
            setattr(row, name, _clean_model(getattr(payload, name)))
    if payload.manual_prices is not None:
        if len(payload.manual_prices) > 100:
            raise HTTPException(status_code=400, detail="Too many manual prices")
        row.manual_prices = {
            _clean_model(model): price.model_dump(exclude_none=True)
            for model, price in payload.manual_prices.items() if _clean_model(model)
        }
    if payload.api_key is not None:
        key = _clean_key(payload.api_key)
        row.api_key_encrypted = encrypt_secret(key)
        row.key_updated_at = datetime.now(timezone.utc)
        # A new key may reach another account: test results no longer apply.
        row.last_test = None
        row.last_tested_at = None
        row.count_tokens_supported = None
    db.commit()
    logger.info("LLM provider updated", provider=kind, key_changed=payload.api_key is not None)
    return _settings_view(db)


@router.delete("/providers/{kind}/key")
def delete_provider_key(kind: str, db: Session = Depends(get_db)):
    row = get_provider(db, _kind(kind))
    if row is not None:
        row.api_key_encrypted = None
        row.key_updated_at = None
        row.last_test = None
        row.last_tested_at = None
        row.count_tokens_supported = None
        db.commit()
    logger.info("LLM provider key removed", provider=kind)
    return _settings_view(db)


@router.get("/providers/{kind}/models")
async def provider_models(kind: str, db: Session = Depends(get_db)):
    row = get_provider(db, _kind(kind))
    api_key = _provider_key(row)
    try:
        models = await compat.list_models(upstream_client(), row.base_url, row.auth_type, api_key)
    except compat.ProviderError as exc:
        raise HTTPException(status_code=502, detail=f"Could not list the models: {exc}")
    return {"provider": kind, "models": models}


@router.post("/providers/{kind}/test")
async def test_provider(kind: str, payload: TestRequest, db: Session = Depends(get_db)):
    """Streamed message with a tool call, count_tokens and model list, as badges."""
    kind = _kind(kind)
    row = get_provider(db, kind)
    api_key = _provider_key(row)
    model = _clean_model(payload.model) or row.agent_model
    if not model:
        raise HTTPException(status_code=400, detail="Choose the agents model first")
    result = await compat.run_compat_test(upstream_client(), row.base_url, row.auth_type,
                                          api_key, model)
    # Price lookups may fetch OpenRouter's list: off the event loop.
    return await run_in_threadpool(_store_test_result, kind, model, result)


def _store_test_result(kind: str, model: str, result: Dict[str, Any]) -> Dict[str, Any]:
    usage = result.pop("usage")
    response_model = result.pop("response_model")
    stream_status = result.pop("stream_status")
    with SessionLocal() as db:
        row = get_provider(db, kind)
        price = resolve_price(kind, row.manual_prices, response_model, model)
        cost = compute_cost(price, usage) if price else None
        if stream_status is not None:
            # The test is billed by the provider: meter it like any call.
            db.add(LlmUsage(
                source="test", provider=kind, model=model, response_model=response_model,
                stream=True, status_code=stream_status,
                input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                cache_creation_input_tokens=usage.cache_creation_input_tokens,
                cache_creation_1h_input_tokens=usage.cache_creation_1h_input_tokens,
                cache_read_input_tokens=usage.cache_read_input_tokens,
                cost_usd=cost if stream_status == 200 else Decimal("0"),
                price_source=price.source if price else None,
            ))
        result["price"] = price_summary(price)
        result["cost_usd"] = float(cost) if cost is not None and stream_status == 200 else None
        if not price:
            result["checks"].append(compat.make_check(
                "price", "Price unknown", "warn",
                "no price for this model: the token cap applies; set a manual price to use the "
                "$ budget"))
        row.last_test = result
        row.last_tested_at = datetime.now(timezone.utc)
        row.count_tokens_supported = result["count_tokens_supported"]
        db.commit()
    return result


# --- assessment policies -----------------------------------------------------

def _assessment(db: Session, assessment_id: int) -> Assessment:
    assessment = db.get(Assessment, assessment_id)
    if assessment is None:
        raise HTTPException(status_code=404, detail="Assessment not found")
    return assessment


def _policy_view(db: Session, assessment: Assessment) -> Dict[str, Any]:
    settings = get_settings(db)
    provider = get_provider(db, settings.active_provider) if settings.active_provider else None
    policy = effective_policy(db, assessment.id, provider, settings)
    spend = assessment_spend(db, assessment.id)
    return {
        "assessment_id": assessment.id,
        "assessment_name": assessment.name,
        "provider": provider.kind if provider else None,
        "agent_model": provider.agent_model if provider else None,
        "retest_model": provider.retest_model if provider else None,
        "allowed_models": policy.allowed_models,
        "models_overridden": policy.models_overridden,
        "budget_usd": float(policy.budget_usd) if policy.budget_usd is not None else None,
        "budget_tokens": policy.budget_tokens,
        "budget_overridden": policy.budget_overridden,
        "spent_usd": float(spend.usd),
        "unpriced_tokens": spend.unpriced_tokens,
        "calls": spend.calls,
    }


@router.get("/assessments/{assessment_id}/policy")
def read_policy(assessment_id: int, db: Session = Depends(get_db)):
    return _policy_view(db, _assessment(db, assessment_id))


@router.put("/assessments/{assessment_id}/policy")
def update_policy(assessment_id: int, payload: PolicyUpdate, db: Session = Depends(get_db)):
    assessment = _assessment(db, assessment_id)
    row = db.get(LlmAssessmentPolicy, assessment_id)
    if row is None:
        row = LlmAssessmentPolicy(assessment_id=assessment_id)
        db.add(row)
    fields = payload.model_fields_set
    if "allowed_models" in fields:
        models = [m for m in (_clean_model(x) for x in payload.allowed_models or []) if m]
        row.allowed_models = models or None
    if "budget_usd" in fields:
        row.budget_usd = Decimal(str(payload.budget_usd)) if payload.budget_usd is not None else None
    if "budget_tokens" in fields:
        row.budget_tokens = payload.budget_tokens
    db.commit()
    return _policy_view(db, assessment)


# --- usage -----------------------------------------------------------------------

@router.get("/usage/summary")
def usage_summary(db: Session = Depends(get_db)):
    tokens = (LlmUsage.input_tokens + LlmUsage.output_tokens
              + LlmUsage.cache_creation_input_tokens + LlmUsage.cache_read_input_tokens)
    rows = (
        db.query(
            LlmUsage.assessment_id, LlmUsage.source,
            func.count(LlmUsage.id).filter(LlmUsage.status_code == 200),
            func.coalesce(func.sum(LlmUsage.cost_usd), 0),
            func.coalesce(func.sum(tokens), 0),
            func.coalesce(func.sum(tokens).filter(LlmUsage.cost_usd.is_(None)), 0),
            func.count(LlmUsage.id).filter(LlmUsage.status_code != 200),
            func.max(LlmUsage.created_at),
        )
        .group_by(LlmUsage.assessment_id, LlmUsage.source)
        .all()
    )
    settings = get_settings(db)
    provider = get_provider(db, settings.active_provider) if settings.active_provider else None
    names = dict(db.query(Assessment.id, Assessment.name).all())
    out = []
    for assessment_id, source, calls, usd, total, unpriced, refused, last in rows:
        entry = {
            "assessment_id": assessment_id,
            "assessment_name": names.get(assessment_id) if assessment_id else None,
            "source": source,
            "calls": int(calls),
            "refused": int(refused),
            "spent_usd": float(usd),
            "tokens": int(total),
            "unpriced_tokens": int(unpriced),
            "last_call_at": _iso(last),
            "budget_usd": None,
            "budget_tokens": None,
        }
        if assessment_id is not None and assessment_id in names:
            policy = effective_policy(db, assessment_id, provider, settings)
            entry["budget_usd"] = float(policy.budget_usd) if policy.budget_usd is not None else None
            entry["budget_tokens"] = policy.budget_tokens
        out.append(entry)
    out.sort(key=lambda e: e["last_call_at"] or "", reverse=True)
    return {"assessments": out}


@router.get("/usage")
def usage_rows(assessment_id: Optional[int] = Query(None), limit: int = Query(100, ge=1, le=1000),
               db: Session = Depends(get_db)):
    query = db.query(LlmUsage)
    if assessment_id is not None:
        query = query.filter(LlmUsage.assessment_id == assessment_id)
    rows = query.order_by(LlmUsage.id.desc()).limit(limit).all()
    return [{
        "id": r.id, "created_at": _iso(r.created_at), "assessment_id": r.assessment_id,
        "source": r.source, "provider": r.provider, "session_id": r.session_id,
        "agent_id": r.agent_id, "request_class": r.request_class, "model": r.model,
        "response_model": r.response_model, "stream": r.stream, "status_code": r.status_code,
        "error_type": r.error_type, "input_tokens": r.input_tokens, "output_tokens": r.output_tokens,
        "cache_creation_input_tokens": r.cache_creation_input_tokens,
        "cache_creation_1h_input_tokens": r.cache_creation_1h_input_tokens,
        "cache_read_input_tokens": r.cache_read_input_tokens,
        "web_search_requests": r.web_search_requests,
        "cost_usd": float(r.cost_usd) if r.cost_usd is not None else None,
        "price_source": r.price_source, "complete": r.complete, "duration_ms": r.duration_ms,
    } for r in rows]


# --- gateway tokens --------------------------------------------------------------

def _token_view(row: LlmGatewayToken) -> Dict[str, Any]:
    return {
        "id": row.id, "assessment_id": row.assessment_id, "name": row.name,
        "token_prefix": row.token_prefix, "created_at": _iso(row.created_at),
        "last_used_at": _iso(row.last_used_at), "expires_at": _iso(row.expires_at),
        "revoked_at": _iso(row.revoked_at),
    }


def _revoke_active(db: Session, assessment_id: int, except_id: Optional[int] = None) -> int:
    now = datetime.now(timezone.utc)
    query = db.query(LlmGatewayToken).filter(
        LlmGatewayToken.assessment_id == assessment_id, LlmGatewayToken.revoked_at.is_(None))
    if except_id is not None:
        query = query.filter(LlmGatewayToken.id != except_id)
    count = 0
    for row in query.all():
        row.revoked_at = now
        count += 1
    return count


@router.post("/tokens", status_code=status.HTTP_201_CREATED)
def create_token(payload: TokenCreate, current_user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    """Mint a gateway token for an agent container. The plaintext is returned once."""
    _assessment(db, payload.assessment_id)
    full, prefix, hashed = mint_token()
    row = LlmGatewayToken(
        assessment_id=payload.assessment_id, name=payload.name.strip(), token_prefix=prefix,
        token_hash=hashed, created_by_user_id=current_user.id,
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=payload.expires_in_hours)
                    if payload.expires_in_hours else None),
    )
    db.add(row)
    db.flush()
    revoked = _revoke_active(db, payload.assessment_id, except_id=row.id) if payload.revoke_existing else 0
    db.commit()
    db.refresh(row)
    logger.info("LLM gateway token minted", assessment_id=row.assessment_id, token_id=row.id,
                revoked_others=revoked)
    return {**_token_view(row), "token": full}


@router.get("/tokens")
def list_tokens(assessment_id: Optional[int] = Query(None),
                include_revoked: bool = Query(False), db: Session = Depends(get_db)):
    query = db.query(LlmGatewayToken)
    if assessment_id is not None:
        query = query.filter(LlmGatewayToken.assessment_id == assessment_id)
    if not include_revoked:
        query = query.filter(LlmGatewayToken.revoked_at.is_(None))
    return [_token_view(r) for r in query.order_by(LlmGatewayToken.id.desc()).all()]


@router.delete("/tokens/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_token(token_id: int, db: Session = Depends(get_db)):
    row = db.get(LlmGatewayToken, token_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Token not found")
    if row.revoked_at is None:
        row.revoked_at = datetime.now(timezone.utc)
        db.commit()
        logger.info("LLM gateway token revoked", assessment_id=row.assessment_id, token_id=row.id)
    return None


@router.post("/tokens/revoke")
def revoke_assessment_tokens(payload: TokenRevokeAll, db: Session = Depends(get_db)):
    """Revoke every active token of an assessment (its container stopped)."""
    _assessment(db, payload.assessment_id)
    count = _revoke_active(db, payload.assessment_id)
    db.commit()
    logger.info("LLM gateway tokens revoked", assessment_id=payload.assessment_id, count=count)
    return {"revoked": count}

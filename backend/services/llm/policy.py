"""
What a gateway token may do: its assessment's allowed models and hard budget.

Everything here is synchronous SQLAlchemy; the gateway calls it from a worker
thread so the event loop keeps streaming other responses.
"""
import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session

from models.llm import LlmAssessmentPolicy, LlmGatewayToken, LlmProvider, LlmSettings, LlmUsage
from services.llm.crypto import SecretDecryptionError, decrypt_secret
from services.llm.providers import PRESETS, normalize_model

TOKEN_PREFIX = "aida_gw_"
TOKEN_PREFIX_LEN = 12
# Don't write last_used_at on every call.
_LAST_USED_RESOLUTION = timedelta(seconds=60)


# --- tokens ---------------------------------------------------------------

def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def mint_token() -> Tuple[str, str, str]:
    """Return (full token, display prefix, sha256 hash). Only the hash is stored."""
    full = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return full, full[:TOKEN_PREFIX_LEN], hash_token(full)


def looks_like_token(value: Optional[str]) -> bool:
    return bool(value) and value.startswith(TOKEN_PREFIX) and len(value) > TOKEN_PREFIX_LEN


def find_active_token(db: Session, token: str) -> Optional[LlmGatewayToken]:
    if not looks_like_token(token):
        return None
    row = db.query(LlmGatewayToken).filter(LlmGatewayToken.token_hash == hash_token(token)).first()
    if row is None or row.revoked_at is not None:
        return None
    if row.expires_at is not None and row.expires_at <= datetime.now(timezone.utc):
        return None
    return row


def touch_token(db: Session, token_id: int) -> None:
    row = db.get(LlmGatewayToken, token_id)
    now = datetime.now(timezone.utc)
    if row is not None and (row.last_used_at is None or now - row.last_used_at > _LAST_USED_RESOLUTION):
        row.last_used_at = now


# --- settings and policies -------------------------------------------------

DEFAULT_BUDGET_USD = Decimal("10")
DEFAULT_BUDGET_TOKENS = 20_000_000


def get_settings(db: Session, create: bool = False) -> LlmSettings:
    """The settings row. Read paths get unsaved defaults when it doesn't exist yet."""
    row = db.get(LlmSettings, 1)
    if row is None:
        row = LlmSettings(id=1, active_provider=None, default_budget_usd=DEFAULT_BUDGET_USD,
                          default_budget_tokens=DEFAULT_BUDGET_TOKENS, max_workers=3)
        if create:
            db.add(row)
            db.flush()
    return row


def get_provider(db: Session, kind: str, create: bool = False) -> Optional[LlmProvider]:
    row = db.query(LlmProvider).filter(LlmProvider.kind == kind).first()
    if row is None and create:
        preset = PRESETS[kind]
        row = LlmProvider(kind=kind, base_url=preset.base_url, auth_type=preset.auth_type,
                          manual_prices={})
        db.add(row)
        db.flush()
    return row


def provider_default_models(provider: Optional[LlmProvider]) -> List[str]:
    """Models an assessment may use when its policy doesn't list any."""
    if provider is None:
        return []
    seen, models = set(), []
    for m in (provider.agent_model, provider.retest_model):
        if m and normalize_model(m) not in seen:
            seen.add(normalize_model(m))
            models.append(m)
    return models


@dataclass
class EffectivePolicy:
    allowed_models: List[str]
    budget_usd: Optional[Decimal]
    budget_tokens: Optional[int]
    models_overridden: bool
    budget_overridden: bool


def effective_policy(db: Session, assessment_id: int,
                     provider: Optional[LlmProvider], settings: LlmSettings) -> EffectivePolicy:
    row = db.get(LlmAssessmentPolicy, assessment_id)
    models = list(row.allowed_models) if row is not None and row.allowed_models else None
    return EffectivePolicy(
        allowed_models=models if models is not None else provider_default_models(provider),
        budget_usd=(row.budget_usd if row is not None and row.budget_usd is not None
                    else settings.default_budget_usd),
        budget_tokens=(row.budget_tokens if row is not None and row.budget_tokens is not None
                       else settings.default_budget_tokens),
        models_overridden=models is not None,
        budget_overridden=row is not None and (row.budget_usd is not None or row.budget_tokens is not None),
    )


def model_allowed(model: Optional[str], allowed: List[str]) -> bool:
    wanted = normalize_model(model)
    return bool(wanted) and any(normalize_model(a) == wanted for a in allowed)


@dataclass
class Spend:
    usd: Decimal = Decimal("0")
    unpriced_tokens: int = 0
    calls: int = 0


def assessment_spend(db: Session, assessment_id: int) -> Spend:
    tokens = (LlmUsage.input_tokens + LlmUsage.output_tokens
              + LlmUsage.cache_creation_input_tokens + LlmUsage.cache_read_input_tokens)
    usd, unpriced, calls = db.query(
        func.coalesce(func.sum(LlmUsage.cost_usd), 0),
        func.coalesce(func.sum(tokens).filter(LlmUsage.cost_usd.is_(None)), 0),
        func.count(LlmUsage.id).filter(LlmUsage.status_code == 200),
    ).filter(LlmUsage.assessment_id == assessment_id).one()
    return Spend(usd=Decimal(usd), unpriced_tokens=int(unpriced), calls=int(calls))


def _usd(amount: Decimal) -> str:
    # Cents hide test-sized budgets ("$0.00 spent of $0.00").
    return f"${amount:.2f}" if amount >= 1 else f"${amount:.4f}"


def budget_exceeded(policy: EffectivePolicy, spend: Spend) -> Optional[str]:
    """Human-readable reason when the next call must be refused."""
    if policy.budget_usd is not None and spend.usd >= policy.budget_usd:
        return f"budget reached: {_usd(spend.usd)} spent of {_usd(policy.budget_usd)}"
    if policy.budget_tokens is not None and spend.unpriced_tokens >= policy.budget_tokens:
        return (f"token cap reached: {spend.unpriced_tokens:,} tokens at unknown price, "
                f"cap {policy.budget_tokens:,}")
    return None


# --- what the gateway needs for one call ------------------------------------

@dataclass
class GatewayContext:
    token_id: int
    assessment_id: int
    provider_kind: str
    base_url: str
    auth_type: str
    api_key: str = field(repr=False)
    manual_prices: Dict[str, Any]
    count_tokens_supported: Optional[bool]
    allowed_models: List[str]


@dataclass
class GatewayRefusal:
    status: int
    error_type: str
    message: str
    assessment_id: Optional[int] = None
    token_id: Optional[int] = None
    provider_kind: Optional[str] = None


BUDGET_STATUS = 429  # with x-should-retry: false, like Anthropic's own spend caps


def resolve_call(db: Session, token: str, model: Optional[str], check_budget: bool
                 ) -> "GatewayContext | GatewayRefusal":
    row = find_active_token(db, token)
    if row is None:
        return GatewayRefusal(401, "authentication_error",
                              "Invalid, expired or revoked AIDA gateway token.")
    settings = get_settings(db)
    provider = get_provider(db, settings.active_provider) if settings.active_provider else None
    base = dict(assessment_id=row.assessment_id, token_id=row.id,
                provider_kind=provider.kind if provider else None)
    if provider is None or not provider.api_key_encrypted:
        return GatewayRefusal(503, "api_error",
                              "AIDA has no AI provider configured. Choose one and save its "
                              "API key in AIDA under Settings > AI.", **base)
    try:
        api_key = decrypt_secret(provider.api_key_encrypted)
    except SecretDecryptionError as exc:
        return GatewayRefusal(503, "api_error", f"AIDA: {exc}", **base)

    policy = effective_policy(db, row.assessment_id, provider, settings)
    if not model:
        return GatewayRefusal(400, "invalid_request_error", "model: Field required", **base)
    if not model_allowed(model, policy.allowed_models):
        allowed = ", ".join(policy.allowed_models) or "none"
        return GatewayRefusal(
            404, "not_found_error",
            f"model: {model} is not allowed for this assessment (allowed: {allowed}). "
            "Change the models in AIDA under Settings > AI.", **base)
    if check_budget:
        reason = budget_exceeded(policy, assessment_spend(db, row.assessment_id))
        if reason:
            return GatewayRefusal(
                BUDGET_STATUS, "rate_limit_error",
                f"AIDA {reason} for this assessment. Raise the assessment's budget in AIDA "
                "to continue.", **base)
    ctx = GatewayContext(
        token_id=row.id, assessment_id=row.assessment_id, provider_kind=provider.kind,
        base_url=provider.base_url, auth_type=provider.auth_type, api_key=api_key,
        manual_prices=dict(provider.manual_prices or {}),
        count_tokens_supported=provider.count_tokens_supported,
        allowed_models=policy.allowed_models,
    )
    touch_token(db, row.id)
    db.commit()
    return ctx


@dataclass
class ModelListing:
    allowed_models: List[str]
    agent_model: Optional[str]
    retest_model: Optional[str]


def resolve_models_listing(db: Session, token: str) -> "ModelListing | GatewayRefusal":
    row = find_active_token(db, token)
    if row is None:
        return GatewayRefusal(401, "authentication_error",
                              "Invalid, expired or revoked AIDA gateway token.")
    settings = get_settings(db)
    provider = get_provider(db, settings.active_provider) if settings.active_provider else None
    policy = effective_policy(db, row.assessment_id, provider, settings)
    return ModelListing(policy.allowed_models,
                        provider.agent_model if provider else None,
                        provider.retest_model if provider else None)

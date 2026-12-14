"""
The LLM side of a session: model check, gateway token, environment, budget.

A session gets its own gateway token (phase 1a), minted when it starts and
revoked when it stops; minting revokes the assessment's other tokens (one
container, one session at a time). The token and the model slots travel in
``session.start`` (or in the terminal route's answer), never in the
container's configuration.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session

from config import settings
from models.llm import LlmAssessmentPolicy, LlmGatewayToken, LlmProvider, LlmUsage
from services.llm.policy import (
    assessment_spend, budget_exceeded, effective_policy, get_provider, get_settings, mint_token,
    model_allowed,
)
from utils.logger import get_logger

logger = get_logger(__name__)


class ModelRefused(Exception):
    pass


class LlmNotConfigured(Exception):
    pass


@dataclass
class ModelChoice:
    model: str
    allowed: List[str]
    provider: LlmProvider
    small_model: str  # Claude Code's "haiku" slot (background work)


def active_provider(db: Session) -> Optional[LlmProvider]:
    cfg = get_settings(db)
    return get_provider(db, cfg.active_provider) if cfg.active_provider else None


def choose_model(db: Session, assessment_id: int, requested: Optional[str]) -> ModelChoice:
    provider = active_provider(db)
    if provider is None or not provider.api_key_encrypted:
        raise LlmNotConfigured("No AI provider is configured: choose one and save its key in "
                               "Settings > AI.")
    policy = effective_policy(db, assessment_id, provider, get_settings(db))
    allowed = policy.allowed_models
    model = (requested or "").strip() or provider.agent_model or (allowed[0] if allowed else "")
    if not model or not model_allowed(model, allowed):
        raise ModelRefused(f"Model {model or '(none)'} is not allowed for this assessment "
                           f"(allowed: {', '.join(allowed) or 'none'}).")
    small = provider.retest_model if provider.retest_model and model_allowed(
        provider.retest_model, allowed) else model
    return ModelChoice(model=model, allowed=allowed, provider=provider, small_model=small)


def model_is_allowed(db: Session, assessment_id: int, model: str) -> bool:
    try:
        choose_model(db, assessment_id, model)
        return True
    except (ModelRefused, LlmNotConfigured):
        return False


def session_env(choice: ModelChoice, token: str, model: Optional[str] = None) -> Dict[str, str]:
    """Environment of the Claude Code process of a session (see phase-1a note)."""
    model = model or choice.model
    env = {
        "ANTHROPIC_BASE_URL": settings.AGENT_BACKEND_URL.rstrip("/") + "/llm",
        "ANTHROPIC_AUTH_TOKEN": token,
        "ANTHROPIC_API_KEY": "",
        # Every slot gets the session's model: the lead, the workers, compaction
        # and Claude Code's small background calls all use it. A forgotten slot
        # would send a model name the provider does not serve.
        "ANTHROPIC_MODEL": model,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
        "ANTHROPIC_DEFAULT_FABLE_MODEL": model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
        "ANTHROPIC_SMALL_FAST_MODEL": model,
        "CLAUDE_CODE_SUBAGENT_MODEL": model,
        # After an API refusal Claude Code retries on a hardcoded Anthropic model
        # and stays on it for the rest of the session: one the provider does not serve.
        "CLAUDE_CODE_NO_MODEL_FALLBACK": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        # The meter then records request_class (main, subagent...).
        "CLAUDE_CODE_GATEWAY_HINT_HEADERS": "1",
        # /model in the terminal lists the assessment's allowed models.
        "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1",
    }
    if choice.provider.kind != "anthropic":
        env["CLAUDE_CODE_ATTRIBUTION_HEADER"] = "0"
    return env


def issue_token(db: Session, assessment_id: int, name: str,
                user_id: Optional[int]) -> Tuple[LlmGatewayToken, str]:
    """Mint a session's token. Not committed.

    The assessment's other tokens stay valid: several sessions may run at
    once. The caller revokes the token this one replaces (the session's
    previous start), and stopping a session revokes its own.
    """
    full, prefix, hashed = mint_token()
    row = LlmGatewayToken(assessment_id=assessment_id, name=name[:100], token_prefix=prefix,
                          token_hash=hashed, created_by_user_id=user_id)
    db.add(row)
    db.flush()
    logger.info("Agent session gateway token minted", assessment_id=assessment_id,
                token_id=row.id)
    return row, full


def revoke_token(db: Session, token_id: Optional[int]) -> bool:
    if token_id is None:
        return False
    row = db.get(LlmGatewayToken, token_id)
    if row is None or row.revoked_at is not None:
        return False
    row.revoked_at = datetime.now(timezone.utc)
    logger.info("Agent session gateway token revoked", assessment_id=row.assessment_id,
                token_id=row.id)
    return True


def set_budget(db: Session, assessment_id: int, budget_usd: float) -> None:
    """The assessment's hard budget at the gateway (Settings > AI, per assessment)."""
    row = db.get(LlmAssessmentPolicy, assessment_id)
    if row is None:
        row = LlmAssessmentPolicy(assessment_id=assessment_id)
        db.add(row)
    row.budget_usd = Decimal(str(budget_usd))


def budget_refusal(db: Session, assessment_id: int) -> Optional[str]:
    policy = effective_policy(db, assessment_id, active_provider(db), get_settings(db))
    return budget_exceeded(policy, assessment_spend(db, assessment_id))


def budget_view(db: Session, assessment_id: int) -> dict:
    """The gateway's meter for the assessment (GET .../agent/session ``budget``)."""
    policy = effective_policy(db, assessment_id, active_provider(db), get_settings(db))
    spend = assessment_spend(db, assessment_id)
    tokens = (LlmUsage.input_tokens + LlmUsage.output_tokens
              + LlmUsage.cache_creation_input_tokens + LlmUsage.cache_read_input_tokens)
    total = db.query(func.coalesce(func.sum(tokens), 0)).filter(
        LlmUsage.assessment_id == assessment_id).scalar()
    return {
        "spent_usd": float(spend.usd),
        "cap_usd": float(policy.budget_usd) if policy.budget_usd is not None else None,
        # Tokens at an unknown price: they count against cap_tokens.
        "tokens": spend.unpriced_tokens,
        "cap_tokens": policy.budget_tokens,
        "total_tokens": int(total or 0),
        "calls": spend.calls,
    }

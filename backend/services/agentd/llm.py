"""
The LLM side of a session: model check, gateway token, environment.

A session gets its own gateway token, minted when its terminal opens and
revoked when it ends. The token and the model slots travel in the terminal
route's answer (~/.aida/sessions/<id>/terminal.env in the container), never
in the container's configuration.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from config import settings
from models.llm import LlmGatewayToken, LlmProvider
from services.llm import context
from services.llm.policy import (
    effective_policy, get_provider, get_settings, mint_token, model_allowed,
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
    if not model:
        raise ModelRefused("No model is chosen for the agents yet: pick the agents model in "
                           "Settings > AI (or connect the AI from the dashboard's guide).")
    if not model_allowed(model, allowed):
        raise ModelRefused(f"Model {model or '(none)'} is not allowed for this assessment "
                           f"(allowed: {', '.join(allowed) or 'none'}).")
    return ModelChoice(model=model, allowed=allowed, provider=provider)


def model_is_allowed(db: Session, assessment_id: int, model: str) -> bool:
    try:
        choose_model(db, assessment_id, model)
        return True
    except (ModelRefused, LlmNotConfigured):
        return False


def context_override(choice: ModelChoice, requested: Optional[int] = None) -> Optional[int]:
    """The window set for this launch, else for the provider (Settings > AI)."""
    return requested or getattr(choice.provider, "context_window", None) or None


def session_env(choice: ModelChoice, token: str, model: Optional[str] = None,
                context_window: Optional[int] = None) -> Dict[str, str]:
    """Environment of the Claude Code process of a session.

    ``context_window``: the window set for the model, if any (else detected).
    """
    model = model or choice.model
    env = {
        "ANTHROPIC_BASE_URL": settings.AGENT_BACKEND_URL.rstrip("/") + "/llm",
        "ANTHROPIC_AUTH_TOKEN": token,
        "ANTHROPIC_API_KEY": "",
        # Every model slot gets the session's model: the lead, the workers,
        # compaction and Claude Code's small background calls all use it. A
        # forgotten slot would send a model name the provider does not serve.
        **context.claude_code_env(model, context_window),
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

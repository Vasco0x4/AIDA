"""
LLM gateway models: provider profiles, per-assessment policies, container
tokens and the usage meter.

The gateway (llm_gateway.py) lets agent containers call an LLM through the
backend: a container only holds a gateway token bound to its assessment, and
the backend swaps it for the real provider key on the way out.

Storage rules:
- Provider API keys are encrypted (services/llm/crypto.py) and never returned
  by the API, not even in part.
- Gateway tokens are stored as a SHA-256 hash. They are 256-bit random
  strings, so a fast hash is enough (bcrypt is for low-entropy passwords and
  would add ~200 ms to every LLM call).
- One usage row per billable call, kept when the assessment is deleted so the
  spend history survives.
"""
from sqlalchemy import (
    BigInteger, Boolean, Column, DateTime, ForeignKey, Integer, Numeric, String, Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import func

from database import Base


class LlmProvider(Base):
    """One profile per provider kind (anthropic, openrouter, deepinfra, custom)."""

    __tablename__ = "llm_providers"

    id = Column(Integer, primary_key=True)
    kind = Column(String(20), nullable=False, unique=True)
    base_url = Column(String(500), nullable=False)
    auth_type = Column(String(20), nullable=False)  # "x-api-key" | "bearer"
    api_key_encrypted = Column(Text, nullable=True)
    key_updated_at = Column(DateTime(timezone=True), nullable=True)
    # Model ids as the provider spells them (claude-opus-5-5 on Anthropic,
    # anthropic/claude-opus-5.5 on OpenRouter...), so they live on the profile.
    assistant_model = Column(String(200), nullable=True)
    agent_model = Column(String(200), nullable=True)
    retest_model = Column(String(200), nullable=True)
    # {model: {"input": $/MTok, "output": $/MTok, "cache_read"?: ..., "cache_write"?: ...}}
    manual_prices = Column(JSONB, nullable=False, default=dict)
    # Set by the compatibility test. False: /v1/messages/count_tokens answers
    # 404 without asking the provider. None: unknown, relay it.
    count_tokens_supported = Column(Boolean, nullable=True)
    last_test = Column(JSONB, nullable=True)
    last_tested_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class LlmSettings(Base):
    """Single row (id=1): which provider is active and the default budgets."""

    __tablename__ = "llm_settings"

    id = Column(Integer, primary_key=True)
    active_provider = Column(String(20), nullable=True)
    # Applied to every assessment without its own policy.
    default_budget_usd = Column(Numeric(12, 4), nullable=False, default=10)
    # Hard cap on tokens whose price is unknown (custom or DeepInfra models
    # without a manual price).
    default_budget_tokens = Column(BigInteger, nullable=False, default=20_000_000)
    # Workers a session's lead may run at once (services/agentd/agents.py).
    max_workers = Column(Integer, nullable=False, default=3, server_default="3")
    # Sessions of an assessment running at once (services/agentd/sessions.py).
    max_sessions = Column(Integer, nullable=False, default=2, server_default="2")
    # The model's context window, in tokens; NULL: from the table of
    # services/agentd/metrics.py.
    context_window = Column(Integer, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class LlmAssessmentPolicy(Base):
    """Per-assessment overrides. NULL columns fall back to the defaults."""

    __tablename__ = "llm_assessment_policies"

    assessment_id = Column(
        Integer, ForeignKey("assessments.id", ondelete="CASCADE"), primary_key=True
    )
    # None: the active provider's agent and retest models.
    allowed_models = Column(JSONB, nullable=True)
    budget_usd = Column(Numeric(12, 4), nullable=True)
    budget_tokens = Column(BigInteger, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class LlmGatewayToken(Base):
    """Bearer token of one agent container, bound to one assessment."""

    __tablename__ = "llm_gateway_tokens"

    id = Column(Integer, primary_key=True)
    assessment_id = Column(
        Integer, ForeignKey("assessments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name = Column(String(100), nullable=False)
    token_prefix = Column(String(16), nullable=False)
    token_hash = Column(String(64), nullable=False, unique=True)
    created_by_user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)


class LlmUsage(Base):
    """One row per billable call (gateway, compatibility test, later the assistant)."""

    __tablename__ = "llm_usage"

    id = Column(BigInteger, primary_key=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    assessment_id = Column(
        Integer, ForeignKey("assessments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    token_id = Column(
        Integer, ForeignKey("llm_gateway_tokens.id", ondelete="SET NULL"), nullable=True
    )
    source = Column(String(20), nullable=False, default="gateway")  # gateway | test
    provider = Column(String(20), nullable=True)
    # Claude Code headers: x-claude-code-session-id / -agent-id (subagents) and
    # x-claude-code-request-class (main, subagent, compaction, auxiliary...).
    session_id = Column(String(128), nullable=True)
    agent_id = Column(String(128), nullable=True)
    request_class = Column(String(32), nullable=True)
    model = Column(String(200), nullable=True)           # as requested
    response_model = Column(String(200), nullable=True)  # as reported by the provider
    stream = Column(Boolean, nullable=True)
    status_code = Column(Integer, nullable=True)
    error_type = Column(String(64), nullable=True)
    input_tokens = Column(BigInteger, nullable=False, default=0)
    output_tokens = Column(BigInteger, nullable=False, default=0)
    cache_creation_input_tokens = Column(BigInteger, nullable=False, default=0)
    # Part of cache_creation_input_tokens written with the 1-hour TTL.
    cache_creation_1h_input_tokens = Column(BigInteger, nullable=False, default=0)
    cache_read_input_tokens = Column(BigInteger, nullable=False, default=0)
    web_search_requests = Column(Integer, nullable=False, default=0)
    # NULL: no known price for the model; these tokens count against the token cap.
    cost_usd = Column(Numeric(14, 6), nullable=True)
    price_source = Column(String(20), nullable=True)  # anthropic | openrouter | manual
    # False: the stream ended before message_stop (client gone or upstream
    # dropped); output tokens are then a lower-bound estimate.
    complete = Column(Boolean, nullable=False, default=True)
    duration_ms = Column(Integer, nullable=True)
    upstream_request_id = Column(String(128), nullable=True)

"""
Provider profiles for the LLM gateway.

Every provider here speaks the Anthropic Messages format, which is what
Claude Code, the agent in each assessment's container, sends. Base URLs are
given WITHOUT /v1: the gateway (like Claude Code itself) appends /v1/messages.
"""
import re
from dataclasses import dataclass
from typing import Dict, Optional
from urllib.parse import urlparse

ANTHROPIC_VERSION = "2023-06-01"


@dataclass(frozen=True)
class ProviderPreset:
    kind: str
    label: str
    base_url: str
    auth_type: str  # "x-api-key" | "bearer"
    description: str
    # Where prices come from when no manual price is set for a model.
    pricing: str  # "anthropic" | "openrouter" | "manual"


PRESETS: Dict[str, ProviderPreset] = {
    "anthropic": ProviderPreset(
        kind="anthropic",
        label="Anthropic",
        base_url="https://api.anthropic.com",
        auth_type="x-api-key",
        description="Claude models, billed by Anthropic (Claude Console API key).",
        pricing="anthropic",
    ),
    "openrouter": ProviderPreset(
        kind="openrouter",
        label="OpenRouter",
        base_url="https://openrouter.ai/api",
        auth_type="bearer",
        description="One key and one bill for many models. Only the Anthropic models are "
                    "supported for agents; the others are experimental.",
        pricing="openrouter",
    ),
    "deepinfra": ProviderPreset(
        kind="deepinfra",
        label="DeepInfra",
        base_url="https://api.deepinfra.com/anthropic",
        auth_type="bearer",
        description="Open models (GLM, Kimi, DeepSeek...) behind an Anthropic-compatible "
                    "endpoint. Experimental; set the prices by hand.",
        pricing="manual",
    ),
    "custom": ProviderPreset(
        kind="custom",
        label="Custom",
        base_url="",
        auth_type="bearer",
        description="Any endpoint that speaks the Anthropic Messages format (LiteLLM, a "
                    "self-hosted proxy...).",
        pricing="manual",
    ),
}

AUTH_TYPES = ("x-api-key", "bearer")


def validate_base_url(url: str) -> str:
    """Normalize a custom base URL; raise ValueError when it isn't usable."""
    url = (url or "").strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Base URL must start with http:// or https://")
    if parsed.query or parsed.fragment:
        raise ValueError("Base URL must not contain a query string or fragment")
    if parsed.path.rstrip("/").endswith("/v1"):
        raise ValueError("Leave /v1 out of the base URL: /v1/messages is added automatically")
    return url


def auth_headers(auth_type: str, api_key: str) -> Dict[str, str]:
    if auth_type == "x-api-key":
        return {"x-api-key": api_key}
    return {"authorization": f"Bearer {api_key}"}


def upstream_url(base_url: str, path: str, query: str = "") -> str:
    url = base_url.rstrip("/") + path
    return f"{url}?{query}" if query else url


# --- model ids ------------------------------------------------------------

_ONE_M_SUFFIX = re.compile(r"\[1m\]$", re.IGNORECASE)


def normalize_model(model: Optional[str]) -> str:
    """Comparison form: trimmed, lower case, without Claude Code's [1m] suffix."""
    return _ONE_M_SUFFIX.sub("", (model or "").strip()).strip().lower()


def is_claude_model(model: Optional[str]) -> bool:
    """Same rule as Claude Code's gateway model discovery."""
    m = (model or "").lower()
    return "claude" in m or "anthropic" in m

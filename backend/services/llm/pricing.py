"""
Prices used by the gateway's hard budget.

Order of precedence for a model:
1. a manual price set in Settings › AI (any provider);
2. the provider's own source: OpenRouter's public model list (it gives
   prompt, completion, cache read/write 5 min and 1 h, web search, and
   long-prompt overrides);
3. Anthropic's price table below (also used for Anthropic model ids seen
   through a custom proxy);
4. unknown: the call's tokens count against the assessment's token cap.

All prices are USD per million tokens, except web_search (USD per search).
"""
import re
import threading
import time
from dataclasses import dataclass, replace
from decimal import ROUND_UP, Decimal
from typing import Any, Dict, Optional, Tuple

import httpx

from services.llm.providers import normalize_model
from services.llm.usage import Usage
from utils.logger import get_logger

logger = get_logger(__name__)

MTOK = Decimal(1_000_000)


@dataclass(frozen=True)
class Price:
    input: Decimal
    output: Decimal
    cache_read: Decimal
    cache_write_5m: Decimal
    cache_write_1h: Decimal
    web_search: Decimal = Decimal("0")
    # (prompt-token threshold, price above it), e.g. Claude Haiku 5.5 > 100K.
    long_prompt: Optional[Tuple[int, "Price"]] = None
    source: str = "anthropic"

    def scaled(self, factor: Decimal) -> "Price":
        return replace(
            self,
            input=self.input * factor, output=self.output * factor,
            cache_read=self.cache_read * factor, cache_write_5m=self.cache_write_5m * factor,
            cache_write_1h=self.cache_write_1h * factor,
            long_prompt=(self.long_prompt[0], self.long_prompt[1].scaled(factor))
            if self.long_prompt else None,
        )


def _anthropic(input_: str, output: str, cache_read: str, long_prompt=None) -> Price:
    """Cache writes cost 1.25x input (5-minute TTL) and 2x input (1-hour TTL)."""
    i = Decimal(input_)
    return Price(
        input=i, output=Decimal(output), cache_read=Decimal(cache_read),
        cache_write_5m=i * Decimal("1.25"), cache_write_1h=i * 2,
        web_search=Decimal("0.01"), long_prompt=long_prompt, source="anthropic",
    )


# Claude API list prices (platform.claude.com pricing, checked 2026-11-27).
# Update when a model ships. Cache reads are 0.1x input except where noted.
ANTHROPIC_PRICES: Dict[str, Price] = {
    "claude-fable-5-2": _anthropic("8", "40", "0.20"),      # cache read 0.025x
    "claude-mythos-5-2": _anthropic("8", "40", "0.20"),
    "claude-fable-5-1": _anthropic("10", "50", "0.25"),     # cache read 0.025x
    "claude-mythos-5-1": _anthropic("10", "50", "0.25"),
    "claude-fable-5": _anthropic("10", "50", "1.00"),
    "claude-mythos-5": _anthropic("10", "50", "1.00"),
    "claude-opus-5-5": _anthropic("4", "20", "0.20"),       # cache read 0.05x
    "claude-opus-5": _anthropic("5", "25", "0.50"),
    "claude-opus-4-8": _anthropic("5", "25", "0.50"),
    "claude-opus-4-7": _anthropic("5", "25", "0.50"),
    "claude-opus-4-6": _anthropic("5", "25", "0.50"),
    "claude-opus-4-5": _anthropic("5", "25", "0.50"),
    "claude-sonnet-5-5": _anthropic("2", "10", "0.10"),     # cache read 0.05x
    "claude-sonnet-5": _anthropic("2", "10", "0.20"),
    "claude-sonnet-4-6": _anthropic("3", "15", "0.30"),
    "claude-sonnet-4-5": _anthropic("3", "15", "0.30"),     # retires 2026-11-30
    "claude-haiku-5-5": _anthropic(
        "0.10", "0.50", "0.01",
        long_prompt=(100_000, _anthropic("0.50", "2.50", "0.05")),
    ),
    "claude-haiku-4-5": _anthropic("1", "5", "0.10"),
}

# Fast mode (`usage.speed == "fast"`) is billed at 2x on every model that has it.
FAST_MODE_FACTOR = Decimal(2)

_DATE_SUFFIX = re.compile(r"-\d{8}$")


def anthropic_price(model: Optional[str]) -> Optional[Price]:
    """Price of an Anthropic model id, also in the forms other platforms use."""
    m = normalize_model(model)
    if not m:
        return None
    m = re.sub(r"^(vertex_ai|bedrock|bedrock_converse)/", "", m)  # LiteLLM: vertex_ai/claude-opus-4-7
    m = m.split("@", 1)[0]                       # Vertex: claude-opus-4-5@20251101
    if "anthropic." in m:                        # Bedrock: us.anthropic.claude-...
        m = m.split("anthropic.", 1)[1]
    m = re.sub(r"-v\d+(:\d+)?$", "", m)          # Bedrock version suffix
    if m.startswith("anthropic/"):               # OpenRouter slug: anthropic/claude-opus-4.8
        m = m[len("anthropic/"):].replace(".", "-")
    if m in ANTHROPIC_PRICES:
        return ANTHROPIC_PRICES[m]
    undated = _DATE_SUFFIX.sub("", m)            # claude-haiku-4-5-20251001
    return ANTHROPIC_PRICES.get(undated)


def manual_price(prices: Optional[Dict[str, Any]], model: Optional[str]) -> Optional[Price]:
    if not prices or not model:
        return None
    wanted = normalize_model(model)
    for name, entry in prices.items():
        if normalize_model(name) != wanted or not isinstance(entry, dict):
            continue
        try:
            i = Decimal(str(entry["input"]))
            o = Decimal(str(entry["output"]))
        except (KeyError, ArithmeticError, ValueError, TypeError):
            return None
        # Unknown cache prices: bill them at the input price, never below cost.
        cr = entry.get("cache_read")
        cw = entry.get("cache_write")
        cache_read = Decimal(str(cr)) if cr is not None else i
        cache_write = Decimal(str(cw)) if cw is not None else i
        return Price(input=i, output=o, cache_read=cache_read, cache_write_5m=cache_write,
                     cache_write_1h=cache_write, source="manual")
    return None


# --- OpenRouter ---------------------------------------------------------------

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
_OPENROUTER_TTL = 6 * 3600
_OPENROUTER_RETRY_AFTER_FAILURE = 300


def _per_mtok(value: Any) -> Optional[Decimal]:
    try:
        return Decimal(str(value)) * MTOK
    except (ArithmeticError, ValueError, TypeError):
        return None


def parse_openrouter_pricing(pricing: Dict[str, Any]) -> Optional[Price]:
    """OpenRouter prices are USD per token (strings); web_search is per request."""
    if not isinstance(pricing, dict):
        return None
    i, o = _per_mtok(pricing.get("prompt")), _per_mtok(pricing.get("completion"))
    if i is None or o is None or i < 0 or o < 0:
        return None  # "-1" marks a router with variable pricing
    cr = _per_mtok(pricing.get("input_cache_read"))
    cw = _per_mtok(pricing.get("input_cache_write"))
    cw1h = _per_mtok(pricing.get("input_cache_write_1h"))
    ws = pricing.get("web_search")
    try:
        web_search = Decimal(str(ws)) if ws is not None else Decimal("0")
    except (ArithmeticError, ValueError):
        web_search = Decimal("0")
    long_prompt = None
    for override in pricing.get("overrides") or []:
        if isinstance(override, dict) and isinstance(override.get("min_prompt_tokens"), int):
            merged = {**pricing, **override}
            merged.pop("overrides", None)
            tier = parse_openrouter_pricing(merged)
            if tier is not None:
                long_prompt = (override["min_prompt_tokens"], tier)
            break
    return Price(
        input=i, output=o,
        cache_read=cr if cr is not None else i,
        cache_write_5m=cw if cw is not None else i,
        cache_write_1h=cw1h if cw1h is not None else (cw if cw is not None else i),
        web_search=web_search, long_prompt=long_prompt, source="openrouter",
    )


class _OpenRouterPrices:
    def __init__(self):
        self._lock = threading.Lock()
        self._prices: Dict[str, Price] = {}
        self._fetched_at = 0.0
        self._failed_at = 0.0

    def _refresh(self) -> None:
        try:
            resp = httpx.get(OPENROUTER_MODELS_URL, timeout=10.0)
            resp.raise_for_status()
            data = resp.json().get("data") or []
        except (httpx.HTTPError, ValueError) as exc:
            self._failed_at = time.monotonic()
            logger.warning("Could not load OpenRouter prices", error=str(exc))
            return
        prices = {}
        for entry in data:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                price = parse_openrouter_pricing(entry.get("pricing") or {})
                if price is not None:
                    prices[entry["id"].lower()] = price
        self._prices = prices
        self._fetched_at = time.monotonic()

    def get(self, model: Optional[str]) -> Optional[Price]:
        if not model:
            return None
        with self._lock:
            now = time.monotonic()
            stale = now - self._fetched_at > _OPENROUTER_TTL
            may_retry = now - self._failed_at > _OPENROUTER_RETRY_AFTER_FAILURE
            if stale and may_retry:
                self._refresh()
            return self._prices.get(normalize_model(model))

    def set_for_tests(self, prices: Dict[str, Price]) -> None:
        with self._lock:
            self._prices = {k.lower(): v for k, v in prices.items()}
            self._fetched_at = time.monotonic()


openrouter_prices = _OpenRouterPrices()


def resolve_price(provider_kind: Optional[str], manual_prices: Optional[Dict[str, Any]],
                  *models: Optional[str]) -> Optional[Price]:
    """First known price for the given model names (response model first)."""
    names = [m for m in models if m]
    for m in names:
        price = manual_price(manual_prices, m)
        if price:
            return price
    if provider_kind == "openrouter":
        for m in names:
            price = openrouter_prices.get(m)
            if price:
                return price
    for m in names:
        price = anthropic_price(m)
        if price:
            return price
    return None


def compute_cost(price: Price, usage: Usage) -> Decimal:
    if price.long_prompt and usage.prompt_tokens > price.long_prompt[0]:
        price = price.long_prompt[1]
    if usage.speed == "fast" and price.source == "anthropic":
        price = price.scaled(FAST_MODE_FACTOR)
    one_hour = min(usage.cache_creation_1h_input_tokens, usage.cache_creation_input_tokens)
    five_min = usage.cache_creation_input_tokens - one_hour
    tokens_cost = (
        Decimal(usage.input_tokens) * price.input
        + Decimal(usage.output_tokens) * price.output
        + Decimal(usage.cache_read_input_tokens) * price.cache_read
        + Decimal(five_min) * price.cache_write_5m
        + Decimal(one_hour) * price.cache_write_1h
    ) / MTOK
    # Rounded up to the micro-dollar: the budget never under-counts.
    return (tokens_cost + Decimal(usage.web_search_requests) * price.web_search).quantize(
        Decimal("0.000001"), rounding=ROUND_UP
    )


def price_summary(price: Optional[Price]) -> Optional[Dict[str, Any]]:
    """JSON form for the UI."""
    if price is None:
        return None
    return {
        "source": price.source,
        "input": float(price.input),
        "output": float(price.output),
        "cache_read": float(price.cache_read),
        "cache_write_5m": float(price.cache_write_5m),
        "cache_write_1h": float(price.cache_write_1h),
    }

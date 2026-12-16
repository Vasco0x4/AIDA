"""
Prices, cost computation, usage parsing and key encryption used by the gateway.
"""
from decimal import Decimal

import pytest

from services.llm import crypto
from services.llm.pricing import (
    anthropic_price, compute_cost, manual_price, openrouter_prices, parse_openrouter_pricing,
    resolve_price,
)
from services.llm.usage import StreamMeter, Usage


@pytest.mark.parametrize("model, expected_input", [
    ("claude-opus-5-5", "4"),
    ("claude-opus-5", "5"),
    ("claude-haiku-4-5-20251001", "1"),          # dated id
    ("claude-sonnet-5-5[1m]", "2"),              # Claude Code's 1M suffix
    ("CLAUDE-FABLE-5-2", "8"),
    ("us.anthropic.claude-opus-4-8", "5"),       # Bedrock
    ("anthropic.claude-sonnet-4-6-v1:0", "3"),
    ("claude-opus-4-5@20251101", "5"),           # Vertex
    ("anthropic/claude-opus-4.8", "5"),          # OpenRouter slug, as a fallback
])
def test_anthropic_price_lookup(model, expected_input):
    assert anthropic_price(model).input == Decimal(expected_input)


@pytest.mark.parametrize("model", ["claude-opus-5-6", "claude-fable-5-3", "gpt-5", "", None,
                                   "zai-org/GLM-4.6", "claude-opus-5-5-preview"])
def test_unknown_models_have_no_price(model):
    # A future or unknown model must not borrow an older model's price.
    assert anthropic_price(model) is None


def test_cost_with_both_cache_ttls():
    usage = Usage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_input_tokens=1_000_000,
                  cache_creation_input_tokens=2_000_000, cache_creation_1h_input_tokens=1_000_000)
    # Opus 5.5: 4 in, 20 out, 0.20 read, 5 (1.25x) 5-min write, 8 (2x) 1-hour write
    assert compute_cost(anthropic_price("claude-opus-5-5"), usage) == Decimal("37.2")


def test_long_prompt_tier():
    price = anthropic_price("claude-haiku-5-5")
    short = Usage(input_tokens=100_000, output_tokens=1_000_000)
    long = Usage(input_tokens=100_001, output_tokens=1_000_000)
    assert compute_cost(price, short) == Decimal("0.51")
    assert compute_cost(price, long) == Decimal("2.550001")  # 0.50 in, 2.50 out


def test_fast_mode_and_web_search():
    price = anthropic_price("claude-opus-5-5")
    assert compute_cost(price, Usage(output_tokens=1_000_000, speed="fast")) == Decimal("40")
    assert compute_cost(price, Usage(web_search_requests=3)) == Decimal("0.03")


def test_cost_rounds_up():
    assert compute_cost(anthropic_price("claude-haiku-5-5"), Usage(input_tokens=1)) == Decimal("0.000001")


def test_openrouter_pricing_and_overrides():
    price = parse_openrouter_pricing({
        "prompt": "0.0000001", "completion": "0.0000005", "input_cache_read": "0.00000001",
        "input_cache_write": "0.000000125", "input_cache_write_1h": "0.0000002", "web_search": "0.01",
        "overrides": [{"min_prompt_tokens": 100000, "prompt": "0.0000005", "completion": "0.0000025"}],
    })
    assert (price.input, price.output, price.cache_read) == (Decimal("0.1"), Decimal("0.5"), Decimal("0.01"))
    assert (price.cache_write_5m, price.cache_write_1h) == (Decimal("0.125"), Decimal("0.2"))
    assert price.long_prompt[0] == 100000 and price.long_prompt[1].output == Decimal("2.5")
    assert parse_openrouter_pricing({"prompt": "-1", "completion": "-1"}) is None  # router
    assert parse_openrouter_pricing({}) is None


def test_manual_price_defaults_cache_to_input():
    price = manual_price({"GLM-4.6": {"input": 0.6, "output": 2.2}}, "glm-4.6")
    assert price.cache_read == price.cache_write_5m == price.cache_write_1h == Decimal("0.6")
    assert manual_price({"GLM-4.6": {"input": 0.6}}, "GLM-4.6") is None


def test_price_precedence():
    openrouter_prices.set_for_tests({"anthropic/claude-opus-5.5": parse_openrouter_pricing(
        {"prompt": "0.000003", "completion": "0.00001"})})
    manual = {"anthropic/claude-opus-5.5": {"input": 1, "output": 1}}
    assert resolve_price("openrouter", manual, "anthropic/claude-opus-5.5").source == "manual"
    assert resolve_price("openrouter", {}, "anthropic/claude-opus-5.5").source == "openrouter"
    assert resolve_price("openrouter", {}, "anthropic/claude-sonnet-5.5").source == "anthropic"
    assert resolve_price("deepinfra", {}, "zai-org/GLM-4.6") is None
    # The model reported by the response comes first.
    assert resolve_price("anthropic", {}, "claude-opus-5-5", "claude-haiku-5-5").input == Decimal("4")
    openrouter_prices.set_for_tests({})


# --- usage meter ----------------------------------------------------------------------

STREAM = (
    b'event: message_start\r\ndata: {"type":"message_start","message":{"id":"m","model":"claude-opus-5-5",'
    b'"usage":{"input_tokens":10,"cache_read_input_tokens":5,"output_tokens":1}}}\r\n\r\n'
    b'event: ping\r\ndata: {"type": "ping"}\r\n\r\n'
    b'event: content_block_start\r\ndata: {"type":"content_block_start","index":0,'
    b'"content_block":{"type":"text","text":""}}\r\n\r\n'
    b'event: content_block_delta\r\ndata: {"type":"content_block_delta","index":0,'
    b'"delta":{"type":"text_delta","text":"hello world"}}\r\n\r\n'
    # message_delta counts are cumulative and may revise the input side too.
    b'event: message_delta\r\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
    b'"usage":{"input_tokens":12,"output_tokens":7,"server_tool_use":{"web_search_requests":2}}}\r\n\r\n'
    b'event: message_stop\r\ndata: {"type":"message_stop"}\r\n\r\n'
)


def test_meter_byte_by_byte_with_crlf():
    meter = StreamMeter()
    for i in range(len(STREAM)):
        meter.feed(STREAM[i:i + 1])
    usage = meter.final_usage()
    assert (usage.input_tokens, usage.cache_read_input_tokens, usage.output_tokens) == (12, 5, 7)
    assert usage.web_search_requests == 2
    assert meter.finished and meter.stop_reason == "end_turn"
    assert meter.response_model == "claude-opus-5-5" and meter.block_types == ["text"]


def test_meter_without_final_delta_estimates_output():
    cut = STREAM.split(b"event: message_delta")[0]
    meter = StreamMeter()
    meter.feed(cut)
    assert not meter.finished
    assert meter.final_usage().output_tokens == 3  # 11 characters / 4, rounded up


def test_meter_ignores_garbage():
    meter = StreamMeter()
    meter.feed(b"data: not json\n\n: comment\n\nevent: message_start\ndata: [1]\n\n")
    assert meter.final_usage().total_tokens == 0


# --- encryption ---------------------------------------------------------------------

def test_encryption_roundtrip_and_secret_change(monkeypatch):
    monkeypatch.delenv("AIDA_ENCRYPTION_KEY", raising=False)
    token = crypto.encrypt_secret("sk-provider-secret")
    assert "sk-provider-secret" not in token
    assert crypto.decrypt_secret(token) == "sk-provider-secret"

    # A dedicated key later on: old ciphertexts still read, new ones use it.
    monkeypatch.setenv("AIDA_ENCRYPTION_KEY", "k" * 40)
    assert crypto.decrypt_secret(token) == "sk-provider-secret"
    newer = crypto.encrypt_secret("sk-provider-secret")
    monkeypatch.setenv("SECRET_KEY", "another-secret-key-0123456789abcdef")
    assert crypto.decrypt_secret(newer) == "sk-provider-secret"
    with pytest.raises(crypto.SecretDecryptionError):
        crypto.decrypt_secret(token)  # SECRET_KEY changed without a dedicated key


def test_short_dedicated_key_is_refused(monkeypatch):
    monkeypatch.setenv("AIDA_ENCRYPTION_KEY", "short")
    with pytest.raises(RuntimeError):
        crypto.encrypt_secret("x")

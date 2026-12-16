"""
Context windows (services/llm/context.py): detected from the model's name,
set per provider (Settings > AI) or per launch (`aida run --context`), and
told to Claude Code through its own variables.
"""
import pytest

from services.llm import context
from services.llm.context import K, M

SLOTS = ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
         "ANTHROPIC_DEFAULT_FABLE_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
         "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL")


@pytest.mark.parametrize("model, tokens", [
    ("claude-opus-4-7", M),
    ("vertex_ai/claude-opus-4-7", M),          # a LiteLLM proxy's name for it
    ("us.anthropic.claude-opus-4-8-v1:0", M),
    ("anthropic/claude-opus-5.5", M),          # OpenRouter
    ("claude-sonnet-5", M),
    ("claude-sonnet-5-5", M),
    ("claude-fable-5-2", M),
    ("claude-haiku-5-5", M),
    ("claude-haiku-4-5", 200 * K),
    ("claude-opus-4-6", 200 * K),
    ("claude-opus-4-6[1m]", M),
    ("claude-sonnet-4-5@20250929", 200 * K),
    ("claude-opus-4-20250514", 200 * K),
    ("claude-3-5-sonnet-20241022", 200 * K),
    ("deepseek-ai/DeepSeek-V4.1-Flash", 128 * K),
    ("google/gemini-3-pro", M),
    ("my-own-model", 128 * K),
    ("my-own-model[1m]", M),
])
def test_detected_from_the_name(model, tokens):
    assert context.detect(model).tokens == tokens


@pytest.mark.parametrize("value, tokens", [
    ("1m", M), ("1M", M), ("200k", 200 * K), ("400000", 400 * K), ("1.5m", 1_500_000),
    (1_000_000, M), ("", None), ("auto", None), (0, None), (None, None), ("0", None),
])
def test_parse(value, tokens):
    assert context.parse(value) == tokens


@pytest.mark.parametrize("value", ["big", "200", "20m", "-1k", True])
def test_parse_refuses(value):
    with pytest.raises(ValueError):
        context.parse(value)


def test_a_claude_model_is_left_to_claude_code():
    env = context.claude_code_env("vertex_ai/claude-opus-4-7", None)
    assert {env[s] for s in SLOTS} == {"vertex_ai/claude-opus-4-7"}
    assert not [k for k in env if "CONTEXT" in k or "COMPACT" in k]


def test_another_model_always_gets_its_window():
    env = context.claude_code_env("deepseek-ai/DeepSeek-V4.1-Flash", None)
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == str(128 * K)
    env = context.claude_code_env("deepseek-ai/DeepSeek-V4.1-Flash", M)
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == str(M)
    assert env["ANTHROPIC_MODEL"] == "deepseek-ai/DeepSeek-V4.1-Flash"


def test_1m_on_a_claude_model_with_a_1m_variant_uses_the_suffix():
    env = context.claude_code_env("claude-opus-4-6", M)
    # Claude Code strips "[1m]" before calling the gateway.
    assert {env[s] for s in SLOTS} == {"claude-opus-4-6[1m]"}
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == str(M)
    assert "CLAUDE_CODE_DISABLE_1M_CONTEXT" not in env


def test_1m_set_on_a_1m_model_compacts_at_1m():
    env = context.claude_code_env("claude-opus-4-7", M)
    assert env["ANTHROPIC_MODEL"] == "claude-opus-4-7"
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == str(M)


def test_200k_on_a_1m_claude_model():
    env = context.claude_code_env("vertex_ai/claude-opus-4-7", 200 * K)
    assert env["CLAUDE_CODE_DISABLE_1M_CONTEXT"] == "1"
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == str(200 * K)
    assert env["ANTHROPIC_MODEL"] == "vertex_ai/claude-opus-4-7"


def test_a_suffix_in_the_saved_model_is_not_doubled():
    env = context.claude_code_env("claude-opus-4-6[1m]", M)
    assert env["ANTHROPIC_MODEL"] == "claude-opus-4-6[1m]"

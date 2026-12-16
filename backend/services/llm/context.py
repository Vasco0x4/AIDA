"""
A model's context window, and how the session's Claude Code is told.

Detected from the model's name as the gateway's provider knows it
("vertex_ai/claude-opus-4-7", "claude-opus-4-6[1m]", "deepseek-ai/..."),
unless Settings > AI (per provider) or `aida run --context` sets it.

Claude Code sizes a model it recognizes (its ID contains a Claude model's
API ID) by itself, and assumes 1M for any other ID. So:
- a Claude model with no window set is left to Claude Code;
- a window set for a Claude model goes through Claude Code's own knobs
  (the ``[1m]`` suffix, which it strips before calling the gateway,
  CLAUDE_CODE_DISABLE_1M_CONTEXT, CLAUDE_CODE_AUTO_COMPACT_WINDOW);
- any other model always gets CLAUDE_CODE_MAX_CONTEXT_TOKENS, detected or set.
"""
import re
from dataclasses import dataclass
from typing import Dict, Optional

K = 1_000
M = 1_000_000
MIN_WINDOW = 16 * K
MAX_WINDOW = 10 * M
# Claude Code's smallest auto-compact window.
_MIN_COMPACT = 100 * K

# Other families: a substring of the name, lowercase; the first match wins.
# Conservative: a window too small compacts early, one too large fails calls.
OTHER_WINDOWS = (
    ("gemini", M),
    ("gpt-4.1", M),
    ("gpt-5", 400 * K),
    ("deepseek", 128 * K),
    ("kimi", 128 * K),
    ("qwen", 128 * K),
    ("glm", 128 * K),
    ("llama", 128 * K),
    ("mistral", 128 * K),
)
DEFAULT_WINDOW = 128 * K

_SUFFIX_1M = re.compile(r"\[1m\]\s*$", re.IGNORECASE)
# claude-opus-4-7, claude-sonnet-5, claude-haiku-5-5, claude-fable-5-2, with
# whatever around it (vertex_ai/, us.anthropic., -v1:0, @20250929...).
_CLAUDE = re.compile(r"claude-(opus|sonnet|haiku|fable|mythos)-(\d+)(?:[-.](\d{1,2})(?!\d))?")
_CLAUDE_OLD = re.compile(r"claude-(\d)(?:-\d)?-(opus|sonnet|haiku)")


@dataclass(frozen=True)
class Window:
    tokens: int
    source: str          # "set" | "claude" | "family" | "default"
    claude: bool         # Claude Code recognizes the model and sizes it itself
    variant_1m: bool     # a 200K Claude model with a 1M "[1m]" variant


def strip_1m(model: str) -> str:
    return _SUFFIX_1M.sub("", model or "").strip()


def _claude(name: str):
    """(native window, has a [1m] variant) of a Claude model, else None."""
    m = _CLAUDE.search(name)
    if m:
        family, major, minor = m.group(1), int(m.group(2)), int(m.group(3) or 0)
        version = (major, minor)
        if family in ("fable", "mythos"):
            return M, False
        if family == "opus":
            return (M, False) if version >= (4, 7) else (200 * K, version == (4, 6))
        if family == "sonnet":
            return (M, False) if version >= (5, 0) else (200 * K, version == (4, 6))
        return (M, False) if version >= (5, 5) else (200 * K, False)  # haiku
    if _CLAUDE_OLD.search(name):
        return 200 * K, False
    return None


def detect(model: Optional[str]) -> Window:
    """The window the model has, from its name alone."""
    name = (model or "").lower()
    claude = _claude(name)
    if claude is not None:
        native, variant = claude
        if variant and _SUFFIX_1M.search(name):
            native = M
        return Window(native, "claude", True, variant)
    if _SUFFIX_1M.search(name):
        return Window(M, "family", False, False)
    for family, size in OTHER_WINDOWS:
        if family in name:
            return Window(size, "family", False, False)
    return Window(DEFAULT_WINDOW, "default", False, False)


def effective(model: Optional[str], override: Optional[int] = None) -> Window:
    found = detect(model)
    if isinstance(override, int) and override > 0:
        return Window(override, "set", found.claude, found.variant_1m)
    return found


def parse(value) -> Optional[int]:
    """'1m', '200k', '400000', 1000000 -> tokens; '', 'auto', 0, None -> None.

    Raises ValueError for anything else.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("not a context window")
    if isinstance(value, int):
        tokens = value
    else:
        text = str(value).strip().lower().replace("_", "").replace(",", "")
        if text in ("", "auto", "0"):
            return None
        m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([km]?)", text)
        if not m:
            raise ValueError(f"not a context window: {value!r} (try 200k or 1m)")
        number = float(m.group(1))
        tokens = int(number * {"": 1, "k": K, "m": M}[m.group(2)])
    if tokens == 0:
        return None
    if not MIN_WINDOW <= tokens <= MAX_WINDOW:
        raise ValueError(f"a context window is between {MIN_WINDOW // K}k and {MAX_WINDOW // M}m tokens")
    return tokens


def label(tokens: Optional[int]) -> str:
    if not tokens:
        return "auto"
    if tokens % M == 0:
        return f"{tokens // M}M"
    if tokens % K == 0:
        return f"{tokens // K}K"
    return f"{tokens:,}"


def claude_code_env(model: str, override: Optional[int]) -> Dict[str, str]:
    """The model slots and context variables of the session's Claude Code.

    ``model`` is the model the gateway allows (without ``[1m]``).
    """
    model = strip_1m(model)
    window = effective(model, override)
    slot = model
    env: Dict[str, str] = {}
    if not window.claude:
        env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(window.tokens)
    elif window.source == "set":
        if window.tokens > 200 * K and window.variant_1m:
            slot = model + "[1m]"  # Claude Code strips it before calling the gateway
        elif window.tokens <= 200 * K:
            env["CLAUDE_CODE_DISABLE_1M_CONTEXT"] = "1"
        # Compact at the window that was set (Claude Code's default on a 1M
        # model is about 400K), never below its minimum.
        env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(max(window.tokens, _MIN_COMPACT))
    for name in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
                 "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL",
                 "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
                 "CLAUDE_CODE_SUBAGENT_MODEL"):
        env[name] = slot
    return env

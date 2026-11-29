"""Agent SDK messages -> channel events (contract, section 4.2).

    message.system     {"subtype", "data"}
    message.user       {"text", "parent_tool_use_id"?}
    message.assistant  {"message_id", "model", "parent_tool_use_id"?, "blocks": [...], "error"?}
    message.tool_result {"tool_use_id", "is_error", "content", "parent_tool_use_id"?, "truncated"?}
    result             {"session_id", "subtype", "is_error", "num_turns", "duration_ms",
                        "total_cost_usd"?, "usage", "model_usage", ...}

Large payloads are cut so one event stays small: tool results at 64 KB (the
full output of a Bash command goes to Command History through aida-hook),
string values of tool inputs at 64 KB, text blocks at 256 KB.
"""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
from typing import Any, Iterator, List, Optional, Tuple

from claude_agent_sdk import (
    AssistantMessage,
    ConversationResetMessage,
    RateLimitEvent,
    ResultMessage,
    ServerToolResultBlock,
    ServerToolUseBlock,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

TOOL_RESULT_LIMIT = 64 * 1024
INPUT_STRING_LIMIT = 64 * 1024
TEXT_LIMIT = 256 * 1024
RESULT_TEXT_LIMIT = 16 * 1024

# System messages that only drive Claude Code's own UI.
IGNORED_SYSTEM_SUBTYPES = frozenset({"ui_invalidate"})

# What the gateway says when an assessment's hard budget is reached (1a):
# "AIDA budget reached: ..." / "AIDA token cap reached: ...".
BUDGET_MARKERS = ("AIDA budget reached", "AIDA token cap reached")

Event = Tuple[str, dict]


def clip(text: str, limit: int) -> Tuple[str, bool]:
    """``text`` cut to at most ``limit`` UTF-8 bytes, and whether it was cut."""
    if text is None:
        return "", False
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= limit:
        return text, False
    return encoded[:limit].decode("utf-8", errors="ignore"), True


def _plain(value: Any) -> Any:
    """JSON-friendly copy of SDK values (dataclasses, nested dicts/lists)."""
    if is_dataclass(value) and not isinstance(value, type):
        return _plain(asdict(value))
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _clip_strings(value: Any, limit: int) -> Tuple[Any, bool]:
    if isinstance(value, str):
        return clip(value, limit)
    if isinstance(value, dict):
        out, cut = {}, False
        for k, v in value.items():
            out[k], c = _clip_strings(v, limit)
            cut = cut or c
        return out, cut
    if isinstance(value, list):
        out_list, cut = [], False
        for v in value:
            item, c = _clip_strings(v, limit)
            out_list.append(item)
            cut = cut or c
        return out_list, cut
    return value, False


def tool_result_text(content: Any) -> str:
    """A tool result as text: text blocks joined, other blocks named."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
                elif block.get("type") == "image":
                    parts.append("[image omitted]")
                else:
                    parts.append(f"[{block.get('type', 'block')} omitted]")
            else:
                parts.append(str(block))
        return "\n".join(parts)
    return str(content)


def _tool_result_event(block: ToolResultBlock, parent: Optional[str]) -> Event:
    text, cut = clip(tool_result_text(block.content), TOOL_RESULT_LIMIT)
    data = {"tool_use_id": block.tool_use_id, "is_error": bool(block.is_error), "content": text}
    if parent:
        data["parent_tool_use_id"] = parent
    if cut:
        data["truncated"] = True
    return "message.tool_result", data


def _assistant_block(block: Any) -> Optional[dict]:
    if isinstance(block, TextBlock):
        text, cut = clip(block.text, TEXT_LIMIT)
        out = {"type": "text", "text": text}
    elif isinstance(block, ThinkingBlock):
        text, cut = clip(block.thinking, TEXT_LIMIT)
        out = {"type": "thinking", "text": text}
    elif isinstance(block, ToolUseBlock):
        tool_input, cut = _clip_strings(_plain(block.input), INPUT_STRING_LIMIT)
        out = {"type": "tool_use", "tool_use_id": block.id, "name": block.name, "input": tool_input}
    elif isinstance(block, ServerToolUseBlock):
        tool_input, cut = _clip_strings(_plain(block.input), INPUT_STRING_LIMIT)
        out = {"type": "server_tool_use", "tool_use_id": block.id, "name": block.name,
               "input": tool_input}
    elif isinstance(block, ServerToolResultBlock):
        content, cut = _clip_strings(_plain(block.content), TOOL_RESULT_LIMIT)
        out = {"type": "server_tool_result", "tool_use_id": block.tool_use_id, "content": content}
    else:
        return None
    if cut:
        out["truncated"] = True
    return out


def mentions_budget(text: Optional[str]) -> bool:
    return bool(text) and any(marker in text for marker in BUDGET_MARKERS)


def assistant_text(message: AssistantMessage) -> str:
    return "\n".join(b.text for b in message.content if isinstance(b, TextBlock))


def translate(message: Any) -> List[Event]:
    """The events for one SDK message (none for the ones we don't relay)."""
    events: List[Event] = []
    if isinstance(message, AssistantMessage):
        blocks = [b for b in (_assistant_block(x) for x in message.content) if b is not None]
        # Tool results the CLI puts in an assistant message (rare) become
        # their own events, like in user messages.
        for block in message.content:
            if isinstance(block, ToolResultBlock):
                events.append(_tool_result_event(block, message.parent_tool_use_id))
        data = {
            "message_id": message.message_id,
            "model": message.model,
            "parent_tool_use_id": message.parent_tool_use_id,
            "blocks": blocks,
        }
        if message.error:
            data["error"] = message.error
        if message.stop_reason:
            data["stop_reason"] = message.stop_reason
        events.insert(0, ("message.assistant", data))
    elif isinstance(message, UserMessage):
        parent = message.parent_tool_use_id
        if isinstance(message.content, str):
            text, _ = clip(message.content, TEXT_LIMIT)
            events.append(("message.user", _user_data(text, parent)))
        else:
            texts = []
            for block in message.content:
                if isinstance(block, ToolResultBlock):
                    events.append(_tool_result_event(block, parent))
                elif isinstance(block, TextBlock):
                    texts.append(block.text)
            if texts:
                text, _ = clip("\n".join(texts), TEXT_LIMIT)
                events.insert(0, ("message.user", _user_data(text, parent)))
    elif isinstance(message, ResultMessage):
        events.append(("result", result_data(message)))
    elif isinstance(message, SystemMessage):
        if message.subtype not in IGNORED_SYSTEM_SUBTYPES:
            events.append(("message.system", {"subtype": message.subtype,
                                              "data": _plain(message.data or {})}))
    elif isinstance(message, RateLimitEvent):
        events.append(("message.system", {"subtype": "rate_limit",
                                          "data": _plain(message.rate_limit_info)}))
    elif isinstance(message, ConversationResetMessage):
        events.append(("message.system", {"subtype": "conversation_reset",
                                          "data": {"new_conversation_id": message.new_conversation_id}}))
    elif isinstance(message, StreamEvent):
        pass  # partial messages are off (include_partial_messages=False)
    return events


def _user_data(text: str, parent: Optional[str]) -> dict:
    data = {"text": text}
    if parent:
        data["parent_tool_use_id"] = parent
    return data


def result_data(message: ResultMessage) -> dict:
    data = {
        "session_id": message.session_id,
        "subtype": message.subtype,
        "is_error": bool(message.is_error),
        "num_turns": message.num_turns,
        "duration_ms": message.duration_ms,
        "duration_api_ms": message.duration_api_ms,
        "total_cost_usd": message.total_cost_usd,
        "usage": _plain(message.usage or {}),
        "model_usage": _plain(message.model_usage or {}),
        "stop_reason": message.stop_reason,
        "terminal_reason": message.terminal_reason,
    }
    if message.api_error_status is not None:
        data["api_error_status"] = message.api_error_status
    if message.errors:
        data["errors"] = [clip(str(e), RESULT_TEXT_LIMIT)[0] for e in message.errors[:20]]
    if message.is_error and message.result:
        data["result"] = clip(message.result, RESULT_TEXT_LIMIT)[0]
    return data


def iter_texts(message: Any) -> Iterator[str]:
    """Texts that may carry the gateway's budget refusal."""
    if isinstance(message, AssistantMessage):
        yield assistant_text(message)
    elif isinstance(message, ResultMessage):
        if message.result:
            yield message.result
        for err in message.errors or []:
            yield str(err)

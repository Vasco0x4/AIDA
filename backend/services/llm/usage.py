"""
Read token usage from Messages API responses, without touching them.

Streams: `message_start` carries the input side (input, cache write, cache
read) and `message_delta` carries cumulative counts, so the last value seen
wins. The meter is fed the exact bytes relayed to the client and only keeps
the event being parsed.
"""
import json
import math
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

# Content deltas are counted only to estimate output tokens when a stream
# stops before its final message_delta (client gone, upstream dropped).
_CHARS_PER_TOKEN = 4
_METERED_EVENTS = {"message_start", "message_delta", "message_stop", "error",
                   "content_block_start", "content_block_delta"}


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_creation_1h_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    web_search_requests: int = 0
    speed: Optional[str] = None

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_creation_input_tokens + self.cache_read_input_tokens

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.output_tokens

    def merge(self, raw: Optional[Dict[str, Any]]) -> None:
        """Apply a `usage` object; fields it carries replace the previous ones."""
        if not isinstance(raw, dict):
            return
        for name in ("input_tokens", "output_tokens", "cache_creation_input_tokens",
                     "cache_read_input_tokens"):
            value = raw.get(name)
            if isinstance(value, int) and value >= 0:
                setattr(self, name, value)
        creation = raw.get("cache_creation")
        if isinstance(creation, dict):
            one_hour = creation.get("ephemeral_1h_input_tokens")
            if isinstance(one_hour, int) and one_hour >= 0:
                self.cache_creation_1h_input_tokens = one_hour
        server_tools = raw.get("server_tool_use")
        if isinstance(server_tools, dict):
            searches = server_tools.get("web_search_requests")
            if isinstance(searches, int) and searches >= 0:
                self.web_search_requests = searches
        if isinstance(raw.get("speed"), str):
            self.speed = raw["speed"]


@dataclass
class StreamMeter:
    """Incremental SSE parser that records usage as the bytes go by."""

    usage: Usage = field(default_factory=Usage)
    response_model: Optional[str] = None
    message_id: Optional[str] = None
    stop_reason: Optional[str] = None
    error_type: Optional[str] = None
    started: bool = False
    finished: bool = False  # message_stop seen
    saw_final_delta: bool = False
    delta_chars: int = 0
    block_types: list = field(default_factory=list)
    tool_names: list = field(default_factory=list)
    _buffer: bytes = b""

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._buffer += chunk
        while True:
            # Events end with a blank line; accept \n\n and \r\n\r\n.
            cut = self._buffer.find(b"\n\n")
            cut_crlf = self._buffer.find(b"\r\n\r\n")
            if cut == -1 and cut_crlf == -1:
                break
            if cut_crlf != -1 and (cut == -1 or cut_crlf < cut):
                raw, self._buffer = self._buffer[:cut_crlf], self._buffer[cut_crlf + 4:]
            else:
                raw, self._buffer = self._buffer[:cut], self._buffer[cut + 2:]
            self._handle(raw)
        # A runaway event without separators must not grow forever.
        if len(self._buffer) > 8 * 1024 * 1024:
            self._buffer = b""

    def _handle(self, raw: bytes) -> None:
        event = None
        data_lines = []
        for line in raw.decode("utf-8", errors="replace").splitlines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
        if not data_lines:
            return
        data = "\n".join(data_lines)
        if event is not None and event not in _METERED_EVENTS:
            return  # ping, content_block_stop...: nothing to count
        try:
            payload = json.loads(data)
        except ValueError:
            return
        if not isinstance(payload, dict):
            return
        kind = payload.get("type") or event
        if kind == "message_start":
            self.started = True
            message = payload.get("message") or {}
            if isinstance(message, dict):
                self.message_id = message.get("id") or self.message_id
                if isinstance(message.get("model"), str):
                    self.response_model = message["model"]
                self.usage.merge(message.get("usage"))
        elif kind == "message_delta":
            self.saw_final_delta = True
            self.usage.merge(payload.get("usage"))
            delta = payload.get("delta")
            if isinstance(delta, dict) and delta.get("stop_reason"):
                self.stop_reason = delta["stop_reason"]
        elif kind == "message_stop":
            self.finished = True
        elif kind == "content_block_start":
            block = payload.get("content_block")
            if isinstance(block, dict) and isinstance(block.get("type"), str):
                self.block_types.append(block["type"])
                if block["type"] == "tool_use" and isinstance(block.get("name"), str):
                    self.tool_names.append(block["name"])
        elif kind == "content_block_delta":
            delta = payload.get("delta")
            if isinstance(delta, dict):
                for key in ("text", "partial_json", "thinking"):
                    value = delta.get(key)
                    if isinstance(value, str):
                        self.delta_chars += len(value)
        elif kind == "error":
            err = payload.get("error")
            if isinstance(err, dict) and isinstance(err.get("type"), str):
                self.error_type = err["type"]

    def final_usage(self) -> Usage:
        """Usage to bill. Without the final message_delta, estimate the output."""
        if not self.saw_final_delta:
            estimate = math.ceil(self.delta_chars / _CHARS_PER_TOKEN)
            self.usage.output_tokens = max(self.usage.output_tokens, estimate)
        return self.usage


def usage_from_message(body: bytes) -> tuple[Usage, Optional[str]]:
    """Usage and model of a non-streamed Messages response."""
    usage = Usage()
    try:
        payload = json.loads(body)
    except ValueError:
        return usage, None
    if not isinstance(payload, dict):
        return usage, None
    usage.merge(payload.get("usage"))
    model = payload.get("model") if isinstance(payload.get("model"), str) else None
    return usage, model

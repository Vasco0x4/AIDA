"""Frames of the aida-agentd channel: JSON text, one envelope per frame.

    {"v": 1, "type": "...", "id": "<uuid>", "ts": "<ISO 8601>",
     "session_id": "..."?, "data": {...}}
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from . import PROTOCOL_VERSION

# Session states (contract, section 3.2).
STATES = (
    "idle", "starting", "running", "waiting_approval", "interrupted",
    "budget_reached", "error", "ended", "held_by_terminal",
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def envelope(type_: str, data: Optional[dict] = None, session_id: Optional[str] = None) -> dict:
    env: dict[str, Any] = {
        "v": PROTOCOL_VERSION,
        "type": type_,
        "id": str(uuid.uuid4()),
        "ts": now_iso(),
        "data": data or {},
    }
    if session_id:
        env["session_id"] = session_id
    return env


def dumps(env: dict) -> str:
    # default=str: SDK payloads may carry values json can't encode as is.
    return json.dumps(env, ensure_ascii=False, default=str)


def parse(raw: Any) -> Optional[dict]:
    """The envelope in a received frame, or None when it isn't a valid one."""
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    try:
        env = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(env, dict) or env.get("v") != PROTOCOL_VERSION:
        return None
    if not isinstance(env.get("type"), str):
        return None
    data = env.get("data")
    if data is None:
        env["data"] = {}
    elif not isinstance(data, dict):
        return None
    return env

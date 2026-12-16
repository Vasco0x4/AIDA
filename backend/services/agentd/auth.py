"""
Who may use /api/agentd/command-log (aida-hook, in the agent containers).

- only clients with a private address, like the LLM gateway: agent containers
  reach the backend over their assessment's Docker bridge;
- never through the reverse proxy: Nginx sets X-Real-IP / X-Forwarded-For on
  what it forwards (and blocks /api/agentd/ anyway), aida-hook never does;
- with an agent-scope MCP key bound to an assessment (``AIDA_AGENT_KEY``),
  whose owner is active. The connection is tied to that assessment.

bcrypt makes a key check slow (~0.2 s): a key that matched is remembered for
a few minutes by its SHA-256, and its row (revocation, owner) is still read
on every call.
"""
import hashlib
import time
from dataclasses import dataclass
from typing import Mapping, Optional

from auth import _ip_matches_policy, _match_api_key
from database import SessionLocal
from models.api_key import ApiKey

PROXY_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded")
_CACHE_TTL = 300.0
_CACHE_MAX = 1024
_cache: dict = {}


@dataclass(frozen=True)
class AgentIdentity:
    key_id: int
    assessment_id: int
    owner_user_id: int


def client_refusal(client_host: Optional[str], headers: Mapping[str, str]) -> Optional[str]:
    """Why this client may not use the agent endpoints (None: it may)."""
    if any(name in headers for name in PROXY_HEADERS):
        return "the agent channel is not available through the reverse proxy"
    if not _ip_matches_policy(client_host, "lan"):
        return "the agent channel only accepts private network clients"
    return None


def bearer(headers: Mapping[str, str]) -> Optional[str]:
    value = headers.get("authorization", "")
    if value[:7].lower() == "bearer ":
        return value[7:].strip() or None
    return None


def _usable(key: Optional[ApiKey]) -> bool:
    return (key is not None and key.revoked_at is None and key.scope == "agent"
            and key.assessment_id is not None and key.owner is not None and key.owner.is_active)


def authenticate_agent_key(token: Optional[str]) -> Optional[AgentIdentity]:
    """The agent identity behind ``token``, or None. Blocking (bcrypt): call it
    from a worker thread."""
    if not token or not token.startswith("aida_sk_"):
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.monotonic()
    with SessionLocal() as db:
        cached = _cache.get(digest)
        key = None
        if cached is not None and cached[1] > now:
            key = db.get(ApiKey, cached[0])
        if key is None:
            key = _match_api_key(db, token)
            if key is not None:
                if len(_cache) >= _CACHE_MAX:
                    _cache.clear()
                _cache[digest] = (key.id, now + _CACHE_TTL)
        if not _usable(key):
            _cache.pop(digest, None)
            return None
        return AgentIdentity(key_id=key.id, assessment_id=key.assessment_id,
                             owner_user_id=key.owner_user_id)


def clear_cache() -> None:
    _cache.clear()

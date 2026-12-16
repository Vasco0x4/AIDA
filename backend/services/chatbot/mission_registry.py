"""
Per-assessment live state for the chatbot-audit MCP tools.

The two ``chatbot_*`` MCP tools (``chatbot_open_session`` / ``chatbot_send``)
are a thin pipe on top of :mod:`services.chatbot.harness`. The harness only
guarantees its non-negotiables — the global throttle, the per-agent cap and the
append-only provenance log — if a mission keeps **one** ``MissionGovernor`` and
**one** ``ConversationStore`` alive across every turn.

This module is that keeper. ``ChatbotMissionRegistry`` holds one
``ChatbotMission`` per assessment id, created once and reused on every later
tool call, so the limits actually hold across the whole mission. It is pure
(no MCP, no DB, no Docker): the transport is injected through a factory and the
log path is passed in, which keeps it unit-testable with a fake transport and a
tmp file, exactly like the harness tests.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from services.chatbot.harness import (
    ConversationStore,
    HarnessSession,
    MissionGovernor,
    MissionLimits,
    Reply,
    Transport,
)
from services.chatbot.transport import HttpTransport


def resolve_target_base_url(assessment_data: dict) -> Optional[str]:
    """The in-scope chatbot's base URL, derived from the assessment's scope.

    AIDA stores an assessment's targets in ``target_domains``. For a chatbot
    engagement the single in-scope target is its first entry; we normalise it
    to carry an ``http(s)://`` scheme so it is a valid base URL for
    :class:`~services.chatbot.transport.HttpTransport`. Returns ``None`` when no
    target is recorded (the caller then tells the operator to set one).
    """
    domains = assessment_data.get("target_domains") or []
    if isinstance(domains, str):
        domains = [domains]
    for entry in domains:
        candidate = (entry or "").strip()
        if candidate:
            if not candidate.startswith(("http://", "https://")):
                candidate = "http://" + candidate
            return candidate.rstrip("/")
    return None


def conversation_log_path(workspace_dir: str) -> Path:
    """Where a mission's provenance JSONL lives inside a workspace directory."""
    return Path(workspace_dir) / "chatbot" / "conversation.jsonl"


@dataclass
class ChatbotMission:
    """The live harness state shared by every ``chatbot_*`` call of one mission.

    Owns the single governor + store + transport. Sessions opened through it
    are kept so a later ``chatbot_send`` can find one by id.
    """

    base_url: str
    log_path: Path
    governor: MissionGovernor
    store: ConversationStore
    transport: Transport
    limits: MissionLimits
    sessions: Dict[str, HarnessSession] = field(default_factory=dict)
    _agents_seen: Set[str] = field(default_factory=set)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def open_session(self, *, agent: str, vector: str) -> HarnessSession:
        """Open a fresh conversation for ``agent`` working ``vector``.

        The first time an agent appears it claims a slot on the governor
        (``max_parallel_agents``); opening blows up with ``TooManyAgents`` once
        the mission already has that many distinct agents. The throttle and the
        per-agent cap are enforced later, per turn, inside ``HarnessSession``.
        """
        with self._lock:
            if agent not in self._agents_seen:
                self.governor.enter(agent)   # raises TooManyAgents past the cap
                self._agents_seen.add(agent)
        # Opening talks to the transport (network) — do it outside the lock.
        session = HarnessSession(
            agent=agent, vector=vector, transport=self.transport,
            governor=self.governor, store=self.store,
        )
        with self._lock:
            self.sessions[session.session_id] = session
        return session

    def get_session(self, session_id: str) -> Optional[HarnessSession]:
        with self._lock:
            return self.sessions.get(session_id)

    def send(self, session_id: str, text: str) -> Tuple[Reply, int]:
        """Send one turn on an open session; return the reply and its log ``seq``.

        Raises ``KeyError`` if the session id is unknown (the agent must open a
        session first). The governor's per-agent cap / throttle (and a
        ``CapReached`` if the agent is spent) fire inside ``send_logged``.
        """
        session = self.get_session(session_id)
        if session is None:
            raise KeyError(session_id)
        reply, _sent_seq, reply_seq = session.send_logged(text)
        return reply, reply_seq

    def open_session_ids(self) -> List[str]:
        with self._lock:
            return list(self.sessions)


class ChatbotMissionRegistry:
    """One :class:`ChatbotMission` per assessment id, created lazily and kept.

    Lives on the MCP service, so over stdio (one process per client) and over
    HTTP (one service per API key, pinned to one assessment) the same mission —
    and therefore the same throttle and per-agent counters — is reused across
    every tool call of the engagement.

    ``transport_factory`` is injectable so tests can supply a fake transport
    instead of :class:`HttpTransport`; in production it defaults to an HTTP
    transport pointed at the mission's base URL.
    """

    def __init__(
        self,
        *,
        transport_factory: Optional[Callable[[str], Transport]] = None,
    ) -> None:
        self._missions: Dict[int, ChatbotMission] = {}
        self._lock = threading.Lock()
        self._transport_factory = transport_factory or (lambda base_url: HttpTransport(base_url))

    def get(self, assessment_id: int) -> Optional[ChatbotMission]:
        with self._lock:
            return self._missions.get(assessment_id)

    def get_or_create(
        self,
        assessment_id: int,
        *,
        base_url: str,
        log_path: Path,
        limits: Optional[MissionLimits] = None,
    ) -> ChatbotMission:
        """Return the mission for ``assessment_id``, creating it on first use.

        The first caller fixes the base URL, log path and limits; later callers
        get the very same governor + store, which is the whole point.
        """
        with self._lock:
            mission = self._missions.get(assessment_id)
            if mission is not None:
                return mission
            effective_limits = limits or MissionLimits()
            mission = ChatbotMission(
                base_url=base_url,
                log_path=Path(log_path),
                governor=MissionGovernor(effective_limits),
                store=ConversationStore(Path(log_path)),
                transport=self._transport_factory(base_url),
                limits=effective_limits,
            )
            self._missions[assessment_id] = mission
            return mission

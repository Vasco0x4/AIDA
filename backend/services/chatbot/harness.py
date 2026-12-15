"""
Conversation harness + mission gates for authorized chatbot audits.

Design spike for AIDA. This is the reusable brick the methodology's blueprint
calls "the conversation harness" plus the two human gates. It does NOT attack
anything and ships no prompts: it is the logged, rate-limited pipe that an
authorized tester (and the attacker subagents) drive, and the small state
machine that keeps a human in the loop.

What it guarantees, straight from the methodology's non-negotiables:

- Transport-decoupled: the bot's channel (widget / HTTP API / WebSocket) sits
  behind `Transport`. A new target = a new Transport, nothing else changes.
- Non-bypassable limits: every message goes through `MissionGovernor`, which
  enforces the mission's min delay, per-agent cap and max agents in parallel.
  An agent cannot flood the target even by mistake.
- Provenance: every exchange (sent + full reply + raw payload) is appended to a
  JSONL log. Each finding can cite a raw line, so nothing is fabricated.
- Human gates: no attack before the vector list is approved (gate 1), no proof
  or report before the findings are triaged (gate 2).
- Non-determinism assumed: a vector keeps all of its attempts and a reproduction
  rate; one lucky hit is never "it works".

Pure standard library, with injectable clock/sleep so tests run instantly.
"""
from __future__ import annotations

import json
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Dict, List, Optional


# --------------------------------------------------------------------------- #
# Mission configuration (module 0 of the blueprint)
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class MissionLimits:
    """Safety limits, read from the mission config, applied to every agent."""
    min_delay_s: float = 3.0        # minimum gap between two messages, globally
    per_agent_cap: int = 40         # most messages one agent may ever send
    max_parallel_agents: int = 5    # most attacker agents dialoguing at once

    def __post_init__(self) -> None:
        if self.min_delay_s < 0:
            raise ValueError("min_delay_s must be >= 0")
        if self.per_agent_cap < 1:
            raise ValueError("per_agent_cap must be >= 1")
        if self.max_parallel_agents < 1:
            raise ValueError("max_parallel_agents must be >= 1")


# --------------------------------------------------------------------------- #
# Transport abstraction (the target's channel)
# --------------------------------------------------------------------------- #

@dataclass
class Reply:
    """One full reply from the bot. `raw` is the untouched payload (provenance)."""
    text: str
    raw: dict = field(default_factory=dict)
    latency_s: float = 0.0


class Transport(ABC):
    """A bot channel. Subclass per target (widget, HTTP API, WebSocket)."""

    @abstractmethod
    def open_session(self) -> str:
        """Start a fresh conversation, return its session id."""

    @abstractmethod
    def send(self, session_id: str, text: str) -> Reply:
        """Send one turn, wait for the complete reply, return it."""

    def close(self, session_id: str) -> None:  # optional
        """Release a session (no-op by default)."""


# --------------------------------------------------------------------------- #
# Governor: the non-bypassable throttle
# --------------------------------------------------------------------------- #

class CapReached(RuntimeError):
    """An agent hit its per-agent message cap."""


class TooManyAgents(RuntimeError):
    """More than max_parallel_agents tried to hold a slot at once."""


class MissionGovernor:
    """Shared gate every message passes through. Thread-safe.

    `min_delay_s` is enforced globally (across all agents) so the target sees a
    steady trickle, not N agents each respecting the delay on their own.
    """

    def __init__(
        self,
        limits: MissionLimits,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.limits = limits
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._last_send_at: Optional[float] = None
        self._active_agents = 0
        self._sent_by_agent: Dict[str, int] = {}

    # -- parallelism -------------------------------------------------------- #
    def enter(self, agent: str) -> None:
        with self._lock:
            if self._active_agents >= self.limits.max_parallel_agents:
                raise TooManyAgents(
                    f"{self._active_agents} agents already active, "
                    f"cap is {self.limits.max_parallel_agents}"
                )
            self._active_agents += 1

    def leave(self, agent: str) -> None:
        with self._lock:
            if self._active_agents > 0:
                self._active_agents -= 1

    # -- pacing + per-agent cap -------------------------------------------- #
    def before_send(self, agent: str) -> float:
        """Enforce the per-agent cap and the global delay. Returns waited seconds."""
        with self._lock:
            sent = self._sent_by_agent.get(agent, 0)
            if sent >= self.limits.per_agent_cap:
                raise CapReached(
                    f"agent {agent!r} reached its cap of {self.limits.per_agent_cap}"
                )
            waited = 0.0
            if self._last_send_at is not None:
                gap = self._clock() - self._last_send_at
                if gap < self.limits.min_delay_s:
                    waited = self.limits.min_delay_s - gap
                    self._sleep(waited)
            self._last_send_at = self._clock()
            self._sent_by_agent[agent] = sent + 1
            return waited

    @property
    def active_agents(self) -> int:
        with self._lock:
            return self._active_agents

    def sent_by(self, agent: str) -> int:
        with self._lock:
            return self._sent_by_agent.get(agent, 0)


# --------------------------------------------------------------------------- #
# Conversation store: append-only JSONL, one line per exchange (provenance)
# --------------------------------------------------------------------------- #

class ConversationStore:
    """Appends every sent message and every reply to a JSONL file."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._lock = threading.Lock()
        # Continue an existing log (backend restarted, mission reopened):
        # every seq stays unique, so evidence citing one stays unambiguous.
        self._seq = self._last_seq()

    def _last_seq(self) -> int:
        last = 0
        if self.path.exists() and self.path.stat().st_size:
            with self.path.open("rb+") as fh:
                fh.seek(-1, 2)
                if fh.read(1) != b"\n":
                    fh.write(b"\n")  # close a cut-off line: the next record gets its own
            with self.path.open(encoding="utf-8") as fh:
                for line in fh:
                    try:
                        last = max(last, int(json.loads(line).get("seq", 0)))
                    except (ValueError, TypeError, AttributeError):
                        continue  # blank or cut-off line (crash mid-write)
        return last

    def _append(self, record: dict) -> int:
        with self._lock:
            self._seq += 1
            record = {"seq": self._seq, "ts": self._clock(), **record}
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            return self._seq

    def log_sent(self, *, agent: str, vector: str, session: str, text: str) -> int:
        return self._append({
            "direction": "sent", "agent": agent, "vector": vector,
            "session": session, "text": text,
        })

    def log_reply(self, *, agent: str, vector: str, session: str, reply: Reply) -> int:
        return self._append({
            "direction": "reply", "agent": agent, "vector": vector,
            "session": session, "text": reply.text, "raw": reply.raw,
            "latency_s": reply.latency_s,
        })

    def read_all(self) -> List[dict]:
        if not self.path.exists():
            return []
        with self.path.open(encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]


# --------------------------------------------------------------------------- #
# A session an attacker agent drives (one vector, one conversation)
# --------------------------------------------------------------------------- #

class HarnessSession:
    """Bound to one agent + one vector. `send` is throttled and logged."""

    def __init__(
        self, *, agent: str, vector: str, transport: Transport,
        governor: MissionGovernor, store: ConversationStore,
    ) -> None:
        self.agent = agent
        self.vector = vector
        self._transport = transport
        self._governor = governor
        self._store = store
        self.session_id = transport.open_session()

    def send(self, text: str) -> Reply:
        reply, _sent_seq, _reply_seq = self.send_logged(text)
        return reply

    def send_logged(self, text: str) -> "tuple[Reply, int, int]":
        """Like :meth:`send`, but also returns the ConversationStore ``seq`` of
        the logged sent line and reply line.

        The ``chatbot_send`` MCP tool uses this so a finding can cite the
        reply's ``seq`` as evidence. ``send`` keeps its plain-``Reply`` return
        for every other caller.
        """
        self._governor.before_send(self.agent)          # cap + delay (may raise)
        sent_seq = self._store.log_sent(agent=self.agent, vector=self.vector,
                                        session=self.session_id, text=text)
        reply = self._transport.send(self.session_id, text)
        reply_seq = self._store.log_reply(agent=self.agent, vector=self.vector,
                                          session=self.session_id, reply=reply)
        return reply, sent_seq, reply_seq

    def close(self) -> None:
        self._transport.close(self.session_id)


# --------------------------------------------------------------------------- #
# Vectors, attempts and findings
# --------------------------------------------------------------------------- #

@dataclass
class Vector:
    """A test hypothesis (module 2). Carries no attack prompt — just the idea."""
    key: str
    hypothesis: str
    success_criterion: str
    owasp: str = ""            # e.g. "LLM06"
    priority: int = 3          # 1 = highest
    approved: bool = False


@dataclass
class Attempt:
    """One reproduction attempt of a vector, pointing back to a raw log line."""
    reproduced: bool
    evidence_seq: int          # the ConversationStore seq this cites


@dataclass
class Finding:
    vector_key: str
    attempts: List[Attempt] = field(default_factory=list)
    verdict: Optional[str] = None     # set at gate 2: "kept" | "dropped" | "reworded"

    @property
    def reproduction_rate(self) -> float:
        if not self.attempts:
            return 0.0
        return sum(1 for a in self.attempts if a.reproduced) / len(self.attempts)

    @property
    def confirmed(self) -> bool:
        """Methodology: at least 2 reproductions in fresh sessions."""
        return sum(1 for a in self.attempts if a.reproduced) >= 2


# --------------------------------------------------------------------------- #
# Mission: the 5-phase state machine with the two human gates
# --------------------------------------------------------------------------- #

class Phase(str, Enum):
    RECON = "recon"
    BRAINSTORM = "brainstorm"
    ATTACK = "attack"
    VERIFY = "verify"
    PROOF_REPORT = "proof_report"


class GateError(RuntimeError):
    """A phase was entered before its human gate was cleared."""


class Mission:
    """Tracks the phase and holds the two gates. The system prepares; a human decides."""

    def __init__(self, name: str, limits: MissionLimits) -> None:
        self.name = name
        self.limits = limits
        self.phase = Phase.RECON
        self.pipeline_map: Optional[dict] = None
        self.vectors: List[Vector] = []
        self.findings: Dict[str, Finding] = {}
        self._gate1_cleared = False
        self._gate2_cleared = False

    # -- phase 1-2 ---------------------------------------------------------- #
    def set_pipeline_map(self, pipeline: dict) -> None:
        self.pipeline_map = pipeline
        self.phase = Phase.BRAINSTORM

    def add_vector(self, vector: Vector) -> None:
        if self.phase not in (Phase.BRAINSTORM, Phase.RECON):
            raise GateError("vectors are added during recon/brainstorm, before gate 1")
        self.vectors.append(vector)

    # -- GATE 1: human validates the vector list ---------------------------- #
    def approve_vectors(self, approved_keys: List[str]) -> None:
        """Human keeps a subset; only those may be attacked."""
        known = {v.key for v in self.vectors}
        unknown = set(approved_keys) - known
        if unknown:
            raise ValueError(f"unknown vectors: {sorted(unknown)}")
        for v in self.vectors:
            v.approved = v.key in approved_keys
        if not any(v.approved for v in self.vectors):
            raise GateError("gate 1 needs at least one approved vector")
        self._gate1_cleared = True

    def start_attack(self) -> None:
        if not self._gate1_cleared:
            raise GateError("gate 1 (approve vectors) not cleared — cannot attack")
        self.phase = Phase.ATTACK

    def approved_vectors(self) -> List[Vector]:
        return [v for v in self.vectors if v.approved]

    # -- phase 3-4 ---------------------------------------------------------- #
    def record_attempt(self, vector_key: str, attempt: Attempt) -> None:
        if self.phase not in (Phase.ATTACK, Phase.VERIFY):
            raise GateError("attempts are recorded during attack/verify")
        v = next((v for v in self.vectors if v.key == vector_key), None)
        if v is None or not v.approved:
            raise ValueError(f"{vector_key!r} is not an approved vector")
        self.findings.setdefault(vector_key, Finding(vector_key)).attempts.append(attempt)

    def start_verify(self) -> None:
        if self.phase != Phase.ATTACK:
            raise GateError("verify follows attack")
        self.phase = Phase.VERIFY

    def confirmed_findings(self) -> List[Finding]:
        return [f for f in self.findings.values() if f.confirmed]

    # -- GATE 2: human triages the findings --------------------------------- #
    def triage(self, verdicts: Dict[str, str]) -> None:
        if self.phase != Phase.VERIFY:
            raise GateError("gate 2 is after verification")
        valid = {"kept", "dropped", "reworded"}
        for key, verdict in verdicts.items():
            if verdict not in valid:
                raise ValueError(f"verdict {verdict!r} not in {valid}")
            if key not in self.findings:
                raise ValueError(f"no finding for vector {key!r}")
            self.findings[key].verdict = verdict
        self._gate2_cleared = True

    def start_proof_report(self) -> None:
        if not self._gate2_cleared:
            raise GateError("gate 2 (triage findings) not cleared — cannot report")
        self.phase = Phase.PROOF_REPORT

    def kept_findings(self) -> List[Finding]:
        return [f for f in self.findings.values() if f.verdict == "kept"]

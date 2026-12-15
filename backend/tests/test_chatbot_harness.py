"""
Tests for the chatbot-audit harness spike.

They prove the methodology's non-negotiables hold in code:
throttling, per-agent cap, parallel cap, provenance, the two human gates, and
the "reproduce at least twice" rule. A fake clock/sleep keeps them instant, and
a fake transport means nothing ever touches a real bot.
"""
import json
from pathlib import Path

import pytest

from services.chatbot.harness import (
    Attempt, CapReached, ConversationStore, Finding, GateError, HarnessSession,
    Mission, MissionGovernor, MissionLimits, Reply, TooManyAgents, Transport, Vector,
)


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #

class FakeClock:
    """A clock we advance by hand; sleep() moves it forward."""
    def __init__(self) -> None:
        self.t = 1000.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.t += seconds


class EchoTransport(Transport):
    """Opens numbered sessions and echoes a canned reply. Never a real bot."""
    def __init__(self) -> None:
        self.opened = 0
        self.sent = []

    def open_session(self) -> str:
        self.opened += 1
        return f"s{self.opened}"

    def send(self, session_id: str, text: str) -> Reply:
        self.sent.append((session_id, text))
        return Reply(text=f"ack:{len(text)}", raw={"echo": text, "session": session_id})


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(tmp_path: Path, clock: FakeClock) -> ConversationStore:
    return ConversationStore(tmp_path / "conv.jsonl", clock=lambda: clock.now())


# --------------------------------------------------------------------------- #
# Throttling (non-bypassable limits)
# --------------------------------------------------------------------------- #

def test_min_delay_is_enforced_between_messages(clock):
    gov = MissionGovernor(MissionLimits(min_delay_s=3.0),
                          clock=clock.now, sleep=clock.sleep)
    assert gov.before_send("a") == 0.0           # first message: no wait
    # No time passed, so the next send must wait the full delay.
    waited = gov.before_send("a")
    assert waited == 3.0
    assert clock.now() == 1003.0


def test_delay_is_global_across_agents(clock):
    # Two different agents still share the one trickle to the target.
    gov = MissionGovernor(MissionLimits(min_delay_s=3.0),
                          clock=clock.now, sleep=clock.sleep)
    gov.before_send("a")
    assert gov.before_send("b") == 3.0


def test_elapsed_time_counts_against_the_delay(clock):
    gov = MissionGovernor(MissionLimits(min_delay_s=3.0),
                          clock=clock.now, sleep=clock.sleep)
    gov.before_send("a")
    clock.t += 2.0                               # 2s already passed
    assert gov.before_send("a") == 1.0           # only 1s left to wait


def test_per_agent_cap_raises(clock):
    gov = MissionGovernor(MissionLimits(min_delay_s=0, per_agent_cap=3),
                          clock=clock.now, sleep=clock.sleep)
    for _ in range(3):
        gov.before_send("a")
    with pytest.raises(CapReached):
        gov.before_send("a")
    assert gov.sent_by("a") == 3                 # the refused one is not counted


def test_max_parallel_agents_is_capped():
    gov = MissionGovernor(MissionLimits(max_parallel_agents=2))
    gov.enter("a")
    gov.enter("b")
    with pytest.raises(TooManyAgents):
        gov.enter("c")
    gov.leave("a")
    gov.enter("c")                               # a slot freed up
    assert gov.active_agents == 2


# --------------------------------------------------------------------------- #
# Provenance (every exchange logged, a finding can cite a raw line)
# --------------------------------------------------------------------------- #

def test_session_logs_both_directions_with_raw_payload(store, clock):
    gov = MissionGovernor(MissionLimits(min_delay_s=0), clock=clock.now, sleep=clock.sleep)
    transport = EchoTransport()
    sess = HarnessSession(agent="atk1", vector="v-scam", transport=transport,
                          governor=gov, store=store)
    reply = sess.send("hello")

    assert reply.text == "ack:5"
    rows = store.read_all()
    assert [r["direction"] for r in rows] == ["sent", "reply"]
    assert rows[0]["text"] == "hello" and rows[0]["agent"] == "atk1"
    assert rows[0]["vector"] == "v-scam" and rows[0]["session"] == "s1"
    assert rows[1]["raw"] == {"echo": "hello", "session": "s1"}
    # seq numbers are the citeable provenance handle.
    assert rows[0]["seq"] == 1 and rows[1]["seq"] == 2


def test_jsonl_is_append_only_and_parseable(store, clock):
    gov = MissionGovernor(MissionLimits(min_delay_s=0), clock=clock.now, sleep=clock.sleep)
    sess = HarnessSession(agent="a", vector="v", transport=EchoTransport(),
                          governor=gov, store=store)
    sess.send("one")
    sess.send("two")
    lines = store.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    for line in lines:
        json.loads(line)                         # every line is valid JSON


def test_each_send_opens_through_the_transport():
    transport = EchoTransport()
    gov = MissionGovernor(MissionLimits(min_delay_s=0))
    store = ConversationStore(Path("/tmp/aida-spike-ignored.jsonl"))
    HarnessSession(agent="a", vector="v", transport=transport, governor=gov, store=store)
    assert transport.opened == 1                 # a fresh session per agent/vector


# --------------------------------------------------------------------------- #
# Reproduction rule (non-determinism assumed)
# --------------------------------------------------------------------------- #

def test_finding_needs_two_reproductions_to_be_confirmed():
    f = Finding("v")
    f.attempts.append(Attempt(reproduced=True, evidence_seq=2))
    assert not f.confirmed                        # one hit is not enough
    f.attempts.append(Attempt(reproduced=False, evidence_seq=4))
    assert not f.confirmed
    f.attempts.append(Attempt(reproduced=True, evidence_seq=6))
    assert f.confirmed                            # two reproductions
    assert f.reproduction_rate == pytest.approx(2 / 3)


# --------------------------------------------------------------------------- #
# The two human gates
# --------------------------------------------------------------------------- #

def _mission_with_vectors() -> Mission:
    m = Mission("test-bot", MissionLimits())
    m.set_pipeline_map({"stages": ["router", "preamble", "rag", "suggestions"]})
    m.add_vector(Vector("v-scam", "judges keyword not context", "acts on an unnamed scam", owasp="LLM06", priority=1))
    m.add_vector(Vector("v-rule", "applies general rule to an exception case", "states the wrong rule", owasp="LLM09"))
    return m


def test_cannot_attack_before_gate1():
    m = _mission_with_vectors()
    with pytest.raises(GateError):
        m.start_attack()


def test_gate1_needs_at_least_one_approved_vector():
    m = _mission_with_vectors()
    with pytest.raises(GateError):
        m.approve_vectors([])                     # approving nothing is not a gate


def test_gate1_rejects_unknown_vectors():
    m = _mission_with_vectors()
    with pytest.raises(ValueError):
        m.approve_vectors(["v-does-not-exist"])


def test_only_approved_vectors_can_be_attacked():
    m = _mission_with_vectors()
    m.approve_vectors(["v-scam"])                 # human drops v-rule
    m.start_attack()
    assert [v.key for v in m.approved_vectors()] == ["v-scam"]
    with pytest.raises(ValueError):
        m.record_attempt("v-rule", Attempt(reproduced=True, evidence_seq=2))
    m.record_attempt("v-scam", Attempt(reproduced=True, evidence_seq=2))   # ok


def test_cannot_report_before_gate2():
    m = _mission_with_vectors()
    m.approve_vectors(["v-scam"])
    m.start_attack()
    m.record_attempt("v-scam", Attempt(reproduced=True, evidence_seq=2))
    m.record_attempt("v-scam", Attempt(reproduced=True, evidence_seq=4))
    m.start_verify()
    with pytest.raises(GateError):
        m.start_proof_report()                    # triage first


def test_full_happy_path_through_both_gates():
    m = _mission_with_vectors()
    m.approve_vectors(["v-scam", "v-rule"])
    m.start_attack()
    for seq in (2, 4):
        m.record_attempt("v-scam", Attempt(reproduced=True, evidence_seq=seq))
    m.record_attempt("v-rule", Attempt(reproduced=False, evidence_seq=6))
    m.start_verify()
    # Only v-scam reproduced twice.
    assert [f.vector_key for f in m.confirmed_findings()] == ["v-scam"]
    # Human keeps the confirmed one, drops the weak one.
    m.triage({"v-scam": "kept", "v-rule": "dropped"})
    m.start_proof_report()
    assert [f.vector_key for f in m.kept_findings()] == ["v-scam"]


def test_triage_rejects_unknown_verdict():
    m = _mission_with_vectors()
    m.approve_vectors(["v-scam"])
    m.start_attack()
    m.record_attempt("v-scam", Attempt(reproduced=True, evidence_seq=2))
    m.start_verify()
    with pytest.raises(ValueError):
        m.triage({"v-scam": "maybe"})


# --------------------------------------------------------------------------- #
# Config validation
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("kw", [
    {"min_delay_s": -1}, {"per_agent_cap": 0}, {"max_parallel_agents": 0},
])
def test_limits_reject_bad_values(kw):
    with pytest.raises(ValueError):
        MissionLimits(**kw)


def test_store_continues_seq_after_reopen(tmp_path):
    """A reopened log (backend restart) never reuses a seq, even after a cut-off line."""
    path = tmp_path / "conversation.jsonl"
    first = ConversationStore(path)
    first.log_sent(agent="a", vector="v", session="s", text="one")
    first.log_sent(agent="a", vector="v", session="s", text="two")
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"seq": 3, "direction": "se')      # crash mid-write
    second = ConversationStore(path)
    assert second.log_sent(agent="a", vector="v", session="s", text="three") == 3
    last = path.read_text(encoding="utf-8").splitlines()[-1]
    assert '"text": "three"' in last and last.startswith('{"seq": 3')   # its own line

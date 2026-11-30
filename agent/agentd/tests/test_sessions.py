"""Several sessions in one aida-agentd: routing by session_id, approvals,
the shared worker cap, a worker stopped alone, copies, hello and the
terminal."""
import asyncio

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny, ResultMessage, ToolPermissionContext

from aida_agentd import protocol, workers
from aida_agentd.config import Config
from aida_agentd.session import KEPT_SESSIONS, Agentd, Session, SessionInfo

WORKER = {"description": "One mission", "prompt": "Work on your mission."}


class FakeChannel:
    def __init__(self):
        self.sent = []
        self.welcome = {"approval_timeout_seconds": 5}

    async def emit(self, type_, data=None, session_id=None, replay=True):
        env = protocol.envelope(type_, data, session_id)
        self.sent.append(env)
        return env

    async def send(self, env):
        self.sent.append(env)
        return True

    def of(self, type_, session_id=None):
        return [e for e in self.sent if e["type"] == type_
                and (session_id is None or e.get("session_id") == session_id)]


@pytest.fixture
def daemon(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = Config(backend_url="http://aida-backend:8000", agent_key="aida_sk_test", assessment_id="7",
                    workspace=str(workspace), home=tmp_path / "home",
                    claude_config_dir=str(tmp_path / "home" / ".claude"), cli_path="/usr/bin/claude",
                    approval_grace=0.2)
    d = Agentd(config)
    d.channel = FakeChannel()
    return d


def running(daemon, session_id, max_workers=None):
    session = daemon.add(session_id)
    session.info = SessionInfo(session_id=session_id, resume=True, model="m", approval_mode="settings",
                               system_prompt="lead", env={"ANTHROPIC_AUTH_TOKEN": "t"},
                               agents=workers.clean_agents({"aida-worker": WORKER}),
                               max_workers=max_workers)
    session.state = "running"
    return session


def ctx(use_id="toolu_1", agent_id=None):
    return ToolPermissionContext(tool_use_id=use_id, agent_id=agent_id)


async def _checks(daemon, count):
    for _ in range(200):
        checks = daemon.channel.of("tool.check")
        if len(checks) >= count:
            return checks
        await asyncio.sleep(0.01)
    raise AssertionError(f"expected {count} tool.check")


def _result():
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                         num_turns=1, session_id="x")


def launch(use_id):
    return {"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_use_id": use_id,
            "tool_input": {"subagent_type": "aida-worker", "description": f"mission {use_id}",
                           "prompt": "go"}}


async def test_each_session_speaks_with_its_own_id(daemon):
    a, b = running(daemon, "s-a"), running(daemon, "s-b")
    await a.set_state("waiting_approval")
    await b.emit("message.user", {"text": "hi"})
    assert daemon.channel.of("state")[-1]["session_id"] == "s-a"
    assert daemon.channel.of("message.user")[-1]["session_id"] == "s-b"
    assert daemon.latest() is b


async def test_commands_go_to_the_named_session(daemon, monkeypatch):
    calls = []

    async def record(self, data):
        calls.append((self.session_id, data))

    monkeypatch.setattr(Session, "_interrupt", record)
    running(daemon, "s-a")
    running(daemon, "s-b")
    await daemon.handle({"type": "session.interrupt", "session_id": "s-a", "data": {}})
    # Without a session_id (an older backend): the latest session.
    await daemon.handle({"type": "session.interrupt", "data": {}})
    await asyncio.sleep(0.05)
    assert [c[0] for c in calls] == ["s-a", "s-b"]


async def test_decisions_reach_the_session_that_asked(daemon):
    a, b = running(daemon, "s-a"), running(daemon, "s-b")
    task_a = asyncio.ensure_future(a.can_use_tool("Bash", {"command": "id"}, ctx("ta")))
    task_b = asyncio.ensure_future(b.can_use_tool("Bash", {"command": "whoami"}, ctx("tb")))
    checks = await _checks(daemon, 2)
    by_session = {c["session_id"]: c["data"]["check_id"] for c in checks}
    assert set(by_session) == {"s-a", "s-b"}
    assert len(daemon.resend()) == 2
    await daemon.handle({"type": "tool.decision", "data": {"check_id": by_session["s-b"],
                                                           "decision": "allow"}})
    assert isinstance(await task_b, PermissionResultAllow)
    assert not task_a.done()
    await daemon.handle({"type": "tool.decision", "data": {"check_id": by_session["s-a"],
                                                           "decision": "deny"}})
    assert isinstance(await task_a, PermissionResultDeny)


async def test_the_worker_cap_is_shared_by_the_sessions(daemon):
    a, b = running(daemon, "s-a", max_workers=2), running(daemon, "s-b", max_workers=2)
    assert await a.limit_workers(launch("a1"), "a1", None) == {}
    assert await b.limit_workers(launch("b1"), "b1", None) == {}
    refused = (await a.limit_workers(launch("a2"), "a2", None))["hookSpecificOutput"]
    assert refused["permissionDecision"] == "deny"
    assert "limit 2" in refused["permissionDecisionReason"]
    assert daemon.workers.count("s-a") == 1 and daemon.workers.count("s-b") == 1
    # A's turn ends: only A's slot is freed.
    await a._on_result(_result())
    assert daemon.workers.count("s-a") == 0 and daemon.workers.count("s-b") == 1
    assert await a.limit_workers(launch("a3"), "a3", None) == {}


async def test_a_worker_stopped_alone(daemon):
    session = running(daemon, "s-a")
    other = running(daemon, "s-b")
    waiting = asyncio.ensure_future(session.can_use_tool("Bash", {"command": "curl x"},
                                                         ctx("t1", agent_id="w-1")))
    await _checks(daemon, 1)
    await daemon.handle({"type": "worker.stop", "session_id": "s-a", "data": {"agent_id": "w-1"}})
    await asyncio.sleep(0.05)
    # Its approval in progress is refused, with the reason it reads.
    result = await waiting
    assert isinstance(result, PermissionResultDeny) and "stopped this worker" in result.message
    # Every further tool call of that worker, and only of it, is refused.
    hook = await session.refuse_stopped({"tool_name": "Read", "agent_id": "w-1"}, "t2", None)
    assert hook["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert await session.refuse_stopped({"tool_name": "Read", "agent_id": "w-2"}, "t3", None) == {}
    assert await session.refuse_stopped({"tool_name": "Read"}, "t4", None) == {}
    assert await other.refuse_stopped({"tool_name": "Read", "agent_id": "w-1"}, "t5", None) == {}
    denied = await session.can_use_tool("Write", {"file_path": "x"}, ctx("t6", agent_id="w-1"))
    assert isinstance(denied, PermissionResultDeny)
    note = daemon.channel.of("message.system", "s-a")[-1]["data"]
    assert note == {"subtype": "worker_stop_requested", "data": {"agent_id": "w-1"}}


async def test_worker_stop_needs_an_agent_id(daemon):
    running(daemon, "s-a")
    await daemon.handle({"type": "worker.stop", "session_id": "s-a", "data": {}})
    await asyncio.sleep(0.05)
    assert daemon.channel.of("error", "s-a")[-1]["data"]["code"] == "invalid_request"


async def test_a_copy_loads_the_conversation_it_copies(daemon, monkeypatch):
    seen = []

    async def fake_open(self):
        seen.append(self.options())
        self.info.resume = True
        self.info.fork_from = None
        return False

    monkeypatch.setattr(Session, "_open_live", fake_open)
    await daemon.handle({"type": "session.start", "session_id": "s-copy",
                         "data": {"session_id": "s-copy", "resume": False, "fork_from": "s-old",
                                  "prompt": "continue from there"}})
    await asyncio.sleep(0.05)
    opts = seen[-1]
    assert opts.resume == "s-old" and opts.fork_session is True and opts.session_id == "s-copy"
    copy = daemon.sessions["s-copy"]
    assert copy.info.resume is True and copy.info.fork_from is None
    # A resume never copies, even if asked to.
    await daemon.handle({"type": "session.start", "session_id": "s-copy",
                         "data": {"session_id": "s-copy", "resume": True, "fork_from": "s-old",
                                  "prompt": "again"}})
    await asyncio.sleep(0.05)
    assert seen[-1].resume == "s-copy" and seen[-1].fork_session is False


async def test_a_start_without_an_id_makes_a_new_session(daemon, monkeypatch):
    async def no_live(self):
        return False

    monkeypatch.setattr(Session, "_open_live", no_live)
    running(daemon, "s-a")
    await daemon.handle({"type": "session.start", "data": {"prompt": "hello"}})
    await asyncio.sleep(0.05)
    assert len(daemon.sessions) == 2
    new = daemon.latest()
    assert new.session_id != "s-a" and new.info.resume is False
    assert daemon.sessions["s-a"].state == "running"  # the other one is untouched


async def test_hello_lists_every_session(daemon):
    running(daemon, "s-a")
    b = running(daemon, "s-b")
    b.state = "idle"
    hello = daemon.hello()
    assert [s["session_id"] for s in hello["sessions"]] == ["s-a", "s-b"]
    assert [s["state"] for s in hello["sessions"]] == ["running", "idle"]
    # The single-session fields describe the latest one, for older backends.
    assert hello["session_id"] == "s-b" and hello["state"] == "idle"


async def test_the_terminal_takes_one_session_the_other_keeps_running(daemon):
    running(daemon, "s-a")
    await daemon.handle({"type": "terminal.handoff", "session_id": "s-new",
                         "data": {"system_prompt": "lead prompt"}})
    await asyncio.sleep(0.05)
    assert daemon.sessions["s-new"].state == "held_by_terminal"
    assert daemon.sessions["s-a"].state == "running"
    assert (daemon.config.aida_dir / "system-prompt.md").read_text() == "lead prompt"
    await daemon.handle({"type": "terminal.release", "session_id": "s-new", "data": {}})
    await asyncio.sleep(0.05)
    assert daemon.sessions["s-new"].state == "ended"


async def test_old_sessions_are_dropped_running_ones_kept(daemon):
    busy = running(daemon, "s-busy")
    for i in range(KEPT_SESSIONS + 5):
        daemon.add(f"s-{i}")
    assert len(daemon.sessions) == KEPT_SESSIONS
    assert "s-busy" in daemon.sessions and busy.state == "running"
    assert f"s-{KEPT_SESSIONS + 4}" in daemon.sessions

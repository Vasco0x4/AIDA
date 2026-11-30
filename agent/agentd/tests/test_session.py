"""aida-agentd's session logic without a Claude Code process: approvals,
states, the SDK options, and the frames it sends."""
import asyncio

import pytest
from claude_agent_sdk import (
    PermissionResultAllow, PermissionResultDeny, ResultMessage, ToolPermissionContext,
)

from aida_agentd import protocol
from aida_agentd.config import Config
from aida_agentd.session import Agentd, Session, SessionInfo, _clean_env


class FakeChannel:
    def __init__(self):
        self.sent = []
        self.welcome = {"approval_timeout_seconds": 0.3}

    async def emit(self, type_, data=None, session_id=None, replay=True):
        env = protocol.envelope(type_, data, session_id)
        self.sent.append(env)
        return env

    async def send(self, env):
        self.sent.append(env)
        return True

    def of(self, type_):
        return [e for e in self.sent if e["type"] == type_]


@pytest.fixture
def agent(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = Config(backend_url="http://aida-backend:8000", agent_key="aida_sk_test", assessment_id="7",
                    workspace=str(workspace), home=tmp_path / "home",
                    claude_config_dir=str(tmp_path / "home" / ".claude"), cli_path="/usr/bin/claude",
                    approval_grace=0.2)
    daemon = Agentd(config)
    daemon.channel = FakeChannel()
    session = daemon.add("s-1")
    session.info = SessionInfo(session_id="s-1", resume=False, model="claude-sonnet-5-5",
                               approval_mode="settings", system_prompt="You are AIDA.",
                               env={"ANTHROPIC_AUTH_TOKEN": "aida_gw_x", "ANTHROPIC_API_KEY": ""})
    session.state = "running"
    return session


def ctx():
    return ToolPermissionContext(tool_use_id="toolu_1")


async def _check_sent(agent):
    for _ in range(100):
        if agent.channel.of("tool.check"):
            return agent.channel.of("tool.check")[0]
        await asyncio.sleep(0.01)
    raise AssertionError("no tool.check")


async def test_bash_waits_for_the_backend(agent):
    task = asyncio.ensure_future(agent.can_use_tool("Bash", {"command": "id"}, ctx()))
    check = await _check_sent(agent)
    assert check["session_id"] == "s-1"
    assert check["data"]["tool"] == "Bash" and check["data"]["input"] == {"command": "id"}
    assert check["data"]["tool_use_id"] == "toolu_1"
    await agent.agentd.handle({"type": "tool.decision", "data": {"check_id": check["data"]["check_id"],
                                                          "decision": "allow"}})
    assert isinstance(await task, PermissionResultAllow)
    assert agent.state == "running"
    assert agent.pending == {}


async def test_human_approval_states_and_reason(agent):
    task = asyncio.ensure_future(agent.can_use_tool("Bash", {"command": "rm -rf x"}, ctx()))
    check_id = (await _check_sent(agent))["data"]["check_id"]
    await agent.agentd.handle({"type": "tool.pending", "data": {"check_id": check_id, "pending_command_id": 9,
                                                         "timeout_seconds": 5}})
    waiting = agent.channel.of("state")[-1]["data"]
    assert waiting["state"] == "waiting_approval"
    assert waiting["detail"]["pending_command_id"] == 9 and waiting["detail"]["command"] == "rm -rf x"
    # The deadline follows the pending command's own timeout, not the default.
    await asyncio.sleep(0.6)
    assert not task.done()
    # A resend after a reconnection carries the waiting check.
    assert [e["data"]["check_id"] for e in agent.agentd.resend()] == [check_id]
    await agent.agentd.handle({"type": "tool.decision", "data": {"check_id": check_id, "decision": "deny",
                                                          "reason": "out of scope"}})
    result = await task
    assert isinstance(result, PermissionResultDeny)
    assert result.message == "AIDA: the operator refused the command: out of scope"
    back = agent.channel.of("state")[-1]["data"]
    assert back == {"state": "running", "detail": {"check_id": check_id, "decision": "deny",
                                                   "reason": "out of scope"}}


async def test_unreachable_backend_denies(agent):
    result = await agent.can_use_tool("Bash", {"command": "id"}, ctx())
    assert isinstance(result, PermissionResultDeny)
    assert "could not be reached" in result.message


async def test_interrupt_denies_waiting_checks(agent):
    task = asyncio.ensure_future(agent.can_use_tool("Bash", {"command": "sleep 1"}, ctx()))
    await _check_sent(agent)
    agent._deny_all("interrupted")
    result = await task
    assert isinstance(result, PermissionResultDeny) and "interrupted" in result.message


async def test_local_tools_skip_the_backend(agent):
    assert isinstance(await agent.can_use_tool("Read", {"file_path": "/etc/hosts"}, ctx()),
                      PermissionResultAllow)
    denied = await agent.can_use_tool("Write", {"file_path": "/etc/x"}, ctx())
    assert isinstance(denied, PermissionResultDeny)
    assert agent.channel.of("tool.check") == []


async def test_force_ask_hook():
    out = await Session.force_ask(None, {"tool_name": "Bash"}, "toolu_1", {"signal": None})
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"


def test_options(agent):
    opts = agent.options()
    assert opts.setting_sources == []
    assert opts.cwd == agent.config.workspace
    assert opts.cli_path == "/usr/bin/claude"
    assert opts.permission_mode == "default"
    assert opts.strict_mcp_config is True
    assert opts.mcp_servers == {"aida-mcp": {"type": "http", "url": "http://aida-backend:8000/mcp",
                                             "headers": {"Authorization": "Bearer aida_sk_test"}}}
    assert opts.session_id == "s-1" and opts.resume is None
    assert opts.env["ANTHROPIC_AUTH_TOKEN"] == "aida_gw_x"
    assert opts.env["CLAUDE_CONFIG_DIR"] == agent.config.claude_config_dir
    assert opts.env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert opts.env["AIDA_SESSION_MODE"] == "web"
    assert opts.system_prompt == "You are AIDA."
    assert "WebSearch" in opts.disallowed_tools
    assert [m.matcher for m in opts.hooks["PreToolUse"]] == [None, "Bash", "^(Task|Agent)$"]
    assert opts.fork_session is False
    agent.info.resume = True
    opts = agent.options()
    assert opts.resume == "s-1" and opts.session_id is None


def test_big_prompts_go_through_a_file(agent):
    agent.info.system_prompt = "x" * 200_000
    opt = agent.options().system_prompt
    assert opt["type"] == "file"
    assert open(opt["path"]).read() == agent.info.system_prompt


def _result(**kw):
    base = dict(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                session_id="s-1")
    base.update(kw)
    return ResultMessage(**base)


@pytest.mark.parametrize("message,flags,state", [
    (_result(), {}, "idle"),
    (_result(terminal_reason="aborted_streaming", is_error=True, subtype="error_during_execution"), {},
     "interrupted"),
    (_result(), {"interrupting": True}, "interrupted"),
    (_result(is_error=True, api_error_status=429), {"budget_hit": True}, "budget_reached"),
    (_result(subtype="error_max_budget_usd", is_error=True), {}, "budget_reached"),
    (_result(is_error=True, api_error_status=500), {}, "error"),
])
async def test_states_after_a_result(agent, message, flags, state):
    for name, value in flags.items():
        setattr(agent, name, value)
    await agent._on_result(message)
    assert agent.state == state
    assert agent.interrupting is False and agent.budget_hit is False


async def test_commands_without_a_session(agent):
    await agent.agentd.handle({"type": "session.message", "session_id": "s-unknown",
                               "data": {"text": "hi"}})
    error = agent.channel.of("error")[-1]
    assert error["data"]["code"] == "no_session" and error["session_id"] == "s-unknown"
    agent.state = "held_by_terminal"
    await agent._start({"prompt": "go"})
    assert agent.channel.of("error")[-1]["data"]["code"] == "session_busy"


async def test_hello_and_clean_env(agent):
    hello = agent.agentd.hello()
    assert hello["state"] == "running" and hello["session_id"] == "s-1"
    assert hello["sessions"] == [{"session_id": "s-1", "state": "running", "live": False,
                                  "model": "claude-sonnet-5-5", "approval_mode": "settings"}]
    assert hello["agentd_version"] and "sdk_version" in hello
    assert "env" not in hello  # never the token
    assert _clean_env({"A": "1", "B_2": 3, "bad-name": "x", "C": None, 5: "y"}) == {"A": "1", "B_2": "3"}


def test_protocol_parse():
    env = protocol.envelope("state", {"state": "idle"}, "s")
    assert protocol.parse(protocol.dumps(env)) == env
    assert protocol.parse("nope") is None
    assert protocol.parse('{"v": 2, "type": "x", "data": {}}') is None
    assert protocol.parse('{"v": 1, "type": "x", "data": []}') is None
    assert protocol.parse('{"v": 1, "type": "x"}')["data"] == {}

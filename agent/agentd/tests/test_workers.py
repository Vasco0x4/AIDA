"""Workers: the definitions the backend sends, and the cap on workers at once."""
import pytest
from claude_agent_sdk import AgentDefinition, SystemMessage, ToolResultBlock, UserMessage

from aida_agentd import workers
from aida_agentd.config import Config
from aida_agentd.session import Agentd, Session, SessionInfo

WORKER = {"description": "One mission of the assessment", "prompt": "You are an AIDA worker."}


def test_clean_agents_keeps_only_what_aida_uses():
    agents = workers.clean_agents({
        "aida-worker": dict(WORKER, model="inherit", maxTurns=80, tools=["Bash", "Read", "Task"],
                            disallowedTools=["WebSearch"], mcpServers=["x"], permissionMode="bypass",
                            background=True),
        "Bad Name": WORKER,
        "no-prompt": {"description": "x"},
        "empty-description": {"description": " ", "prompt": "x"},
        "not-a-dict": "x",
    })
    assert list(agents) == ["aida-worker"]
    worker = agents["aida-worker"]
    assert worker["model"] == "inherit" and worker["maxTurns"] == 80
    # A worker never launches workers, whatever the backend says.
    assert worker["tools"] == ["Bash", "Read"]
    assert worker["disallowedTools"] == ["Agent", "Task", "WebSearch"]
    for dropped in ("mcpServers", "permissionMode", "background"):
        assert dropped not in worker
    assert workers.clean_agents(None) == {} and workers.clean_agents([WORKER]) == {}


def test_clean_agents_limits():
    many = {f"w{i}": WORKER for i in range(40)}
    assert len(workers.clean_agents(many)) == workers.MAX_AGENTS
    long = workers.clean_agents({"w": {"description": "d" * 10_000, "prompt": "p" * 100_000,
                                       "maxTurns": 10**9}})["w"]
    assert len(long["description"]) == workers.MAX_DESCRIPTION
    assert len(long["prompt"]) == workers.MAX_PROMPT
    assert long["maxTurns"] == 1_000
    assert "maxTurns" not in workers.clean_agents({"w": dict(WORKER, maxTurns=True)})["w"]


@pytest.mark.parametrize("value,expected", [(3, 3), (0, 1), (99, 20), (True, None), ("3", None),
                                            (None, None)])
def test_clean_max_workers(value, expected):
    assert workers.clean_max_workers(value) == expected


def test_definitions():
    assert workers.definitions({}) is None
    defs = workers.definitions(workers.clean_agents({"aida-worker": WORKER}))
    assert isinstance(defs["aida-worker"], AgentDefinition)
    assert defs["aida-worker"].disallowedTools == ["Agent", "Task"]


def launch(limiter, use_id, description="API api1.lab", max_workers=2, **extra):
    tool_input = {"subagent_type": "aida-worker", "description": description,
                  "prompt": "Test this API", **extra}
    return limiter.check(use_id, tool_input, max_workers, ["aida-worker"])


def test_the_cap_refuses_one_more():
    limiter = workers.WorkerLimiter()
    assert launch(limiter, "t1", "API api1.lab") is None
    assert launch(limiter, "t2", "Auth flow app.lab") is None
    refused = launch(limiter, "t3")
    assert refused.startswith("AIDA: 2 workers are already running on this assessment (limit 2")
    assert "API api1.lab" in refused and "Auth flow app.lab" in refused
    assert len(limiter) == 2
    limiter.finish("t1")
    assert launch(limiter, "t3") is None


def test_no_cap_and_other_rules():
    limiter = workers.WorkerLimiter()
    for i in range(10):
        assert launch(limiter, f"t{i}", max_workers=None) is None
    other = limiter.check("x", {"subagent_type": "general-purpose"}, 3, ["aida-worker"])
    assert "subagent_type aida-worker" in other
    # A background launch is counted like any other (Claude Code may run any worker there).
    assert launch(workers.WorkerLimiter(), "b", run_in_background=True) is None
    # No definitions from the backend (older backend): any sub-agent, still capped.
    old = workers.WorkerLimiter()
    assert old.check("y", {"subagent_type": "general-purpose"}, 1, []) is None
    assert old.check("z", {"subagent_type": "general-purpose"}, 1, []) is not None


def test_observe_frees_a_slot():
    limiter = workers.WorkerLimiter()
    launch(limiter, "t1")
    launch(limiter, "t2")
    launch(limiter, "t3", max_workers=None)
    # A tool result inside a worker (parent set) is not the worker's own result.
    limiter.observe(UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="x")],
                                parent_tool_use_id="t2"))
    assert len(limiter) == 3
    limiter.observe(UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="report")]))
    assert set(limiter.running) == {"t2", "t3"}
    limiter.observe(SystemMessage(subtype="task_notification",
                                  data={"status": "failed", "tool_use_id": "t2"}))
    limiter.observe(SystemMessage(subtype="task_updated",
                                  data={"patch": {"status": "running"}, "tool_use_id": "t3"}))
    assert set(limiter.running) == {"t3"}
    limiter.observe(SystemMessage(subtype="task_updated",
                                  data={"patch": {"status": "killed"}, "tool_use_id": "t3"}))
    assert len(limiter) == 0


ASYNC_ACK = ("Async agent launched successfully. (This tool result is internal metadata.)\n"
             "agentId: a123 (internal ID)\nThe agent is working in the background.")


def test_a_background_worker_keeps_its_slot_until_it_ends():
    limiter = workers.WorkerLimiter()
    launch(limiter, "bg", max_workers=1)
    # The launch returns at once: the worker goes on in the background.
    limiter.observe(UserMessage(content=[ToolResultBlock(tool_use_id="bg", content=ASYNC_ACK)]))
    assert set(limiter.running) == {"bg"} and limiter.background == {"bg"}
    assert launch(limiter, "next", max_workers=1) is not None  # still counted
    # The lead's turn ends: the background worker keeps its slot.
    limiter.clear("s-1", keep_background=True)
    limiter.clear(None, keep_background=True)
    assert set(limiter.running) == {"bg"}
    # Its end comes as a task_notification.
    limiter.observe(SystemMessage(subtype="task_notification",
                                  data={"status": "completed", "tool_use_id": "bg"}))
    assert len(limiter) == 0 and limiter.background == set()


def test_async_acks_are_recognised():
    assert workers.is_async_launch(ASYNC_ACK)
    assert workers.is_async_launch([{"type": "text", "text": ASYNC_ACK}])
    assert not workers.is_async_launch("## Report\nThe API has an IDOR on /api/users/{id}.")
    assert not workers.is_async_launch(None)
    # A foreground report frees the slot; an error result too, even if it quotes the marker.
    limiter = workers.WorkerLimiter()
    launch(limiter, "fg")
    launch(limiter, "err")
    limiter.observe(UserMessage(content=[
        ToolResultBlock(tool_use_id="fg", content="Report: nothing found"),
        ToolResultBlock(tool_use_id="err", content=ASYNC_ACK, is_error=True),
    ]))
    assert len(limiter) == 0


def test_clear_all_frees_background_workers_too():
    limiter = workers.WorkerLimiter()
    limiter.check("a", {"subagent_type": "aida-worker"}, None, ["aida-worker"], owner="s-1")
    limiter.check("b", {"subagent_type": "aida-worker"}, None, ["aida-worker"], owner="s-2")
    limiter.observe(UserMessage(content=[ToolResultBlock(tool_use_id="a", content=ASYNC_ACK)]))
    limiter.clear("s-1")  # the session closed: everything of it goes
    assert set(limiter.running) == {"b"}


@pytest.fixture
def agent(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = Config(backend_url="http://aida-backend:8000", agent_key="aida_sk_test", assessment_id="7",
                    workspace=str(workspace), home=tmp_path / "home",
                    claude_config_dir=str(tmp_path / "home" / ".claude"), cli_path="/usr/bin/claude")
    daemon = Agentd(config)
    session = daemon.add("s-1")
    session.info = SessionInfo(session_id="s-1", resume=False, model="m", approval_mode="settings",
                               system_prompt="lead", env={},
                               agents=workers.clean_agents({"aida-worker": WORKER}), max_workers=1)
    return session


def test_options_carry_the_workers_and_the_cap_hook(agent):
    opts = agent.options()
    assert set(opts.agents) == {"aida-worker"}
    matchers = [m.matcher for m in opts.hooks["PreToolUse"]]
    assert matchers == [None, "Bash", "^(Task|Agent)$"]
    agent.info.agents = {}
    assert agent.options().agents is None


async def test_limit_workers_hook(agent):
    def hook_input(use_id):
        return {"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_use_id": use_id,
                "tool_input": {"subagent_type": "aida-worker", "description": "API api1.lab",
                               "prompt": "go"}}

    assert await agent.limit_workers(hook_input("t1"), "t1", None) == {}
    out = (await agent.limit_workers(hook_input("t2"), "t2", None))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "limit 1" in out["permissionDecisionReason"]
    # The end of the turn frees every slot (workers run in the foreground).
    from claude_agent_sdk import ResultMessage
    agent.agentd.channel = type("C", (), {"emit": staticmethod(lambda *a, **k: _noop())})()
    await agent._on_result(ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                                         is_error=False, num_turns=1, session_id="s-1"))
    assert await agent.limit_workers(hook_input("t3"), "t3", None) == {}


async def _noop():
    return None


async def test_start_reads_agents_and_max_workers(agent, monkeypatch):
    async def no_live(self):
        return False
    monkeypatch.setattr(Session, "_open_live", no_live)
    agent.agentd.channel = type("C", (), {"emit": staticmethod(lambda *a, **k: _noop())})()
    agent.state = "idle"
    await agent._start({"prompt": "go", "agents": {"aida-worker": WORKER, "BAD": WORKER},
                        "max_workers": 4})
    assert list(agent.info.agents) == ["aida-worker"] and agent.info.max_workers == 4
    await agent._start({"prompt": "go"})
    assert agent.info.agents == {} and agent.info.max_workers is None

"""
Workers: the sub-agents a session's lead launches, one per mission.

The worker definition (prompts/agents/), the lead's prompt, the max_workers
setting, what session.start and the terminal take carry, the agent_workers
rows fed by the task_* events, each worker's cost and commands in the
session status, and the worker named in the command history.
"""
import asyncio
import uuid

import httpx
import pytest
from fastapi import Depends, FastAPI

from agentd_support import Console, FakeAgentd
from api import commands as commands_api
from api import llm as llm_api
from auth import create_access_token, get_current_user, require_admin
from models import CommandHistory
from models.agent import AgentToolCheck, AgentWorker
from models.llm import LlmSettings, LlmUsage
from services.agentd import agents
from services.agentd.prompt import build_system_prompt


@pytest.fixture
def setup(make):
    admin = make.user(role="admin")
    assessment = make.assessment(name="Client Alpha")
    key = make.api_key(admin, scope="agent", assessment=assessment)
    make.llm_provider(kind="custom", agent_model="claude-sonnet-5-5", retest_model="claude-haiku-5-5")
    return admin, assessment, key


def session_url(assessment, path="session"):
    return f"/assessments/{assessment.id}/agent/{path}"


def _api_app() -> FastAPI:
    """Settings > AI and the command history: not in agentd_support's app."""
    app = FastAPI()
    app.include_router(llm_api.router, prefix="/api", dependencies=[Depends(require_admin)])
    app.include_router(commands_api.router, prefix="/api", dependencies=[Depends(get_current_user)])
    return app


async def api(method, path, user, **kwargs):
    transport = httpx.ASGITransport(app=_api_app())
    headers = {"authorization": f"Bearer {create_access_token(user.id, user.username)}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://aida") as client:
        return await client.request(method, path, headers=headers, **kwargs)


# --- the definition, the prompt, the setting ---------------------------------------------

def test_the_worker_definition():
    defs = agents.definitions()
    assert list(defs) == ["aida-worker"]
    worker = defs["aida-worker"]
    assert worker["model"] == "inherit"
    assert worker["maxTurns"] == 150
    assert worker["disallowedTools"] == ["WebSearch"]
    assert worker["description"].startswith("Runs ONE mission of the assessment")
    assert "work/<mission>/" in worker["prompt"]
    assert "## Your final message: the report" in worker["prompt"]
    assert not worker["prompt"].lstrip().startswith("---")


def test_front_matter():
    meta, body = agents._front_matter("---\nName: x\nmax_turns: 3\nbad line\n---\nthe prompt\n")
    assert meta == {"name": "x", "max_turns": "3"} and body == "the prompt\n"
    assert agents._front_matter("no front matter") == ({}, "no front matter")
    unclosed = "---\nname: x\nnever closed"
    assert agents._front_matter(unclosed) == ({}, unclosed)


def test_max_workers_setting(db):
    assert agents.max_workers(db) == agents.DEFAULT_MAX_WORKERS  # no settings row yet
    db.add(LlmSettings(id=1, default_budget_usd=10, default_budget_tokens=1000, max_workers=50))
    db.commit()
    assert agents.max_workers(db) == agents.MAX_MAX_WORKERS
    row = db.get(LlmSettings, 1)
    row.max_workers = 0
    db.commit()
    assert agents.max_workers(db) == agents.MIN_MAX_WORKERS


def test_the_lead_learns_to_split_the_work(make):
    assessment = make.assessment(name="Client Beta")
    lead = build_system_prompt(assessment, "aida-agent-1", max_workers=4)
    assert "## **Workers: split the assessment into missions**" in lead
    assert "At most 4 workers run at once" in lead
    assert 'subagent_type: "aida-worker"' in lead
    assert "the whole authentication flow" in lead
    assert lead.index("## **Assessment Loaded**") < lead.index("## **Workers:")
    assert "Workers: split" not in build_system_prompt(assessment, "aida-agent-1")


# --- what agentd and the terminal get ----------------------------------------------------

async def test_start_and_terminal_carry_the_workers(backend, setup):
    admin, assessment, key = setup
    console = Console(backend, admin)
    r = await api("PUT", "/api/llm/settings", admin, json={"max_workers": 2})
    assert r.status_code == 200 and r.json()["max_workers"] == 2
    for bad in (0, 11):
        assert (await api("PUT", "/api/llm/settings", admin,
                          json={"max_workers": bad})).status_code == 422
    assert (await api("GET", "/api/llm/settings", admin)).json()["max_workers"] == 2

    fake = FakeAgentd(backend, key)
    await fake.connect()
    r = await console.client.post(session_url(assessment), json={"prompt": "Recon the scope"})
    assert r.status_code == 200, r.text
    assert r.json()["workers"] == [] and r.json()["max_workers"] == 2
    data = (await fake.recv("session.start"))["data"]
    assert list(data["agents"]) == ["aida-worker"]
    assert data["agents"]["aida-worker"]["model"] == "inherit"
    assert data["max_workers"] == 2
    assert "At most 2 workers run at once" in data["system_prompt"]
    await fake.close()

    # The terminal's Claude Code gets the same workers (aida run --agents).
    r = await console.client.post(session_url(assessment, "session/terminal"), json={"new": True})
    assert r.status_code == 200, r.text
    held = r.json()
    assert list(held["agents"]) == ["aida-worker"] and held["max_workers"] == 2
    assert "At most 2 workers run at once" in held["system_prompt"]
    await console.close()


# --- the workers of a session ------------------------------------------------------------

def task(subtype, task_id, **data):
    return {"subtype": subtype, "data": {"task_id": task_id, **data}}


async def test_task_events_feed_the_workers(backend, setup, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    await console.watch(assessment.id)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    sid = str(uuid.uuid4())
    await fake.send("state", {"state": "running"}, sid)
    await console.event("agent_status")

    await fake.send("message.system", task("task_started", "a1", tool_use_id="call-1",
                                           description="API api1.lab", task_type="local_agent"), sid)
    await fake.send("message.system", task("task_started", "a2", tool_use_id="call-2",
                                           description="Auth flow - app.lab",
                                           task_type="local_agent"), sid)
    # Not a worker: a background shell task.
    await fake.send("message.system", task("task_started", "b1", description="tail -f log",
                                           task_type="local_bash"), sid)
    await fake.send("message.system", task("task_progress", "a1", tool_use_id="call-1",
                                           description="Running nmap on api1",
                                           last_tool_name="Bash",
                                           usage={"total_tokens": 1200, "tool_uses": 3,
                                                  "duration_ms": 4000}), sid)
    await fake.send("message.system", task("task_updated", "a2", patch={"status": "running"}), sid)
    await fake.send("message.system", task("task_notification", "a2", tool_use_id="call-2",
                                           status="completed", summary="Login flow tested",
                                           output_file="/tmp/x",
                                           usage={"total_tokens": 9000, "tool_uses": 12,
                                                  "duration_ms": 60000}), sid)
    await fake.send("message.system", task("task_updated", "a1", patch={"status": "killed"}), sid)
    # Every event is still stored and relayed as is.
    for _ in range(7):
        await console.event("agent_event")
    await asyncio.sleep(0.3)

    db.expire_all()
    rows = {r.agent_id: r for r in db.query(AgentWorker).filter(AgentWorker.session_id == sid)}
    assert set(rows) == {"a1", "a2"}
    a1, a2 = rows["a1"], rows["a2"]
    assert (a1.mission, a1.tool_use_id, a1.status) == ("API api1.lab", "call-1", "stopped")
    assert a1.activity == "Running nmap on api1" and a1.last_tool == "Bash"
    assert (a1.total_tokens, a1.tool_uses, a1.duration_ms) == (1200, 3, 4000)
    assert (a2.mission, a2.status, a2.summary) == ("Auth flow - app.lab", "completed",
                                                   "Login flow tested")
    assert a2.total_tokens == 9000 and a2.ended_at is not None

    # Each worker's cost (gateway calls) and commands (tool checks) in the status.
    db.add_all([
        LlmUsage(assessment_id=assessment.id, agent_id="a1", request_class="subagent",
                 cost_usd=0.002, input_tokens=100, output_tokens=10),
        LlmUsage(assessment_id=assessment.id, agent_id="a1", request_class="subagent",
                 cost_usd=0.003, input_tokens=100, output_tokens=10),
        LlmUsage(assessment_id=assessment.id, agent_id=None, request_class="main",
                 cost_usd=0.5, input_tokens=100, output_tokens=10),
        AgentToolCheck(check_id="c1", assessment_id=assessment.id, session_id=sid, tool="Bash",
                       agent_id="a1", command="nmap", decision="allow"),
        AgentToolCheck(check_id="c2", assessment_id=assessment.id, session_id=sid, tool="Bash",
                       agent_id="a1", command="curl", decision=None),
        AgentToolCheck(check_id="c3", assessment_id=assessment.id, session_id=sid, tool="Bash",
                       agent_id=None, command="id", decision="allow"),
    ])
    db.commit()
    status = (await console.client.get(session_url(assessment))).json()
    workers = {w["agent_id"]: w for w in status["workers"]}
    assert [w["agent_id"] for w in status["workers"]] == ["a1", "a2"]  # in launch order
    assert workers["a1"]["cost_usd"] == pytest.approx(0.005) and workers["a1"]["llm_calls"] == 2
    assert workers["a1"]["commands"] == 2 and workers["a1"]["waiting_approval"] == 1
    assert workers["a2"]["cost_usd"] == 0 and workers["a2"]["commands"] == 0
    assert workers["a2"]["summary"] == "Login flow tested"
    await fake.close()
    await console.close()


async def test_a_worker_closes_by_its_launch_and_at_the_turns_end(backend, setup, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    await console.watch(assessment.id)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    sid = str(uuid.uuid4())
    await fake.send("state", {"state": "running"}, sid)
    await console.event("agent_status")
    # Two workers start; neither sends a terminal task event (the Products
    # worker's case in the e2e: it only returns through its launch result).
    for tid, call_id, mission in [("p", "call-p", "Products"), ("u", "call-u", "Users")]:
        await fake.send("message.system", task("task_started", tid, tool_use_id=call_id,
                                               description=mission, task_type="local_agent"), sid)
        await console.event("agent_event")

    def worker(status, mission):
        return next((w for w in status["data"]["workers"] if w["mission"] == mission), {})

    # The Products worker's launch returns (a top-level tool_result): it closes.
    await fake.send("message.tool_result", {"tool_use_id": "call-p", "is_error": False,
                                            "content": "## Report — Products"}, sid)
    status = await console.event("agent_status",
                                 where=lambda e: worker(e, "Products").get("status") == "completed")
    assert worker(status, "Users")["status"] == "running"
    # A tool_result inside a worker (parent set) closes nothing.
    await fake.send("message.tool_result", {"tool_use_id": "inner", "is_error": False,
                                            "content": "x", "parent_tool_use_id": "call-u"}, sid)
    await console.event("agent_event")

    # The lead's turn ends: the Users worker, still open, is stopped.
    await fake.send("state", {"state": "idle"}, sid)
    status = await console.event("agent_status",
                                 where=lambda e: worker(e, "Users").get("status") == "stopped")
    assert worker(status, "Products")["status"] == "completed"
    db.expire_all()
    rows = {r.mission: r.status for r in db.query(AgentWorker).filter(AgentWorker.session_id == sid)}
    assert rows == {"Products": "completed", "Users": "stopped"}
    await fake.close()
    await console.close()


ASYNC_ACK = ("Async agent launched successfully. (This tool result is internal metadata.)\n"
             "agentId: b1 (internal ID)\nThe agent is working in the background.")


async def test_a_background_worker_outlives_the_leads_turn(backend, setup, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    await console.watch(assessment.id)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    sid = str(uuid.uuid4())
    await fake.send("state", {"state": "running"}, sid)
    await console.event("agent_status")
    for tid, call_id, mission in [("b1", "call-b1", "Sweep"), ("b2", "call-b2", "Enum")]:
        await fake.send("message.system", task("task_started", tid, tool_use_id=call_id,
                                               description=mission, task_type="local_agent"), sid)
        await console.event("agent_event")
        # Claude Code runs it in the background: the launch answers at once.
        await fake.send("message.tool_result", {"tool_use_id": call_id, "is_error": False,
                                                "content": [{"type": "text", "text": ASYNC_ACK}]}, sid)
        await console.event("agent_event")

    def worker(status, mission):
        return next((w for w in status["data"]["workers"] if w["mission"] == mission), {})

    # The lead's turn ends while they work: they keep running.
    await fake.send("state", {"state": "idle"}, sid)
    status = await console.event("agent_status", where=lambda e: e["data"]["session"]
                                 and e["data"]["session"]["state"] == "idle")
    assert worker(status, "Sweep")["status"] == "running" and worker(status, "Sweep")["background"]
    # One ends with its task_notification.
    await fake.send("message.system", task("task_notification", "b1", tool_use_id="call-b1",
                                           status="completed", summary="40 categories done"), sid)
    status = await console.event("agent_status",
                                 where=lambda e: worker(e, "Sweep").get("status") == "completed")
    assert worker(status, "Enum")["status"] == "running"
    # The session ends: the other one stops with it.
    await fake.send("state", {"state": "ended", "detail": {"reason": "stopped"}}, sid)
    await console.event("agent_status", where=lambda e: worker(e, "Enum").get("status") == "stopped")
    db.expire_all()
    rows = {r.mission: (r.status, r.background) for r in db.query(AgentWorker).filter(AgentWorker.session_id == sid)}
    assert rows == {"Sweep": ("completed", True), "Enum": ("stopped", True)}
    await fake.close()
    await console.close()


async def test_a_worker_starting_or_ending_relays_the_status(backend, setup):
    admin, assessment, key = setup
    console = Console(backend, admin)
    await console.watch(assessment.id)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    sid = str(uuid.uuid4())
    await fake.send("state", {"state": "running"}, sid)
    await console.event("agent_status")
    await fake.send("message.system", task("task_started", "w1", tool_use_id="call-9",
                                           description="API api9.lab", task_type="local_agent"), sid)
    status = await console.event("agent_status", where=lambda e: e["data"].get("workers"))
    assert [w["mission"] for w in status["data"]["workers"]] == ["API api9.lab"]
    assert status["data"]["workers"][0]["status"] == "running"
    await fake.close()
    await console.close()


# --- the worker named in the command history -----------------------------------------------

async def test_command_log_names_the_worker(backend, setup, db):
    admin, assessment, key = setup
    db.add(AgentWorker(assessment_id=assessment.id, session_id="s-1", agent_id="w42",
                       mission="API api1.lab"))
    db.commit()
    console = Console(backend, admin)
    await console.watch(assessment.id)
    async with httpx.AsyncClient(base_url=backend.http) as client:
        r = await client.post("/api/agentd/command-log", headers={"Authorization": f"Bearer {key}"},
                              json={"session_id": "s-1", "mode": "web", "command": "curl api1.lab",
                                    "success": True, "tool_use_id": "toolu_7", "agent_id": "w42",
                                    "agent_type": "aida-worker"})
    assert r.status_code == 201, r.text
    row = db.get(CommandHistory, r.json()["id"])
    assert row.agent_id == "w42"
    event = (await console.event("command_completed"))["data"]["command"]
    assert event["agent_mission"] == "API api1.lab"
    assert event["agent"]["agent_id"] == "w42" and event["agent"]["mission"] == "API api1.lab"

    r = await api("GET", f"/api/assessments/{assessment.id}/commands", admin)
    assert r.status_code == 200, r.text
    listed = {c["command"]: c for c in r.json()}
    assert listed["curl api1.lab"]["agent_mission"] == "API api1.lab"
    await console.close()

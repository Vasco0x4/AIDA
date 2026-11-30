"""
Several agent sessions on one assessment: the /agent/sessions routes, the
cap (Settings > AI: max_sessions), kinds and copies, a worker stopped alone,
the numbers of each session, and a hello that lists sessions.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from agentd_support import Console, FakeAgentd
from database import SessionLocal
from models.agent import AgentSession, AgentToolCheck, AgentWorker
from models.card import Card
from models.llm import LlmUsage
from services.llm.policy import find_active_token, get_settings


@pytest.fixture
def setup(make):
    admin = make.user(role="admin")
    assessment = make.assessment(name="Shop API")
    key = make.api_key(admin, scope="agent", assessment=assessment)
    make.llm_provider(kind="custom", agent_model="claude-sonnet-5-5", retest_model="claude-haiku-5-5")
    return admin, assessment, key


def token_active(token: str) -> bool:
    with SessionLocal() as db:
        return find_active_token(db, token) is not None


def path(assessment, rest=""):
    return f"/assessments/{assessment.id}/agent/{rest}"


async def new_session(console, assessment, **body):
    return await console.client.post(path(assessment, "sessions"),
                                     json={"prompt": "Map the APIs", **body})


async def running(fake, sid, state="running"):
    await fake.send("state", {"state": state}, sid)
    await asyncio.sleep(0.3)


async def test_two_sessions_side_by_side_then_the_cap(backend, setup, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    fake = FakeAgentd(backend, key)
    await fake.connect()

    r = await new_session(console, assessment, title="Auth deep-dive")
    assert r.status_code == 200, r.text
    first = r.json()["session"]
    assert (first["title"], first["kind"]) == ("Auth deep-dive", "pentest")
    pentest = (await fake.recv("session.start"))["data"]
    assert pentest["agents"] and pentest["max_workers"] == 3
    assert "Launch one worker per mission" in pentest["system_prompt"]
    await running(fake, first["id"])

    r = await new_session(console, assessment, kind="free", prompt="Summarise the findings\nthen stop")
    assert r.status_code == 200, r.text
    second = r.json()["session"]
    assert second["title"] == "Summarise the findings"  # its first line
    free = (await fake.recv("session.start"))["data"]
    assert free["session_id"] == second["id"] and free["resume"] is False
    assert free["agents"] == {} and free["max_workers"] is None
    assert "Launch one worker per mission" not in free["system_prompt"]
    await running(fake, second["id"])
    # Each keeps its own gateway token.
    assert token_active(pentest["env"]["ANTHROPIC_AUTH_TOKEN"])
    assert token_active(free["env"]["ANTHROPIC_AUTH_TOKEN"])

    r = await new_session(console, assessment)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "too_many_sessions"
    assert {s["id"] for s in r.json()["detail"]["active"]} == {first["id"], second["id"]}

    listed = (await console.client.get(path(assessment, "sessions"))).json()
    assert listed["active_sessions"] == 2 and listed["max_sessions"] == 2
    assert [s["state"] for s in listed["sessions"]] == ["running", "running"]
    assert {s["kind"] for s in listed["sessions"]} == {"pentest", "free"}

    r = await console.client.post(path(assessment, f"sessions/{first['id']}/message"),
                                  json={"text": "also /admin"})
    assert r.status_code == 200, r.text
    msg = await fake.recv("session.message")
    assert msg["session_id"] == first["id"] and msg["data"] == {"text": "also /admin"}
    assert r.json()["session"]["id"] == first["id"]

    r = await console.client.post(path(assessment, f"sessions/{second['id']}/interrupt"))
    assert r.status_code == 200
    assert (await fake.recv("session.interrupt"))["session_id"] == second["id"]

    r = await console.client.delete(path(assessment, f"sessions/{first['id']}"))
    assert r.status_code == 200
    assert (await fake.recv("session.stop"))["session_id"] == first["id"]
    assert not token_active(pentest["env"]["ANTHROPIC_AUTH_TOKEN"])
    assert token_active(free["env"]["ANTHROPIC_AUTH_TOKEN"])

    # A place is free again.
    r = await new_session(console, assessment)
    assert r.status_code == 200, r.text
    await fake.close()
    await console.close()


async def test_a_message_to_an_idle_session_counts_against_the_cap(backend, setup, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    get_settings(db).max_sessions = 1
    db.commit()
    first = (await new_session(console, assessment)).json()["session"]["id"]
    await fake.recv("session.start")
    await running(fake, first, "idle")
    second = (await new_session(console, assessment)).json()["session"]["id"]
    await fake.recv("session.start")
    await running(fake, second)
    r = await console.client.post(path(assessment, f"sessions/{first}/message"), json={"text": "go"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "too_many_sessions"
    # The running one takes messages as usual.
    r = await console.client.post(path(assessment, f"sessions/{second}/message"), json={"text": "go"})
    assert r.status_code == 200, r.text
    await fake.close()
    await console.close()


async def test_a_copy_of_a_session(backend, setup, make, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    first = (await new_session(console, assessment, kind="free")).json()["session"]["id"]
    await fake.recv("session.start")
    await running(fake, first, "idle")

    r = await new_session(console, assessment, fork_from=first, prompt="Pick up from there")
    assert r.status_code == 200, r.text
    copy = r.json()["session"]
    assert copy["id"] != first and copy["forked_from"] == first
    assert copy["kind"] == "free"  # as the session it copies
    data = (await fake.recv("session.start"))["data"]
    assert data["fork_from"] == first and data["resume"] is False and data["session_id"] == copy["id"]

    r = await new_session(console, assessment, fork_from="nope")
    assert r.status_code == 404 and r.json()["detail"]["code"] == "no_session"
    other = make.assessment()
    db.add(AgentSession(id="elsewhere", assessment_id=other.id, state="idle"))
    db.commit()
    r = await new_session(console, assessment, fork_from="elsewhere")
    assert r.status_code == 404
    await fake.close()
    await console.close()


async def test_rename_and_archive(backend, setup, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    sid = (await new_session(console, assessment)).json()["session"]["id"]
    await fake.recv("session.start")
    await running(fake, sid)

    r = await console.client.patch(path(assessment, f"sessions/{sid}"), json={"title": "  Recon v2 "})
    assert r.status_code == 200, r.text
    db.expire_all()
    assert db.get(AgentSession, sid).title == "Recon v2"
    r = await console.client.patch(path(assessment, f"sessions/{sid}"), json={"title": "   "})
    assert r.status_code == 422
    r = await console.client.patch(path(assessment, f"sessions/{sid}"), json={})
    assert r.status_code == 422

    r = await console.client.patch(path(assessment, f"sessions/{sid}"), json={"archived": True})
    assert r.status_code == 409  # running: stop it first
    await running(fake, sid, "idle")
    r = await console.client.patch(path(assessment, f"sessions/{sid}"), json={"archived": True})
    assert r.status_code == 200, r.text
    assert (await console.client.get(path(assessment, "sessions"))).json()["sessions"] == []
    archived = (await console.client.get(path(assessment, "sessions?archived=true"))).json()
    assert [s["id"] for s in archived["sessions"]] == [sid]
    assert archived["sessions"][0]["archived_at"]

    r = await console.client.get(path(assessment, "sessions/not-a-session"))
    assert r.status_code == 404
    await fake.close()
    await console.close()


async def test_stop_one_worker(backend, setup, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    sid = (await new_session(console, assessment)).json()["session"]["id"]
    await fake.recv("session.start")

    r = await console.client.post(path(assessment, f"sessions/{sid}/workers/w-1/stop"))
    assert r.status_code == 200, r.text
    msg = await fake.recv("worker.stop")
    assert msg["session_id"] == sid and msg["data"] == {"agent_id": "w-1"}
    r = await console.client.post(path(assessment, "sessions/nope/workers/w-1/stop"))
    assert r.status_code == 404
    await fake.close()
    await console.close()


async def test_each_session_has_its_numbers(backend, setup, db):
    admin, assessment, _ = setup
    console = Console(backend, admin)
    start = datetime.now(timezone.utc) - timedelta(hours=1)
    db.add(AgentSession(id="s-num", assessment_id=assessment.id, state="idle", title="Numbers",
                        started_at=start, model="claude-sonnet-5-5"))
    db.add(AgentWorker(assessment_id=assessment.id, session_id="s-num", agent_id="w-1",
                       mission="Users API", status="running"))

    def usage(minutes, agent_id=None, request_class="main", inp=0, read=0, written=0, cost=0.01):
        db.add(LlmUsage(assessment_id=assessment.id, session_id="s-num", agent_id=agent_id,
                        request_class=request_class, model="claude-sonnet-5-5",
                        input_tokens=inp, cache_read_input_tokens=read,
                        cache_creation_input_tokens=written, cost_usd=cost,
                        created_at=start + timedelta(minutes=minutes)))

    usage(1, inp=500, read=10_000)
    usage(5, inp=1_000, read=70_000, written=8_000)  # the lead's latest conversation call
    usage(6, request_class="title", inp=40)  # a side call: not the conversation
    usage(4, agent_id="w-1", request_class="subagent", inp=50_000)
    for i, decision in enumerate(("allow", "deny", None)):
        db.add(AgentToolCheck(check_id=f"c-{i}", assessment_id=assessment.id, session_id="s-num",
                              tool="Bash", agent_id="w-1" if i == 2 else None, decision=decision))
    db.add(Card(assessment_id=assessment.id, card_type="finding", title="Old",
                created_at=(start - timedelta(hours=1)).replace(tzinfo=None)))
    db.add(Card(assessment_id=assessment.id, card_type="finding", title="New",
                created_at=(start + timedelta(minutes=10)).replace(tzinfo=None)))
    db.add(Card(assessment_id=assessment.id, card_type="observation", title="Note",
                created_at=(start + timedelta(minutes=10)).replace(tzinfo=None)))
    db.commit()

    listed = (await console.client.get(path(assessment, "sessions"))).json()
    session = listed["sessions"][0]
    numbers = session["numbers"]
    assert numbers["context"] == {"tokens": 79_000, "window": 200_000, "percent": 39.5}
    assert (numbers["commands"], numbers["waiting_approval"]) == (3, 1)
    assert numbers["findings"] == 1
    assert numbers["llm_calls"] == 4 and numbers["cost_usd"] == pytest.approx(0.04)
    worker = session["workers"][0]
    assert worker["context"] == {"tokens": 50_000, "window": 200_000, "percent": 25.0}
    assert (worker["commands"], worker["waiting_approval"]) == (1, 1)

    # Settings > AI may set the model's window.
    get_settings(db).context_window = 100_000
    db.commit()
    listed = (await console.client.get(path(assessment, "sessions"))).json()
    assert listed["sessions"][0]["numbers"]["context"]["percent"] == 79.0
    await console.close()


async def test_a_hello_with_several_sessions(backend, setup, db):
    _, assessment, key = setup
    for sid, state in (("a", "running"), ("b", "idle"), ("c", "held_by_terminal"), ("d", "running")):
        db.add(AgentSession(id=sid, assessment_id=assessment.id, state=state))
    db.commit()
    fake = FakeAgentd(backend, key)
    await fake.connect(state="idle", sessions=[
        {"session_id": "a", "state": "waiting_approval", "live": True},
        {"session_id": "b", "state": "idle", "live": True},
    ])
    # The terminal's session goes back to the terminal; the lost one ends.
    assert (await fake.recv("terminal.handoff"))["session_id"] == "c"
    await asyncio.sleep(0.3)
    db.expire_all()
    assert db.get(AgentSession, "a").state == "waiting_approval"
    assert db.get(AgentSession, "b").state == "idle"
    assert db.get(AgentSession, "d").state == "ended"
    assert db.get(AgentSession, "d").detail == {"reason": "agentd_restarted"}
    await fake.close()


async def test_events_of_one_session(backend, setup, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    await fake.send("message.user", {"text": "one"}, "s-1")
    await fake.send("message.user", {"text": "two"}, "s-2")
    await asyncio.sleep(0.3)
    body = (await console.client.get(path(assessment, "events?session_id=s-2"))).json()
    assert [e["data"]["text"] for e in body["events"]] == ["two"]
    body = (await console.client.get(path(assessment, "events"))).json()
    assert len(body["events"]) == 2
    await fake.close()
    await console.close()


async def test_the_terminal_takes_one_session_while_another_runs(backend, setup, db):
    admin, assessment, key = setup
    console = Console(backend, admin)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    busy = (await new_session(console, assessment)).json()["session"]["id"]
    await fake.recv("session.start")
    await running(fake, busy)
    quiet = (await new_session(console, assessment)).json()["session"]["id"]
    await fake.recv("session.start")
    await running(fake, quiet, "idle")

    take = asyncio.ensure_future(console.client.post(path(assessment, f"sessions/{quiet}/terminal")))
    handoff = await fake.recv("terminal.handoff")
    assert handoff["session_id"] == quiet
    await fake.send("state", {"state": "held_by_terminal"}, quiet)
    r = await take
    assert r.status_code == 200, r.text
    assert (r.json()["session_id"], r.json()["resume"]) == (quiet, True)
    listed = (await console.client.get(path(assessment, "sessions"))).json()
    states = {s["id"]: s["state"] for s in listed["sessions"]}
    assert states == {busy: "running", quiet: "held_by_terminal"}

    r = await console.client.delete(path(assessment, f"sessions/{quiet}/terminal"))
    assert r.status_code == 200, r.text
    assert (await fake.recv("terminal.release"))["session_id"] == quiet
    db.expire_all()
    assert db.get(AgentSession, quiet).state == "ended"
    assert db.get(AgentSession, busy).state == "running"
    await fake.close()
    await console.close()

"""
The approval bridge: tool.check -> AIDA command settings -> pending_commands
-> tool.decision, with a fake aida-agentd.
"""
import asyncio
import json
import uuid
from datetime import datetime, timedelta

import pytest

from agentd_support import Console, FakeAgentd
from models import CommandHistory, PendingCommand
from models.agent import AgentSession, AgentToolCheck
from services.agentd.approvals import approvals, needs_approval


@pytest.fixture
def setup(make):
    admin = make.user(role="admin")
    assessment = make.assessment()
    key = make.api_key(admin, scope="agent", assessment=assessment)
    return admin, assessment, key


def settings(make, mode, keywords=None, timeout=30):
    make.setting("command_execution_mode", mode)
    if keywords is not None:
        make.setting("command_filter_keywords", json.dumps(keywords))
    make.setting("command_timeout_seconds", str(timeout))


async def check(fake, command, sid="session-1", check_id=None, tool="Bash"):
    check_id = check_id or str(uuid.uuid4())
    await fake.send("tool.check", {"check_id": check_id, "tool": tool,
                                   "input": {"command": command, "description": "test"},
                                   "tool_use_id": "toolu_" + check_id[:8]}, sid)
    return check_id


def test_needs_approval_rules():
    open_, closed = {"execution_mode": "open"}, {"execution_mode": "closed"}
    filt = {"execution_mode": "filter", "filter_keywords": ["rm", "SUDO"]}
    assert needs_approval("ls", open_, "settings") == (False, [])
    assert needs_approval("ls", closed, "settings") == (True, [])
    assert needs_approval("rm -rf x", filt, "settings") == (True, ["rm"])
    assert needs_approval("sudo id", filt, "settings") == (True, ["SUDO"])
    assert needs_approval("nmap host", filt, "settings") == (False, [])
    assert needs_approval("ls", open_, "ask_all") == (True, [])


async def test_open_mode_allows_at_once(backend, setup, make, db):
    _, assessment, key = setup
    settings(make, "open")
    fake = FakeAgentd(backend, key)
    await fake.connect()
    check_id = await check(fake, "nmap -sV 10.0.0.1")
    decision = await fake.recv("tool.decision")
    assert decision["data"] == {"check_id": check_id, "decision": "allow"}
    assert decision["session_id"] == "session-1"
    assert db.query(PendingCommand).count() == 0
    row = db.get(AgentToolCheck, check_id)
    assert row.decision == "allow" and row.command == "nmap -sV 10.0.0.1"
    await fake.close()


async def test_closed_mode_waits_for_a_person_then_runs_nothing_here(backend, setup, make, db):
    admin, assessment, key = setup
    settings(make, "closed", timeout=120)
    console = Console(backend, admin)
    await console.watch(assessment.id)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    check_id = await check(fake, "rm -rf /workspace/x")

    pending = await fake.recv("tool.pending")
    assert pending["data"]["check_id"] == check_id
    assert pending["data"]["timeout_seconds"] == 120
    command_id = pending["data"]["pending_command_id"]
    card = await console.event("command_pending_approval")
    assert card["data"]["id"] == command_id
    assert card["data"]["source"] == "agent"
    assert card["data"]["tool_use_id"] == "toolu_" + check_id[:8]
    row = db.get(PendingCommand, command_id)
    assert (row.command, row.phase, row.command_type, row.status) == \
        ("rm -rf /workspace/x", "agent", "shell", "pending")
    assert await fake.no_frame(0.5)  # no decision yet

    r = await console.client.post(f"/pending-commands/{command_id}/approve", json={"approved_by": "alice"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"
    decision = await fake.recv("tool.decision")
    assert decision["data"] == {"check_id": check_id, "decision": "allow"}
    await console.event("command_approved")
    db.expire_all()
    row = db.get(PendingCommand, command_id)
    assert row.status == "approved" and row.resolved_by == "alice"
    # Approving lets the agent run it: the backend runs nothing itself.
    assert db.query(CommandHistory).count() == 0
    # Already decided: a second approval is refused like for any command.
    r = await console.client.post(f"/pending-commands/{command_id}/approve", json={})
    assert r.status_code == 400
    await fake.close()
    await console.close()


async def test_rejection_reaches_the_agent_with_its_reason(backend, setup, make, db):
    admin, assessment, key = setup
    settings(make, "closed")
    console = Console(backend, admin)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    check_id = await check(fake, "curl http://out-of-scope.example")
    command_id = (await fake.recv("tool.pending"))["data"]["pending_command_id"]
    r = await console.client.post(f"/pending-commands/{command_id}/reject",
                                  json={"rejection_reason": "out of scope"})
    assert r.status_code == 200
    decision = await fake.recv("tool.decision")
    assert decision["data"] == {"check_id": check_id, "decision": "deny", "reason": "out of scope"}
    assert db.get(AgentToolCheck, check_id).decision == "deny"
    await fake.close()
    await console.close()


async def test_filter_mode_asks_only_for_keywords(backend, setup, make, db):
    _, _, key = setup
    settings(make, "filter", keywords=["rm", "drop"])
    fake = FakeAgentd(backend, key)
    await fake.connect()
    allowed = await check(fake, "nmap -p 80 10.0.0.1")
    assert (await fake.recv("tool.decision"))["data"] == {"check_id": allowed, "decision": "allow"}
    asked = await check(fake, "psql -c 'DROP TABLE users'")
    pending = await fake.recv("tool.pending")
    assert pending["data"]["check_id"] == asked
    row = db.get(PendingCommand, pending["data"]["pending_command_id"])
    assert row.matched_keywords == ["drop"]
    await fake.close()


async def test_ask_all_session_asks_even_in_open_mode(backend, setup, make, db):
    _, assessment, key = setup
    settings(make, "open")
    db.add(AgentSession(id="careful", assessment_id=assessment.id, state="running",
                        approval_mode="ask_all"))
    db.commit()
    fake = FakeAgentd(backend, key)
    await fake.connect()
    asked = await check(fake, "ls", sid="careful")
    assert (await fake.recv("tool.pending"))["data"]["check_id"] == asked
    # Another session of the assessment follows the settings.
    other = await check(fake, "ls", sid="other")
    assert (await fake.recv("tool.decision"))["data"] == {"check_id": other, "decision": "allow"}
    await fake.close()


async def test_timeout_denies_the_command(backend, setup, make, db):
    admin, assessment, key = setup
    settings(make, "closed", timeout=1)
    console = Console(backend, admin)
    await console.watch(assessment.id)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    check_id = await check(fake, "sleep 100")
    command_id = (await fake.recv("tool.pending"))["data"]["pending_command_id"]
    decision = await fake.recv("tool.decision", timeout=5)
    assert decision["data"] == {"check_id": check_id, "decision": "deny", "reason": "timeout"}
    timeout_event = await console.event("command_timeout")
    assert timeout_event["data"]["command_id"] == command_id
    db.expire_all()
    assert db.get(PendingCommand, command_id).status == "timeout"
    # Too late to approve.
    r = await console.client.post(f"/pending-commands/{command_id}/approve", json={})
    assert r.status_code == 400
    await fake.close()
    await console.close()


async def test_resent_checks_get_the_same_answer(backend, setup, make, db):
    _, _, key = setup
    settings(make, "closed", timeout=120)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    check_id = await check(fake, "id")
    command_id = (await fake.recv("tool.pending"))["data"]["pending_command_id"]

    # aida-agentd reconnects and resends the check still waiting.
    await fake.close()
    again = FakeAgentd(backend, key)
    await again.connect()
    await check(again, "id", check_id=check_id)
    assert (await again.recv("tool.pending"))["data"]["pending_command_id"] == command_id
    assert db.query(PendingCommand).count() == 1

    console = Console(backend, setup[0])
    r = await console.client.post(f"/pending-commands/{command_id}/reject", json={})
    assert r.status_code == 200
    assert (await again.recv("tool.decision"))["data"]["decision"] == "deny"

    # The decision was lost with a connection: the resent check gets it again.
    await check(again, "id", check_id=check_id)
    assert (await again.recv("tool.decision"))["data"] == {"check_id": check_id, "decision": "deny"}
    assert db.query(PendingCommand).count() == 1
    await again.close()
    await console.close()


async def test_decision_waits_while_agentd_is_offline(backend, setup, make, db):
    admin, _, key = setup
    settings(make, "closed", timeout=120)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    check_id = await check(fake, "whoami")
    command_id = (await fake.recv("tool.pending"))["data"]["pending_command_id"]
    await fake.close()
    await asyncio.sleep(0.3)
    console = Console(backend, admin)
    r = await console.client.post(f"/pending-commands/{command_id}/approve", json={})
    assert r.status_code == 200
    again = FakeAgentd(backend, key)
    await again.connect()
    await check(again, "whoami", check_id=check_id)
    assert (await again.recv("tool.decision"))["data"] == {"check_id": check_id, "decision": "allow"}
    await again.close()
    await console.close()


async def test_interrupt_refuses_the_waiting_commands(backend, setup, make, db):
    admin, assessment, key = setup
    settings(make, "closed", timeout=120)
    db.add(AgentSession(id="s-int", assessment_id=assessment.id, state="waiting_approval"))
    db.commit()
    fake = FakeAgentd(backend, key)
    await fake.connect(state="waiting_approval", session_id="s-int", live=True)
    check_id = await check(fake, "nikto -h target", sid="s-int")
    command_id = (await fake.recv("tool.pending"))["data"]["pending_command_id"]
    console = Console(backend, admin)
    r = await console.client.post(f"/assessments/{assessment.id}/agent/session/interrupt")
    assert r.status_code == 200, r.text
    assert (await fake.recv("session.interrupt"))["session_id"] == "s-int"
    decision = await fake.recv("tool.decision")
    assert decision["data"] == {"check_id": check_id, "decision": "deny", "reason": "interrupted"}
    db.expire_all()
    row = db.get(PendingCommand, command_id)
    assert row.status == "rejected" and row.rejection_reason == "Agent session interrupted"
    await fake.close()
    await console.close()


async def test_deleting_a_waiting_command_refuses_it(backend, setup, make, db):
    admin, _, key = setup
    settings(make, "closed", timeout=120)
    fake = FakeAgentd(backend, key)
    await fake.connect()
    check_id = await check(fake, "hydra ...")
    command_id = (await fake.recv("tool.pending"))["data"]["pending_command_id"]
    console = Console(backend, admin)
    assert (await console.client.delete(f"/pending-commands/{command_id}")).status_code == 200
    assert (await fake.recv("tool.decision"))["data"] == \
        {"check_id": check_id, "decision": "deny", "reason": "deleted"}
    await fake.close()
    await console.close()


async def test_only_bash_is_checked(backend, setup, make):
    _, _, key = setup
    settings(make, "open")
    fake = FakeAgentd(backend, key)
    await fake.connect()
    check_id = await check(fake, "x", tool="Write")
    assert (await fake.recv("tool.decision"))["data"] == \
        {"check_id": check_id, "decision": "deny", "reason": "unsupported_tool"}
    await fake.close()


async def test_check_ids_of_another_assessment_are_ignored(backend, make, db):
    admin = make.user(role="admin")
    a, b = make.assessment(), make.assessment()
    settings(make, "open")
    fake_a = FakeAgentd(backend, make.api_key(admin, scope="agent", assessment=a))
    fake_b = FakeAgentd(backend, make.api_key(admin, scope="agent", assessment=b))
    await fake_a.connect()
    await fake_b.connect()
    check_id = await check(fake_a, "id")
    await fake_a.recv("tool.decision")
    await check(fake_b, "id", check_id=check_id)
    assert await fake_b.no_frame(0.7)
    assert db.get(AgentToolCheck, check_id).assessment_id == a.id
    await fake_a.close()
    await fake_b.close()


async def test_timers_come_back_after_a_restart(backend, setup, make, db):
    _, assessment, key = setup
    pending = PendingCommand(assessment_id=assessment.id, command="id", phase="agent",
                             command_type="shell", status="pending", timeout_seconds=30,
                             created_at=datetime.utcnow() - timedelta(seconds=60))
    db.add(pending)
    db.flush()
    db.add(AgentToolCheck(check_id="old-check", assessment_id=assessment.id, session_id="s-old",
                          tool="Bash", command="id", pending_command_id=pending.id))
    db.commit()
    fake = FakeAgentd(backend, key)
    await fake.connect()
    assert backend.call(approvals.rearm()) == 1
    decision = await fake.recv("tool.decision", timeout=5)
    assert decision["data"] == {"check_id": "old-check", "decision": "deny", "reason": "timeout"}
    db.expire_all()
    assert db.get(PendingCommand, pending.id).status == "timeout"
    await fake.close()

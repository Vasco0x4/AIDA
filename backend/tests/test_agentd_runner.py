"""
The session routes' container, through the real aida-runner (served on a
local port, on the runner tests' fake Docker Engine): RunnerAgentContainers.
"""
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentd_support import Console
from config import settings as app_settings
from models.api_key import ApiKey
from services.agent_runner import RunnerClient
from services.agentd import containers as agent_containers
from services.agentd.containers import ContainerError, RunnerAgentContainers

RUNNER_DIR = Path(__file__).resolve().parents[2] / "runner"
for path in (RUNNER_DIR, RUNNER_DIR / "tests"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from aida_runner import Runner, RunnerHTTPServer  # noqa: E402
from fake_docker import SECRET, FakeDocker, make_config  # noqa: E402


@pytest.fixture
def runner():
    docker = FakeDocker()
    docker.add_image()
    docker.add_backend()
    server = RunnerHTTPServer(("127.0.0.1", 0), Runner(make_config(), docker), SECRET)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = RunnerClient(f"http://127.0.0.1:{server.server_address[1]}", SECRET)
    yield docker, client
    server.shutdown()
    server.server_close()


@pytest.fixture
def setup(make, db):
    admin = make.user(role="admin")
    assessment = make.assessment(name="Acme Corp")
    assessment.workspace_path = "/workspace/Acme_Corp"
    db.commit()
    return admin, assessment


def web_keys(db, assessment):
    return db.query(ApiKey).filter(ApiKey.assessment_id == assessment.id,
                                   ApiKey.name.startswith("web agent: ")).all()


async def test_ensure_status_and_kill_terminal(runner, setup, db):
    docker, client = runner
    admin, assessment = setup
    containers = RunnerAgentContainers(lambda: client)

    assert (await containers.status(assessment.id)).state == "absent"
    created = await containers.ensure(assessment.id, admin.id)
    assert created.state == "running"
    assert created.name == f"aida-agent-{assessment.id}"
    assert created.sandbox == "2" and created.outdated is None
    # The container's MCP key is minted for the admin starting the session.
    [key] = web_keys(db, assessment)
    assert (key.scope, key.owner_user_id, key.revoked_at) == ("agent", admin.id, None)
    env = dict(e.split("=", 1) for e in docker.containers.get(created.name)["Config"]["Env"])
    assert env["AIDA_AGENT_KEY"].startswith(key.key_prefix)

    again = await containers.ensure(assessment.id, admin.id)  # idempotent, same key
    assert again.state == "running"
    db.expire_all()
    assert len(web_keys(db, assessment)) == 1
    assert (await containers.status(assessment.id)).state == "running"
    await containers.kill_terminal(assessment.id)


async def test_outdated_containers_are_not_replaced(runner, setup, db):
    _, client = runner
    admin, assessment = setup
    containers = RunnerAgentContainers(lambda: client)
    await containers.ensure(assessment.id, admin.id)
    [key] = web_keys(db, assessment)
    key.revoked_at = datetime.now(timezone.utc)  # e.g. by the older `aida run`
    db.commit()
    assert (await containers.status(assessment.id)).outdated == "its AIDA key was revoked"
    with pytest.raises(ContainerError) as exc:
        await containers.ensure(assessment.id, admin.id)
    assert (exc.value.status, exc.value.code) == (409, "container_outdated")
    assert exc.value.extra["reasons"] == ["its AIDA key was revoked"]


async def test_runner_down_and_missing_user(setup):
    admin, assessment = setup
    dead = RunnerAgentContainers(lambda: RunnerClient("http://127.0.0.1:9", SECRET))
    with pytest.raises(ContainerError) as exc:
        await dead.ensure(assessment.id, admin.id)
    assert (exc.value.status, exc.value.code) == (503, "container_unavailable")
    with pytest.raises(ContainerError):
        await dead.kill_terminal(assessment.id)
    with pytest.raises(ContainerError):
        await RunnerAgentContainers(lambda: None).ensure(assessment.id, None)


async def test_session_start_goes_through_the_runner(backend, runner, setup, make, db, monkeypatch):
    _, client = runner
    admin, assessment = setup
    make.llm_provider(kind="custom", agent_model="claude-sonnet-5-5", retest_model="claude-haiku-5-5")
    monkeypatch.setattr(app_settings, "AGENTD_CONNECT_TIMEOUT", 1.0)
    agent_containers.set_agent_containers(RunnerAgentContainers(lambda: client))
    console = Console(backend, admin)

    # The runner creates the container; nothing connects on a fake Docker.
    r = await console.client.post(f"/assessments/{assessment.id}/agent/session", json={"prompt": "go"})
    assert r.status_code == 504 and r.json()["detail"]["code"] == "agentd_unreachable"
    assert len(web_keys(db, assessment)) == 1
    status = (await console.client.get(f"/assessments/{assessment.id}/agent/session")).json()
    assert status["container"] == "running" and status["agentd"] == "disconnected"

    [key] = web_keys(db, assessment)
    key.revoked_at = datetime.now(timezone.utc)
    db.commit()
    r = await console.client.post(f"/assessments/{assessment.id}/agent/session", json={"prompt": "go"})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "container_outdated"
    assert r.json()["detail"]["reasons"] == ["its AIDA key was revoked"]
    status = (await console.client.get(f"/assessments/{assessment.id}/agent/session")).json()
    assert status["container_outdated"] == "its AIDA key was revoked"
    await console.close()

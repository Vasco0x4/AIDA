"""
Agent container routes (api/agent_container.py), and the removal of the
container when its assessment is deleted (api/assessments.py), against the
real aida-runner API (runner/aida_runner.py served on a local port) on a fake
Docker Engine: the backend's requests go through the runner's own validation.
"""
import shutil
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi import Depends, FastAPI

from api import agent_container, assessments
from auth import create_access_token, pwd_context, require_admin
from models.api_key import ApiKey
from models.assessment import Assessment
from models.llm import LlmGatewayToken
from services.agent_runner import RunnerClient, RunnerError, get_runner
from services.llm.policy import hash_token

RUNNER_DIR = Path(__file__).resolve().parents[2] / "runner"
for path in (RUNNER_DIR, RUNNER_DIR / "tests"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from aida_runner import Runner, RunnerHTTPServer, RunnerUnixHTTPServer  # noqa: E402
from fake_docker import AGENT_IMAGE, ROOT, SECRET, FakeDocker, make_config  # noqa: E402


class Stack:
    """A runner on a fake Docker, served over HTTP like in docker-compose.yml."""

    def __init__(self):
        self.docker = FakeDocker()
        self.docker.add_image()
        self.docker.add_backend()
        self.runner = Runner(make_config(), self.docker)
        self.server = RunnerHTTPServer(("127.0.0.1", 0), self.runner, SECRET)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client = RunnerClient(f"http://127.0.0.1:{self.server.server_address[1]}", SECRET)

    def container(self, assessment_id):
        return self.docker.containers.get(f"aida-agent-{assessment_id}")

    def env(self, assessment_id):
        return dict(e.split("=", 1) for e in self.container(assessment_id)["Config"]["Env"])

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stack():
    s = Stack()
    yield s
    s.close()


@pytest.fixture
def admin(make):
    return make.user(role="admin")


@pytest.fixture
def assessment(make, db):
    row = make.assessment(name="Acme Corp")
    row.workspace_path = "/workspace/Acme_Corp"
    row.container_name = "aida-pentest"
    db.commit()
    return row


def _app(client) -> FastAPI:
    app = FastAPI()
    app.include_router(agent_container.router, prefix="/api", dependencies=[Depends(require_admin)])
    app.include_router(assessments.router, prefix="/api", dependencies=[Depends(require_admin)])
    app.dependency_overrides[get_runner] = lambda: client
    return app


async def api(stack_or_client, method, path, user, **kwargs):
    client = stack_or_client.client if isinstance(stack_or_client, Stack) else stack_or_client
    transport = httpx.ASGITransport(app=_app(client))
    headers = {"authorization": f"Bearer {create_access_token(user.id, user.username)}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://aida") as http:
        return await http.request(method, path, headers=headers, **kwargs)


def key_row(db, full_key) -> ApiKey:
    db.expire_all()
    rows = db.query(ApiKey).filter(ApiKey.key_prefix == full_key[:12]).all()
    [row] = [r for r in rows if pwd_context.verify(full_key, r.key_hash)]
    return row


def url(assessment, query=""):
    return f"/api/assessments/{assessment.id}/agent/container{query}"


def web_keys(db, assessment, revoked=None):
    db.expire_all()
    query = db.query(ApiKey).filter(ApiKey.assessment_id == assessment.id,
                                    ApiKey.name.startswith("web agent: "))
    if revoked is not None:
        query = query.filter(ApiKey.revoked_at.isnot(None) if revoked else ApiKey.revoked_at.is_(None))
    return query.order_by(ApiKey.id).all()


# --- POST -------------------------------------------------------------------------------

async def test_post_creates_the_container_with_a_bound_key(stack, admin, assessment, db):
    resp = await api(stack, "POST", url(assessment), admin)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body == {
        "state": "running", "name": f"aida-agent-{assessment.id}", "image": AGENT_IMAGE,
        "sandbox": "3", "created_at": "2026-11-27T17:02:03.123456+00:00", "outdated": None,
        "update_available": False, "memory_bytes": 4 * 1024**3, "cap_add": ["NET_RAW"],
        "created": True,
    }
    [key] = web_keys(db, assessment)
    assert (key.scope, key.assessment_id, key.owner_user_id) == ("agent", assessment.id, admin.id)
    assert key.name == "web agent: Acme Corp"

    env = stack.env(assessment.id)
    assert pwd_context.verify(env["AIDA_AGENT_KEY"], key.key_hash)
    assert env["AIDA_AGENT_KEY"] not in resp.text
    assert env["AIDA_WORKSPACE"] == "/workspace/Acme_Corp"
    assert env["AIDA_ASSESSMENT_ID"] == str(assessment.id)
    assert env["ANTHROPIC_BASE_URL"] == "http://aida-backend:8000/llm"
    assert "ANTHROPIC_AUTH_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env


async def test_post_is_idempotent_and_reuses_the_key(stack, admin, assessment, db):
    await api(stack, "POST", url(assessment), admin)
    key = stack.env(assessment.id)["AIDA_AGENT_KEY"]
    resp = await api(stack, "POST", url(assessment), admin)
    assert resp.status_code == 200 and resp.json()["created"] is False
    assert len(web_keys(db, assessment)) == 1
    assert stack.env(assessment.id)["AIDA_AGENT_KEY"] == key
    assert len(stack.docker.created) == 1


async def test_post_starts_a_stopped_container(stack, admin, assessment):
    await api(stack, "POST", url(assessment), admin)
    await api(stack, "DELETE", url(assessment), admin)
    assert stack.container(assessment.id)["State"]["Running"] is False
    resp = await api(stack, "POST", url(assessment), admin)
    assert resp.json()["state"] == "running" and resp.json()["created"] is False


async def test_revoked_key_needs_a_recreate(stack, admin, assessment, db, make):
    await api(stack, "POST", url(assessment), admin)
    [key] = web_keys(db, assessment)
    key.revoked_at = datetime.now(timezone.utc)   # e.g. revoked in Settings
    db.commit()

    status = (await api(stack, "GET", url(assessment), admin)).json()
    assert status["outdated"] == "its AIDA key was revoked"
    resp = await api(stack, "POST", url(assessment), admin)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "container_outdated"

    terminal_key = make.api_key(admin, scope="agent", assessment=assessment)  # `aida run`'s
    token = make.gateway_token(assessment)
    resp = await api(stack, "POST", url(assessment, "?recreate=true"), admin)
    assert resp.status_code == 200, resp.text
    assert resp.json()["created"] is True and resp.json()["outdated"] is None
    [new_key] = web_keys(db, assessment, revoked=False)
    assert pwd_context.verify(stack.env(assessment.id)["AIDA_AGENT_KEY"], new_key.key_hash)
    # The terminal's key is not the web agent's to revoke; gateway tokens are.
    assert key_row(db, terminal_key).revoked_at is None
    assert db.query(LlmGatewayToken).filter(LlmGatewayToken.token_hash == hash_token(token)
                                            ).one().revoked_at is not None


async def test_container_made_by_aida_run_is_not_replaced_silently(stack, admin, assessment):
    docker = stack.docker
    docker.containers[f"aida-agent-{assessment.id}"] = {
        "Id": "legacy", "Name": f"/aida-agent-{assessment.id}", "Created": "2026-11-20T10:00:00Z",
        "Image": docker.images[AGENT_IMAGE]["Id"],
        "Config": {"Image": AGENT_IMAGE, "Env": docker.images[AGENT_IMAGE]["Config"]["Env"],
                   "Labels": {"aida.role": "agent", "aida.assessment.id": str(assessment.id),
                              "aida.sandbox": "3"},
                   "Cmd": ["sleep", "infinity"], "Entrypoint": None, "User": "",
                   "WorkingDir": "/workspace/Acme_Corp"},
        "HostConfig": {"NetworkMode": f"aida-agent-net-{assessment.id}", "Init": True,
                       "CapDrop": ["ALL"], "CapAdd": ["NET_RAW"],
                       "Binds": [f"{ROOT}/Acme_Corp:/workspace/Acme_Corp"]},
        "Mounts": [{}], "State": {"Running": True, "Status": "running"},
    }
    status = (await api(stack, "GET", url(assessment), admin)).json()
    assert status["state"] == "running" and status["outdated"]
    resp = await api(stack, "POST", url(assessment), admin)
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "container_outdated"
    assert any("aida-runner" in r for r in detail["reasons"])
    assert stack.container(assessment.id)["Id"] == "legacy"

    resp = await api(stack, "POST", url(assessment, "?recreate=true"), admin)
    assert resp.status_code == 200 and resp.json()["created"] is True


async def test_workspace_is_derived_when_missing(stack, admin, make, db):
    row = make.assessment(name="New Client 2027")
    row.workspace_path = None
    db.commit()
    resp = await api(stack, "POST", url(row), admin)
    assert resp.status_code == 200, resp.text
    assert stack.env(row.id)["AIDA_WORKSPACE"] == "/workspace/New_Client_2027"


async def test_label_has_no_control_characters(stack, admin, make, db):
    row = make.assessment(name="Acme ‍\U0001F468‍\U0001F4BB\nCorp")
    row.workspace_path = "/workspace/Acme"
    db.commit()
    resp = await api(stack, "POST", url(row), admin)
    assert resp.status_code == 200, resp.text
    label = stack.container(row.id)["Config"]["Labels"]["aida.assessment.name"]
    assert "\n" not in label and "‍" not in label


async def test_bad_workspace_is_refused_by_the_runner(stack, admin, make, db):
    row = make.assessment(name="Evil")
    row.workspace_path = "/workspace/../../etc"
    db.commit()
    resp = await api(stack, "POST", url(row), admin)
    assert resp.status_code == 503
    assert resp.json()["detail"]["code"] == "container_unavailable"
    assert stack.docker.created == []
    # The key minted for it was revoked straight away.
    assert web_keys(db, row, revoked=False) == []


async def test_exegol_workspaces_are_not_supported(stack, admin, make, db):
    row = make.assessment(name="Legacy")
    row.workspace_path, row.container_name = "/workspace/Legacy", "exegol-default"
    db.commit()
    resp = await api(stack, "POST", url(row), admin)
    assert resp.status_code == 503
    assert resp.json()["detail"]["reason"] == "exegol_workspace"


# --- GET / DELETE ---------------------------------------------------------------------------

async def test_get_reports_absent(stack, admin, assessment):
    resp = await api(stack, "GET", url(assessment), admin)
    assert resp.status_code == 200
    assert resp.json() == {"state": "absent", "name": f"aida-agent-{assessment.id}", "image": None,
                           "sandbox": None, "created_at": None, "outdated": None,
                           "update_available": False, "memory_bytes": None, "cap_add": None}


async def test_delete_stops_and_revokes_gateway_tokens(stack, admin, assessment, db, make):
    await api(stack, "POST", url(assessment), admin)
    token = make.gateway_token(assessment)
    resp = await api(stack, "DELETE", url(assessment), admin)
    assert resp.status_code == 200
    assert resp.json()["state"] == "stopped" and resp.json()["revoked_tokens"] == 1
    db.expire_all()
    assert db.query(LlmGatewayToken).filter(LlmGatewayToken.token_hash == hash_token(token)
                                            ).one().revoked_at is not None
    # Stopping keeps the container's key: it starts again with it.
    assert len(web_keys(db, assessment, revoked=False)) == 1


async def test_delete_remove_cleans_up_everything(stack, admin, assessment, db, make):
    await api(stack, "POST", url(assessment), admin)
    terminal_key = make.api_key(admin, scope="agent", assessment=assessment)
    resp = await api(stack, "DELETE", url(assessment, "?remove=true"), admin)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["state"] == "absent"
    assert body["removed"] == {"container": True, "network": True, "claude_volume": True}
    assert body["revoked_keys"] == 1 and body["errors"] == []
    assert web_keys(db, assessment, revoked=False) == []
    assert key_row(db, terminal_key).revoked_at is None
    assert f"aida-agent-net-{assessment.id}" not in stack.docker.networks
    assert f"aida-agent-claude-{assessment.id}" not in stack.docker.volumes


# --- the assessment is deleted ----------------------------------------------------------------

async def test_deleting_the_assessment_removes_its_agent_container(stack, admin, assessment, db, make):
    other = make.assessment(name="Other assessment")
    for row in (assessment, other):
        assert (await api(stack, "POST", url(row), admin)).status_code == 200
    token = make.gateway_token(assessment)
    make.api_key(admin, scope="agent", assessment=assessment)   # `aida run`'s key
    aid, other_id = assessment.id, other.id

    resp = await api(stack, "DELETE", f"/api/assessments/{aid}", admin)
    assert resp.status_code == 204, resp.text
    docker = stack.docker
    assert f"aida-agent-{aid}" not in docker.containers
    assert f"aida-agent-net-{aid}" not in docker.networks
    assert f"aida-agent-claude-{aid}" not in docker.volumes
    assert "aida-agent-workspaces" in docker.volumes   # the workspace stays
    # Its keys and gateway tokens went with it (ON DELETE CASCADE).
    db.expire_all()
    assert db.query(ApiKey).filter(ApiKey.assessment_id == aid).count() == 0
    assert db.query(LlmGatewayToken).filter(LlmGatewayToken.token_hash == hash_token(token)
                                            ).count() == 0
    # Another assessment's container is left alone.
    assert stack.container(other_id)["State"]["Running"]
    assert f"aida-agent-net-{other_id}" in docker.networks


async def test_deleting_an_assessment_without_agent_container(stack, admin, assessment, db):
    aid = assessment.id
    resp = await api(stack, "DELETE", f"/api/assessments/{aid}", admin)
    assert resp.status_code == 204, resp.text
    db.expire_all()
    assert db.get(Assessment, aid) is None
    assert stack.docker.created == []


class FailingRunner:
    """aida-runner down, or not configured."""

    def __init__(self):
        self.removed = []

    def remove(self, assessment_id):
        self.removed.append(assessment_id)
        raise RunnerError(503, "unreachable", "aida-runner is unreachable (ConnectError)")


async def test_the_assessment_is_deleted_even_if_the_runner_fails(admin, assessment, db):
    runner, aid = FailingRunner(), assessment.id
    resp = await api(runner, "DELETE", f"/api/assessments/{aid}", admin)
    assert resp.status_code == 204, resp.text
    assert runner.removed == [aid]
    db.expire_all()
    assert db.get(Assessment, aid) is None


# --- failures and access ----------------------------------------------------------------------

async def test_runner_unreachable(admin, assessment, make, db):
    client = RunnerClient("http://127.0.0.1:9", SECRET)   # nothing listens there
    for method in ("GET", "POST"):
        resp = await api(client, method, url(assessment), admin)
        assert resp.status_code == 503
        assert resp.json()["detail"]["code"] == "container_unavailable"
    assert web_keys(db, assessment, revoked=False) == []
    # Stopping still revokes the gateway tokens: spending stops.
    token = make.gateway_token(assessment)
    resp = await api(client, "DELETE", url(assessment), admin)
    assert resp.status_code == 503
    db.expire_all()
    assert db.query(LlmGatewayToken).filter(LlmGatewayToken.token_hash == hash_token(token)
                                            ).one().revoked_at is not None


async def test_runner_not_configured(admin, assessment):
    resp = await api(RunnerClient("http://aida-runner:8700", None), "GET", url(assessment), admin)
    assert resp.status_code == 503 and resp.json()["detail"]["reason"] == "not_configured"


async def test_wrong_secret_is_refused_by_the_runner(stack, admin, assessment):
    client = RunnerClient(stack.client.base_url, "x" * 48)
    resp = await api(client, "POST", url(assessment), admin)
    assert resp.status_code == 503 and resp.json()["detail"]["reason"] == "unauthorized"
    assert stack.docker.created == []


async def test_admin_only_and_unknown_assessment(stack, make, admin, assessment):
    user = make.user(role="user")
    for method in ("GET", "POST", "DELETE"):
        assert (await api(stack, method, url(assessment), user)).status_code == 403
    resp = await api(stack, "GET", "/api/assessments/999999/agent/container", admin)
    assert resp.status_code == 404 and resp.json()["detail"]["code"] == "not_found"
    assert stack.docker.created == []


async def test_runner_over_its_unix_socket(admin, assessment, db):
    """As in docker-compose.yml: AIDA_RUNNER_URL=unix:/run/aida-runner/runner.sock."""
    directory = tempfile.mkdtemp(prefix="aidarun-", dir="/tmp")
    path = f"{directory}/runner.sock"
    docker = FakeDocker()
    docker.add_image()
    docker.add_backend()
    server = RunnerUnixHTTPServer(path, Runner(make_config(), docker), SECRET)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = RunnerClient(f"unix://{path}", SECRET)
        resp = await api(client, "POST", url(assessment), admin)
        assert resp.status_code == 200, resp.text
        assert resp.json()["created"] is True
        assert (await api(client, "GET", url(assessment), admin)).json()["state"] == "running"
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(directory, ignore_errors=True)

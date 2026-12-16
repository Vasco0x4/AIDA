"""
Out-of-scope alerts (warn only): aida-hook's command log answers with a notice
for the agent, MCP tools ask /scope-alerts/check, and the user dismisses an
alert or adds its host to the scope.

Placeholders only: example.com / example.org and documentation IP ranges.
"""
import asyncio
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
from importlib.machinery import SourceFileLoader
from pathlib import Path

import httpx
import pytest
from fastapi import Depends, FastAPI

from api import agentd, scope_alerts as scope_alerts_api
from auth import create_access_token, get_current_user
from models import Assessment, ScopeAlert

HOOK = Path(__file__).resolve().parents[2] / "agent" / "aida-hook"
AGENT_NET = ("172.20.0.5", 40000)


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(agentd.router, prefix="/api")
    app.include_router(scope_alerts_api.router, prefix="/api",
                       dependencies=[Depends(get_current_user)])
    return app


def request(method, path, *, user=None, key=None, **kwargs):
    async def go():
        transport = httpx.ASGITransport(app=_app(), client=AGENT_NET)
        token = key or create_access_token(user.id, user.username)
        async with httpx.AsyncClient(transport=transport, base_url="http://backend") as http:
            return await http.request(method, path, headers={"authorization": f"Bearer {token}"},
                                      **kwargs)
    return asyncio.run(go())


@pytest.fixture
def setup(make, db):
    user = make.user()
    assessment = make.assessment()
    assessment.scope = "Web app https://app.example.com and its API."
    assessment.target_domains = ["app.example.com"]
    assessment.ip_scopes = ["203.0.113.0/24"]
    db.commit()
    key = make.api_key(user, scope="agent", assessment=assessment)
    return user, assessment, key


def log(key, command, **extra):
    return request("POST", "/api/agentd/command-log", key=key,
                   json={"command": command, "stdout": "", "success": True, **extra})


def alerts(db, assessment):
    db.expire_all()
    return db.query(ScopeAlert).filter(ScopeAlert.assessment_id == assessment.id).order_by(ScopeAlert.id).all()


# --- Bash commands (aida-hook's command log) ----------------------------------------------

def test_active_tool_outside_scope_gets_a_notice_and_one_alert_per_host(setup, db):
    user, assessment, key = setup
    r = log(key, "nmap -sV -p 80,443 198.51.100.7 203.0.113.9")
    assert r.status_code == 201, r.text
    assert r.json()["agent_notice"] == (
        "198.51.100.7 is outside this assessment's scope: don't continue against it "
        "unless the user adds it to the scope.")
    [alert] = alerts(db, assessment)
    assert (alert.host, alert.tool, alert.source, alert.status) == ("198.51.100.7", "nmap", "terminal", "open")

    # Again: the agent is reminded, the user is not notified twice.
    r = log(key, "sqlmap -u 'http://198.51.100.7/item?id=1' --batch")
    assert "198.51.100.7" in r.json()["agent_notice"]
    assert len(alerts(db, assessment)) == 1


def test_in_scope_and_passive_commands_raise_nothing(setup, db):
    user, assessment, key = setup
    for command in (
        "nmap -sV app.example.com 203.0.113.0/25",
        "ffuf -u https://api.app.example.com/FUZZ -w words.txt",
        "curl -s https://example.org/docs",
        "pip install requests && git clone https://github.com/example/tool",
        "curl 'https://crt.sh/?q=%25.example.com&output=json'",
    ):
        r = log(key, command)
        assert r.status_code == 201, r.text
        assert "agent_notice" not in r.json(), command
    assert alerts(db, assessment) == []


def test_assessment_without_scope_raises_nothing(make, db):
    user = make.user()
    assessment = make.assessment()
    key = make.api_key(user, scope="agent", assessment=assessment)
    r = log(key, "nmap 198.51.100.7")
    assert "agent_notice" not in r.json()
    assert alerts(db, assessment) == []


# --- MCP tools (/scope-alerts/check) ------------------------------------------------------

def test_check_for_mcp_tools(setup, db):
    user, assessment, key = setup
    base = f"/api/assessments/{assessment.id}/scope-alerts"
    r = request("POST", f"{base}/check", user=user,
                json={"url": "https://example.org:8443/login", "tool": "http_request"})
    assert r.status_code == 200, r.text
    assert r.json()["notice"].startswith("example.org is outside")
    r = request("POST", f"{base}/check", user=user, json={"url": "https://app.example.com/x"})
    assert r.json()["notice"] is None
    r = request("POST", f"{base}/check", user=user, json={"command": "nikto -h 192.0.2.4"})
    assert r.json()["notice"].startswith("192.0.2.4 is outside")
    found = [(a.host, a.tool, a.source) for a in alerts(db, assessment)]
    assert found == [("example.org", "http_request", "mcp"), ("192.0.2.4", "nikto", "mcp")]


class FakeResponse:
    status_code = 200

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class FakeHttp:
    def __init__(self, notice):
        self.notice, self.posts = notice, []

    async def post(self, url, json=None):
        self.posts.append((url, json))
        return FakeResponse({"notice": self.notice})


class FakeService:
    backend_url = "http://backend/api"
    current_assessment_id = 7

    def __init__(self, notice):
        self.http_client = FakeHttp(notice)


def test_mcp_tools_append_the_notice_to_their_result():
    from mcp.types import TextContent

    modules = str(Path(__file__).resolve().parents[1] / "mcp" / "modules")
    if modules not in sys.path:
        sys.path.insert(0, modules)
    import mcp_handlers

    service = FakeService("example.org is outside this assessment's scope: ...")
    notice = asyncio.run(mcp_handlers._scope_notice(
        "scan", {"type": "nmap_quick", "target": "example.org"}, service))
    assert service.http_client.posts == [(
        "http://backend/api/assessments/7/scope-alerts/check", {"command": "nmap example.org"})]
    result = mcp_handlers._with_scope_notice([TextContent(type="text", text="80/tcp open")], notice)
    assert [c.text for c in result] == [
        "80/tcp open", "**AIDA scope:** example.org is outside this assessment's scope: ..."]

    asyncio.run(mcp_handlers._scope_notice(
        "http_request", {"url": "https://example.org/"}, service))
    assert service.http_client.posts[-1][1] == {"url": "https://example.org/", "tool": "http_request"}
    assert mcp_handlers._with_scope_notice(result[:1], None) == result[:1]


# --- the user: list, dismiss, add to scope -------------------------------------------------

def test_dismiss_and_add_to_scope(setup, db):
    user, assessment, key = setup
    log(key, "nmap 198.51.100.7")
    log(key, "nuclei -u https://shop.example.org -u https://api.shop.example.org")
    log(key, "masscan -p80 192.0.2.0/28")
    base = f"/api/assessments/{assessment.id}/scope-alerts"

    listed = request("GET", base, user=user).json()
    assert [a["host"] for a in listed] == ["192.0.2.0/28", "api.shop.example.org",
                                           "shop.example.org", "198.51.100.7"]
    by_host = {a["host"]: a["id"] for a in listed}

    r = request("POST", f"{base}/{by_host['198.51.100.7']}/dismiss", user=user)
    assert r.status_code == 200 and r.json() == {"resolved": [by_host["198.51.100.7"]]}

    # Adding shop.example.org also covers the open alert on its subdomain.
    r = request("POST", f"{base}/{by_host['shop.example.org']}/add-to-scope", user=user)
    assert r.status_code == 200, r.text
    assert sorted(r.json()["resolved"]) == sorted([by_host["shop.example.org"],
                                                   by_host["api.shop.example.org"]])
    assert r.json()["fields"] == {"target_domains": ["app.example.com", "shop.example.org"]}

    r = request("POST", f"{base}/{by_host['192.0.2.0/28']}/add-to-scope", user=user)
    assert r.json()["fields"] == {"ip_scopes": ["203.0.113.0/24", "192.0.2.0/28"]}

    db.expire_all()
    fresh = db.get(Assessment, assessment.id)
    assert fresh.target_domains == ["app.example.com", "shop.example.org"]
    assert fresh.ip_scopes == ["203.0.113.0/24", "192.0.2.0/28"]
    assert request("GET", base, user=user).json() == []
    statuses = {a["host"]: a["status"] for a in request("GET", f"{base}?status=all", user=user).json()}
    assert statuses == {"198.51.100.7": "dismissed", "shop.example.org": "added",
                        "api.shop.example.org": "added", "192.0.2.0/28": "added"}

    # Now in scope: no notice. Dismissed: still a notice, no new alert.
    assert "agent_notice" not in log(key, "nmap shop.example.org 192.0.2.5").json()
    assert "agent_notice" in log(key, "nmap 198.51.100.7").json()
    assert len(alerts(db, assessment)) == 4


def test_alerts_of_another_assessment_are_not_found(setup, make):
    user, assessment, key = setup
    log(key, "nmap 198.51.100.7")
    other = make.assessment()
    alert_id = request("GET", f"/api/assessments/{assessment.id}/scope-alerts", user=user).json()[0]["id"]
    r = request("POST", f"/api/assessments/{other.id}/scope-alerts/{alert_id}/dismiss", user=user)
    assert r.status_code == 404


# --- aida-hook ------------------------------------------------------------------------------

def _hook():
    loader = SourceFileLoader("aida_hook", str(HOOK))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("aida_hook", loader))
    loader.exec_module(module)
    return module


def test_hook_output_is_claude_code_additional_context():
    hook = _hook()
    answer = {"id": 3, "agent_notice": "198.51.100.7 is outside this assessment's scope."}
    assert hook.hook_output({"hook_event_name": "PostToolUseFailure"}, answer) == {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUseFailure",
            "additionalContext": "AIDA scope: 198.51.100.7 is outside this assessment's scope.",
        }
    }
    assert hook.hook_output({"hook_event_name": "PostToolUse"}, {"id": 3}) is None
    assert hook.hook_output({}, {"agent_notice": "x"})["hookSpecificOutput"]["hookEventName"] == "PostToolUse"


@pytest.mark.parametrize("answer,expected", [
    ({"id": 1, "agent_notice": "198.51.100.7 is outside this assessment's scope."},
     {"hookSpecificOutput": {"hookEventName": "PostToolUse",
                             "additionalContext": "AIDA scope: 198.51.100.7 is outside this assessment's scope."}}),
    ({"id": 1}, None),
])
def test_hook_prints_only_json_on_stdout(answer, expected):
    """The real script, against a stand-in backend: stdout is what Claude Code parses."""
    received = []

    class Backend(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps(answer).encode()
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Backend)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        payload = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "s1",
                   "tool_input": {"command": "nmap 198.51.100.7"},
                   "tool_response": {"stdout": "Host is up", "stderr": ""}}
        done = subprocess.run(
            [sys.executable, "-I", str(HOOK)], input=json.dumps(payload).encode(),
            capture_output=True, timeout=20,
            env={"AIDA_BACKEND_URL": f"http://127.0.0.1:{server.server_port}",
                 "AIDA_AGENT_KEY": "aida_sk_test", "PATH": "/usr/bin:/bin"},
        )
    finally:
        server.shutdown()
    assert done.returncode == 0, done.stderr
    assert received[0]["command"] == "nmap 198.51.100.7"
    if expected is None:
        assert done.stdout == b""
    else:
        assert json.loads(done.stdout) == expected

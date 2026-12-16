"""
tools/helper.py POST /launch: what the UI's "Launch agent" button can make
the host run, and who may ask (the Origin of the UI and the helper's token:
containers reach the helper through host.docker.internal). The terminal is
never opened: the launcher is replaced by a recorder.
"""
import http.server
import json
import shlex
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import helper  # noqa: E402

ORIGIN = "https://localhost:31337"
TOKEN = "t0ken" * 10


@pytest.fixture(autouse=True)
def helper_token(monkeypatch):
    monkeypatch.setattr(helper, "TOKEN", TOKEN)


@pytest.fixture
def launched(monkeypatch):
    """Commands the helper would have opened a terminal with."""
    commands = []

    def fake_run(argv, **kwargs):
        # macOS: osascript -e '... do script "<cmd>" ...'
        script = argv[2]
        cmd = script.split('do script "', 1)[1].rsplit('"', 1)[0]
        commands.append(cmd.replace('\\"', '"').replace("\\\\", "\\"))

        class Done:
            returncode, stderr = 0, ""
        return Done()

    def fake_popen(argv, **kwargs):
        commands.append(argv[-1].removesuffix("; exec bash"))

    monkeypatch.setattr(helper.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(helper.subprocess, "run", fake_run)
    monkeypatch.setattr(helper.subprocess, "Popen", fake_popen)
    return commands


@pytest.fixture
def url():
    server = http.server.HTTPServer(("127.0.0.1", 0), helper.HelperHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def post(url, body, origin=ORIGIN, token=TOKEN, path="/launch"):
    headers = {"Content-Type": "application/json"}
    if origin:
        headers["Origin"] = origin
    if token is not None:
        headers["X-AIDA-Helper-Token"] = token
    req = urllib.request.Request(f"{url}{path}", data=json.dumps(body).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_agent_mode_runs_aida_run(url, launched):
    status, body = post(url, {"assessment_name": "Target Corp", "mode": "agent"})
    assert status == 200 and body["mode"] == "agent"
    [cmd] = launched
    cd, run = cmd.split(" && ")
    assert shlex.split(cd) == ["cd", str(helper.AIDA_ROOT)]
    assert shlex.split(run) == [str(helper.AIDA_ROOT / "aida"), "run", "Target Corp"]


def test_agent_mode_continues_a_given_session(url, launched):
    sid = "3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f"
    status, _ = post(url, {"assessment_name": "Target Corp", "mode": "agent", "session_id": sid})
    assert status == 200
    assert shlex.split(launched[0].split(" && ")[1])[1:] == ["run", "Target Corp", "--session", sid]


@pytest.mark.parametrize("body", [
    {"mode": "agent", "session_id": "x; id"},
    {"mode": "agent", "session_id": "--new"},
    {"mode": "agent", "session_id": "a" * 65},
    {"mode": "agent", "session_id": 7},
    {"mode": "cli", "session_id": "abc"},
])
def test_bad_session_ids_are_refused(url, launched, body):
    assert post(url, {"assessment_name": "target", **body})[0] == 400
    assert launched == []


def test_default_mode_runs_the_host_cli(url, launched):
    assert post(url, {"assessment_name": "target"})[0] == 200
    assert shlex.split(launched[0].split(" && ")[1])[1:] == ["--assessment", "target"]


@pytest.mark.parametrize("name", [
    "x; rm -rf ~", "$(id)", "`id`", "a'b", 'a"b', "line\nbreak", "trailing\n", "", "a" * 129, 42,
])
def test_unsafe_names_are_refused(url, launched, name):
    status, _ = post(url, {"assessment_name": name, "mode": "agent"})
    assert status == 400
    assert launched == []


@pytest.mark.parametrize("mode", ["shell", "agent; id", None, ["agent"]])
def test_unknown_modes_are_refused(url, launched, mode):
    assert post(url, {"assessment_name": "target", "mode": mode})[0] == 400
    assert launched == []


def status_cors(url, origin):
    req = urllib.request.Request(f"{url}/status", headers={"Origin": origin})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.headers.get("Access-Control-Allow-Origin")


def test_status_is_readable_by_the_ui_only(url):
    # The UI checks /status to choose between "Open in terminal" and
    # showing the command; the browser needs the CORS header to read it.
    assert status_cors(url, ORIGIN) == ORIGIN
    assert status_cors(url, "https://evil.example") is None


@pytest.mark.parametrize("origin", [None, "https://evil.example", "https://localhost:31337.evil.example"])
def test_other_origins_are_refused(url, launched, origin):
    assert post(url, {"assessment_name": "target", "mode": "agent"}, origin=origin)[0] == 403
    assert launched == []


@pytest.mark.parametrize("token", [None, "", "wrong", TOKEN[:-1], TOKEN + "x"])
@pytest.mark.parametrize("path", ["/launch", "/open"])
def test_the_token_is_required(url, launched, token, path):
    """A container can send the UI's Origin: it doesn't have the token."""
    status, body = post(url, {"assessment_name": "target", "mode": "agent", "path": str(helper.AIDA_ROOT)},
                        token=token, path=path)
    assert status == 403 and "token" in body["error"]
    assert launched == []


def test_without_a_configured_token_nothing_runs(url, launched, monkeypatch):
    monkeypatch.setattr(helper, "TOKEN", "")
    status, body = post(url, {"assessment_name": "target", "mode": "agent"}, token="")
    assert status == 503 and "aida start" in body["error"]
    assert launched == []


def test_preflight_allows_the_token_header(url):
    req = urllib.request.Request(f"{url}/launch", method="OPTIONS", headers={
        "Origin": ORIGIN, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type,x-aida-helper-token"})
    with urllib.request.urlopen(req, timeout=5) as r:
        assert "X-AIDA-Helper-Token" in r.headers.get("Access-Control-Allow-Headers")


def test_the_token_is_read_from_backend_env(tmp_path, monkeypatch):
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / ".env").write_text("A=1\nAIDA_HELPER_TOKEN=" + "k" * 64 + "\n")
    monkeypatch.setattr(helper, "AIDA_ROOT", tmp_path)
    monkeypatch.delenv("AIDA_HELPER_TOKEN", raising=False)
    assert helper.load_token() == "k" * 64
    (tmp_path / "backend" / ".env").write_text("AIDA_HELPER_TOKEN=short\n")
    assert helper.load_token() == ""
    monkeypatch.setenv("AIDA_HELPER_TOKEN", "e" * 40)
    assert helper.load_token() == "e" * 40

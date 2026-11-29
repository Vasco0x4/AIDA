"""aida-hook: the command-log body, and it never fails the agent."""
import importlib.machinery
import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / "aida-hook"


@pytest.fixture(scope="module")
def hook():
    loader = importlib.machinery.SourceFileLoader("aida_hook", str(HOOK))
    spec = importlib.util.spec_from_loader("aida_hook", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def payload(**extra):
    base = {"session_id": "s-1", "hook_event_name": "PostToolUse", "tool_name": "Bash",
            "tool_input": {"command": "id", "description": "who"}, "tool_use_id": "toolu_1",
            "tool_response": {"stdout": "uid=1000(aida)", "stderr": "", "interrupted": False},
            "duration_ms": 12}
    base.update(extra)
    return base


def test_success(hook):
    body = hook.build(payload(), {"AIDA_SESSION_MODE": "web"})
    assert body == {"session_id": "s-1", "mode": "web", "command": "id", "stdout": "uid=1000(aida)",
                    "stderr": "", "interrupted": False, "success": True, "tool_use_id": "toolu_1",
                    "duration_ms": 12, "background": False, "agent_id": None, "agent_type": None}


def test_a_workers_command_names_the_worker(hook):
    body = hook.build(payload(agent_id="aaa15d1987b6255ed", agent_type="aida-worker"), {})
    assert body["agent_id"] == "aaa15d1987b6255ed" and body["agent_type"] == "aida-worker"
    assert hook.build(payload(agent_id=5), {})["agent_id"] is None


def test_failure_and_terminal_mode(hook):
    body = hook.build(payload(hook_event_name="PostToolUseFailure", tool_response=None,
                              error="Exit code 1\nnope"), {})
    assert body["mode"] == "terminal"
    assert body["success"] is False
    assert body["stderr"] == "Exit code 1\nnope"


def test_other_tools_and_truncation(hook):
    assert hook.build(payload(tool_name="Read"), {}) is None
    big = "z" * (hook.MAX_OUTPUT + 100)
    body = hook.build(payload(tool_response={"stdout": big, "stderr": "", "interrupted": True}), {})
    assert body["stdout"].endswith("[truncated by aida-hook]")
    assert body["interrupted"] is True and body["success"] is False


def test_never_fails(hook, monkeypatch, capsys):
    monkeypatch.setenv("AIDA_BACKEND_URL", "http://127.0.0.1:9")  # nothing listens there
    monkeypatch.setenv("AIDA_AGENT_KEY", "aida_sk_test")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload()).encode())))
    assert hook.main() == 0
    assert "aida-hook:" in capsys.readouterr().err
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"not json")))
    assert hook.main() == 0

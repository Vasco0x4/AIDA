"""Which tools a web session may use without asking the backend."""
import os

import pytest

from aida_agentd.policy import decide


@pytest.fixture
def dirs(tmp_path):
    workspace = tmp_path / "workspace" / "Client"
    aida = tmp_path / "home" / ".aida"
    outside = tmp_path / "outside"
    for d in (workspace, aida, outside):
        d.mkdir(parents=True)
    return str(workspace), str(aida), str(outside)


@pytest.mark.parametrize("tool", ["Read", "Glob", "Grep", "Task", "Agent", "TodoWrite", "ToolSearch",
                                  "WebFetch", "mcp__aida-mcp__execute", "mcp__aida-mcp__add_card",
                                  "ReadMcpResourceTool"])
def test_allowed_tools(dirs, tool):
    assert decide(tool, {}, dirs[0], dirs[1]).allow


@pytest.mark.parametrize("tool", ["WebSearch", "mcp__other__tool", "Monitor", "CronCreate",
                                  "SomethingNew", "AskUserQuestion"])
def test_refused_tools(dirs, tool):
    decision = decide(tool, {}, dirs[0], dirs[1])
    assert not decision.allow
    assert decision.message.startswith("AIDA:")


@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit"])
def test_edits_inside_the_workspace_and_aida_dir(dirs, tool):
    workspace, aida, _ = dirs
    assert decide(tool, {"file_path": os.path.join(workspace, "notes", "a.md")}, workspace, aida).allow
    assert decide(tool, {"file_path": os.path.join(aida, "system-prompt.md")}, workspace, aida).allow
    # Relative paths are relative to the workspace.
    assert decide(tool, {"file_path": "loot/creds.txt"}, workspace, aida).allow


@pytest.mark.parametrize("path", ["/etc/passwd", "/tmp/x", "{ws}/../escape.txt", "{ws}2/near-miss",
                                  "../outside/x"])
def test_edits_elsewhere_are_refused(dirs, path):
    workspace, aida, _ = dirs
    target = path.format(ws=workspace)
    decision = decide("Write", {"file_path": target}, workspace, aida)
    assert not decision.allow
    assert "only allowed under" in decision.message


def test_symlinks_out_of_the_workspace_are_refused(dirs):
    workspace, aida, outside = dirs
    os.symlink(outside, os.path.join(workspace, "link"))
    assert not decide("Edit", {"file_path": os.path.join(workspace, "link", "x")}, workspace, aida).allow


def test_notebook_edit_and_missing_path(dirs):
    workspace, aida, _ = dirs
    assert decide("NotebookEdit", {"notebook_path": os.path.join(workspace, "n.ipynb")}, workspace, aida).allow
    assert not decide("Write", {}, workspace, aida).allow

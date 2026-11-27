"""SDK messages -> channel events (contract, 4.2)."""
from claude_agent_sdk import (
    AssistantMessage, ResultMessage, SystemMessage, TextBlock, ThinkingBlock, ToolResultBlock,
    ToolUseBlock, UserMessage,
)

from aida_agentd.translate import (
    INPUT_STRING_LIMIT, TOOL_RESULT_LIMIT, iter_texts, mentions_budget, translate,
)


def test_assistant_message():
    msg = AssistantMessage(
        content=[TextBlock("Scanning."), ThinkingBlock("hmm", "sig"),
                 ToolUseBlock("toolu_1", "Bash", {"command": "nmap -sV 10.0.0.1"})],
        model="claude-sonnet-5-5", parent_tool_use_id="toolu_task", message_id="msg_1")
    [(kind, data)] = translate(msg)
    assert kind == "message.assistant"
    assert data == {
        "message_id": "msg_1", "model": "claude-sonnet-5-5", "parent_tool_use_id": "toolu_task",
        "blocks": [{"type": "text", "text": "Scanning."}, {"type": "thinking", "text": "hmm"},
                   {"type": "tool_use", "tool_use_id": "toolu_1", "name": "Bash",
                    "input": {"command": "nmap -sV 10.0.0.1"}}],
    }


def test_assistant_error_and_big_tool_input():
    big = "A" * (INPUT_STRING_LIMIT + 10)
    msg = AssistantMessage(content=[ToolUseBlock("toolu_2", "Write", {"file_path": "/w/x", "content": big})],
                           model="m", error="rate_limit")
    [(_, data)] = translate(msg)
    assert data["error"] == "rate_limit"
    block = data["blocks"][0]
    assert block["truncated"] is True
    assert len(block["input"]["content"]) == INPUT_STRING_LIMIT
    assert block["input"]["file_path"] == "/w/x"


def test_user_text_and_tool_results():
    assert translate(UserMessage(content="hello")) == [("message.user", {"text": "hello"})]
    big = "x" * (TOOL_RESULT_LIMIT + 1)
    msg = UserMessage(content=[
        ToolResultBlock("toolu_1", content=big, is_error=False),
        ToolResultBlock("toolu_2", content=[{"type": "text", "text": "line"}, {"type": "image", "source": {}}],
                        is_error=True),
    ], parent_tool_use_id="toolu_task")
    events = translate(msg)
    assert [k for k, _ in events] == ["message.tool_result", "message.tool_result"]
    first, second = events[0][1], events[1][1]
    assert first["truncated"] is True and len(first["content"]) == TOOL_RESULT_LIMIT
    assert first["parent_tool_use_id"] == "toolu_task"
    assert second == {"tool_use_id": "toolu_2", "is_error": True, "content": "line\n[image omitted]",
                      "parent_tool_use_id": "toolu_task"}


def test_result_and_budget_detection():
    msg = ResultMessage(subtype="success", duration_ms=10, duration_api_ms=5, is_error=True,
                        num_turns=2, session_id="s-1", total_cost_usd=0.5, usage={"input_tokens": 3},
                        result="API Error: Request rejected (429) · AIDA budget reached: $1.04 spent",
                        api_error_status=429, terminal_reason="api_error")
    [(kind, data)] = translate(msg)
    assert kind == "result"
    assert data["session_id"] == "s-1" and data["num_turns"] == 2 and data["total_cost_usd"] == 0.5
    assert data["api_error_status"] == 429 and data["usage"] == {"input_tokens": 3}
    assert "result" in data  # kept for errors
    assert any(mentions_budget(t) for t in iter_texts(msg))
    ok = ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                       session_id="s", result="done")
    assert "result" not in translate(ok)[0][1]
    assert not any(mentions_budget(t) for t in iter_texts(ok))


def test_system_messages():
    [(kind, data)] = translate(SystemMessage("init", {"model": "m", "tools": ["Bash"]}))
    assert kind == "message.system" and data == {"subtype": "init", "data": {"model": "m", "tools": ["Bash"]}}
    assert translate(SystemMessage("ui_invalidate", {"event": "ui.render"})) == []

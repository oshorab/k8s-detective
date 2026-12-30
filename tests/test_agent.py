from __future__ import annotations

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from detective import agent
from detective.config import Limits


def result(**overrides) -> ResultMessage:
    fields = {
        "subtype": "success",
        "duration_ms": 1,
        "duration_api_ms": 1,
        "is_error": False,
        "num_turns": 3,
        "session_id": "s",
        "total_cost_usd": 0.01,
    }
    return ResultMessage(**(fields | overrides))


def test_agent_gets_only_the_read_only_tools_and_hard_limits(monkeypatch):
    monkeypatch.setattr("detective.config.TARGET", "local")  # so no AWS tools
    options = agent.build_options("some-model", Limits(max_turns=7, max_budget_usd=0.2), "/tmp")
    assert options.tools == []
    assert options.allowed_tools == [
        "mcp__k8s__k8s_get",
        "mcp__k8s__k8s_describe",
        "mcp__k8s__k8s_logs",
        "mcp__k8s__k8s_events",
        "mcp__k8s__dns_lookup",
        "mcp__k8s__dns_config",
    ]
    assert options.permission_mode == "dontAsk"
    assert options.strict_mcp_config and options.setting_sources == []
    assert (options.max_turns, options.max_budget_usd) == (7, 0.2)


def test_prompt_does_not_give_away_answers():
    # The agent sees the category list in the schema, but no per-scenario hints.
    for hint in ("selector", "probe", "environment variable", "checkout"):
        assert hint not in agent.SYSTEM_PROMPT.lower()


def test_parse_result_accepts_a_valid_diagnosis(make_diagnosis):
    expected = make_diagnosis("selector_mismatch", "Service", "checkout")
    parsed = agent.parse_result(result(structured_output=expected.model_dump(mode="json")))
    assert parsed == expected


@pytest.mark.parametrize(
    "bad",
    [
        result(subtype="error_max_turns", is_error=True),
        result(structured_output=None),
        result(structured_output={"category": "made_up"}),
    ],
)
def test_parse_result_rejects_anything_else(bad):
    with pytest.raises(agent.InvestigationError):
        agent.parse_result(bad)


def test_every_tool_call_and_result_becomes_an_event():
    call = AssistantMessage(
        content=[ToolUseBlock(id="1", name="mcp__k8s__k8s_get", input={"kind": "pods"})], model="m"
    )
    reply = UserMessage(
        content=[ToolResultBlock(tool_use_id="1", content=[{"type": "text", "text": "out"}])]
    )
    events = agent._events(call) + agent._events(reply)
    assert [event.type for event in events] == ["tool_call", "tool_result"]
    assert events[0].data["tool"] == "k8s_get"
    assert events[1].data == {"id": "1", "is_error": False, "output": "out"}

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Interrupt

from common.contracts import PlanRef


PLAN_REF = PlanRef("weekly-report", 2)


def _response_for(state):
    from harness.results import to_outgoing_response

    return to_outgoing_response(
        request_id="request-001",
        plan_ref=PLAN_REF,
        run_id="run-001",
        state=state,
    )


@pytest.mark.parametrize(
    ("content", "expected_reply"),
    [
        pytest.param("周报正文\n", "周报正文\n", id="plain-text"),
        pytest.param(
            [
                {"type": "text", "text": "本周交付\n"},
                {"type": "reasoning", "reasoning": "内部上下文"},
                {"type": "text", "text": "完成周报"},
            ],
            "本周交付\n完成周报",
            id="text-blocks",
        ),
    ],
)
def test_maps_final_text_from_strings_and_text_blocks(content, expected_reply):
    response = _response_for({
        "messages": [
            HumanMessage(content="请写周报"),
            AIMessage(content="未完成草稿"),
            AIMessage(content=content),
        ],
    })

    assert response.execution_status == "completed"
    assert response.reply == expected_reply
    assert response.execution_reason is None
    assert (response.request_id, response.planning, response.run_id) == ("request-001", PLAN_REF, "run-001")


def test_interrupt_takes_precedence_over_partial_output():
    response = _response_for({
        "messages": [AIMessage(content="未完成草稿")],
        "__interrupt__": (Interrupt(value={"action_requests": [{"name": "send_report"}]}),),
    })

    assert response.execution_status == "waiting"
    assert response.reply is None
    assert "审批" in response.execution_reason
    assert (response.request_id, response.planning, response.run_id) == ("request-001", PLAN_REF, "run-001")


def test_empty_interrupt_list_allows_completed_response():
    response = _response_for({
        "messages": [AIMessage(content="周报正文")],
        "__interrupt__": [],
    })

    assert response.execution_status == "completed"
    assert response.reply == "周报正文"


@pytest.mark.parametrize(
    "state",
    [
        pytest.param({}, id="missing-messages"),
        pytest.param({"messages": []}, id="empty-messages"),
        pytest.param({"messages": [AIMessage(content=" \n")]}, id="blank-final-message"),
        pytest.param(
            {"messages": [AIMessage(content=[{"type": "reasoning", "reasoning": "内部上下文"}])]},
            id="no-visible-text",
        ),
        pytest.param(
            {"messages": [AIMessage(content="早期草稿"), ToolMessage(content="工具结果", tool_call_id="tool-1")]},
            id="terminal-tool-message",
        ),
        pytest.param(
            {
                "messages": [
                    AIMessage(
                        content="草稿",
                        tool_calls=[{"name": "read_report", "args": {}, "id": "tool-1"}],
                    ),
                ],
            },
            id="pending-tool-call",
        ),
        pytest.param(
            {
                "messages": [
                    AIMessage(
                        content="草稿",
                        invalid_tool_calls=[{"name": "read_report", "args": "{", "id": "tool-1", "error": "无效参数"}],
                    ),
                ],
            },
            id="invalid-tool-call",
        ),
    ],
)
def test_rejects_missing_or_unfinished_final_message(state):
    response = _response_for(state)

    assert response.execution_status == "failed"
    assert response.reply is None
    assert response.execution_reason
    assert (response.request_id, response.planning, response.run_id) == ("request-001", PLAN_REF, "run-001")

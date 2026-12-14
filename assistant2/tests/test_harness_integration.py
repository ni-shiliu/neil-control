from datetime import UTC, datetime

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Interrupt

from agents.environment import ShellAccess
from common.contracts import OutgoingResponse, PlanRef, WorkOrder
from fake_model import tool_call
from harness.app import configure_harness_entry
from perception.inputs import CliPayload, IncomingRequest


@pytest.fixture
def make_execution_request():
    def make_request(agent_ref):
        plan_ref = PlanRef("weekly-report", 2)
        return IncomingRequest(
            source="cli",
            principal_id="local:42",
            request_id="request-001",
            received_at=datetime(2026, 12, 12, tzinfo=UTC),
            payload=CliPayload("写本周周报"),
            agent_ref=agent_ref,
            planning=plan_ref,
            work_order=WorkOrder(
                principal_id="local:42",
                plan_ref=plan_ref,
                run_id="run-001",
                agent_ref=agent_ref,
                objective="写本周周报",
                constraints=(),
                inputs=(("工作记录", "/skills/harness-test/records.md"),),
                plan="整理记录、起草、核对",
                acceptance_criteria=("列出本周交付",),
            ),
        )

    return make_request


def test_one_work_order_drives_multiple_model_turns_in_the_same_run(prepared_deep_agent, make_execution_request):
    prepared = prepared_deep_agent([
        tool_call("read_file", {"file_path": "/skills/harness-test/records.md"}, "read-records"),
        AIMessage(content="本周完成编排验收。"),
    ])
    request = make_execution_request(prepared.ref)
    receive = configure_harness_entry(get_built_agent={prepared.ref: prepared.graph}.__getitem__)

    response = receive(request)

    (graph_input, config, _), = prepared.calls
    message, = graph_input["messages"]
    assert isinstance(message, HumanMessage)
    assert request.work_order.plan in message.text
    assert config["configurable"]["thread_id"] == request.work_order.run_id
    _, second_turn = prepared.model.model_inputs
    observation, = [message for message in second_turn if isinstance(message, ToolMessage)]
    assert observation.tool_call_id == "read-records"
    assert "编排验收已完成" in observation.text
    assert "read_file" in prepared.model.bound_tools
    assert "task" not in prepared.model.bound_tools
    assert response == OutgoingResponse(
        request_id=request.request_id,
        planning=request.planning,
        run_id=request.work_order.run_id,
        execution_status="completed",
        reply="本周完成编排验收。",
    )


def test_real_deep_agent_pauses_before_tool_execution(prepared_deep_agent, make_execution_request, monkeypatch):
    from deepagents.backends.local_shell import LocalShellBackend

    def unexpected_execute(*args, **kwargs):
        pytest.fail("等待审批时不应执行工具。")

    monkeypatch.setattr(LocalShellBackend, "execute", unexpected_execute)
    prepared = prepared_deep_agent(
        [tool_call("execute", {"command": "echo wait-for-approval"}, "approval-call")],
        shell_access=ShellAccess.CONFIRM,
    )
    request = make_execution_request(prepared.ref)
    receive = configure_harness_entry(get_built_agent={prepared.ref: prepared.graph}.__getitem__)

    response = receive(request)

    (_, _, state), = prepared.calls
    interrupt, = state["__interrupt__"]
    assert isinstance(interrupt, Interrupt)
    assert interrupt.value["action_requests"][0]["name"] == "execute"
    assert "execute" in prepared.model.bound_tools
    assert "task" not in prepared.model.bound_tools
    assert response.execution_status == "waiting"
    assert response.reply is None
    assert (response.request_id, response.planning, response.run_id) == (
        request.request_id, request.planning, request.work_order.run_id,
    )

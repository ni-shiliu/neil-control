from dataclasses import replace
from datetime import UTC, datetime

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from langgraph.errors import GraphRecursionError

from common.contracts import AgentRef, PlanRef, WorkOrder
from harness.context import prepare_run
from perception.inputs import CliPayload, IncomingRequest


@pytest.fixture
def execution_request():
    agent_ref = AgentRef("cli-assistant", "v2")
    plan_ref = PlanRef("weekly-report", 2)
    return IncomingRequest(
        source="cli",
        principal_id="local:42",
        request_id="request-001",
        received_at=datetime(2026, 12, 12, tzinfo=UTC),
        payload=CliPayload("写周报"),
        agent_ref=agent_ref,
        planning=plan_ref,
        work_order=WorkOrder(
            principal_id="local:42",
            plan_ref=plan_ref,
            run_id="run-001",
            agent_ref=agent_ref,
            objective="撰写周报",
            constraints=(),
            inputs=(("记录", "完成编排验收"),),
            plan="整理记录、起草、核对",
            acceptance_criteria=("列出本周交付",),
        ),
    )


def _assert_run_binding(response, request):
    assert response.request_id == request.request_id
    assert response.planning == request.planning
    assert response.run_id == request.work_order.run_id


def test_invokes_the_registered_instance_once_per_work_order(execution_request):
    from harness.app import configure_harness_entry

    refs = []
    calls = []

    def invoke(graph_input, config):
        calls.append((graph_input, config["configurable"]["thread_id"]))
        return {"messages": [AIMessage(content="本周完成编排验收。")]}

    registered_agent = RunnableLambda(invoke)

    def get_built_agent(ref):
        refs.append(ref)
        return registered_agent

    receive = configure_harness_entry(get_built_agent=get_built_agent)
    _, message = prepare_run(execution_request)

    response = receive(execution_request)

    assert refs == [AgentRef("cli-assistant", "v2")]
    assert calls == [({"messages": [message]}, "run-001")]
    assert response.execution_status == "completed"
    assert response.reply == "本周完成编排验收。"
    _assert_run_binding(response, execution_request)


def test_invalid_request_does_not_lookup_or_invoke_agent(execution_request):
    from harness.app import configure_harness_entry

    def unexpected_call(_):
        pytest.fail("请求校验失败后仍尝试查找或运行 Agent。")

    receive = configure_harness_entry(get_built_agent=unexpected_call)

    with pytest.raises(ValueError):
        receive(replace(execution_request, work_order=None))


def test_missing_agent_returns_failed_before_invoke(execution_request):
    from harness.app import configure_harness_entry

    refs = []

    def get_built_agent(ref):
        refs.append(ref)
        raise LookupError("实例未就绪的内部详情")

    response = configure_harness_entry(get_built_agent=get_built_agent)(execution_request)

    assert refs == [execution_request.agent_ref]
    assert response.execution_status == "failed"
    assert response.reply is None
    assert "未就绪" in response.execution_reason
    assert "内部详情" not in response.execution_reason
    _assert_run_binding(response, execution_request)


def test_graph_step_limit_returns_failed_with_original_binding(execution_request):
    from harness.app import configure_harness_entry

    calls = []

    def invoke(graph_input):
        calls.append(graph_input)
        raise GraphRecursionError("步数上限内部详情")

    registered_agent = RunnableLambda(invoke)
    response = configure_harness_entry(get_built_agent=lambda _: registered_agent)(execution_request)

    assert len(calls) == 1
    assert response.execution_status == "failed"
    assert response.reply is None
    assert "步数上限" in response.execution_reason
    assert "内部详情" not in response.execution_reason
    _assert_run_binding(response, execution_request)


def test_unclassified_invoke_error_propagates_without_retry(execution_request):
    from harness.app import configure_harness_entry

    calls = []
    error = RuntimeError("工具执行异常")

    def invoke(graph_input):
        calls.append(graph_input)
        raise error

    registered_agent = RunnableLambda(invoke)
    receive = configure_harness_entry(get_built_agent=lambda _: registered_agent)

    with pytest.raises(RuntimeError) as caught:
        receive(execution_request)

    assert caught.value is error
    assert len(calls) == 1


def test_keyboard_interrupt_propagates(execution_request):
    from harness.app import configure_harness_entry

    calls = []

    def invoke(graph_input):
        calls.append(graph_input)
        raise KeyboardInterrupt

    registered_agent = RunnableLambda(invoke)
    receive = configure_harness_entry(get_built_agent=lambda _: registered_agent)

    with pytest.raises(KeyboardInterrupt):
        receive(execution_request)

    assert len(calls) == 1

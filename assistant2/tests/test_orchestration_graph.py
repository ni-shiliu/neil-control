from dataclasses import replace
from datetime import UTC, datetime
import json

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from common.contracts import AgentRef, OutgoingResponse, PlanRef
from orchestration.contracts import RunResult
from perception.inputs import CliPayload, IncomingRequest
from task_plan.contracts import InputRef, PlanNode, StepOutput, Task, TaskPlan


@pytest.fixture
def graph_input():
    started_at = datetime(2026, 12, 11, tzinfo=UTC)
    agent = AgentRef("cli-assistant", "v1")
    ref = PlanRef("weekly-report", 2)
    request = IncomingRequest(
        source="cli", principal_id="local:42", request_id="request-001",
        received_at=started_at, payload=CliPayload("周一完成发布，请写本周周报。"),
        agent_ref=agent, planning=ref,
    )
    task = Task(
        task_id=ref.task_id, principal_id=request.principal_id, source=request.source,
        request_id=request.request_id, received_at=started_at, agent_ref=agent,
        objective="完成周报", constraints=("只依据已提供的记录",), current_plan_version=3,
    )
    nodes = (
        PlanNode(node_id="collect", objective="整理记录", inputs=(InputRef(kind="request", ref="text"),),
                 output=StepOutput(kind="text", description="记录"), acceptance_criteria=("保留来源",)),
        PlanNode(node_id="draft", objective="起草周报", depends_on=("collect",),
                 inputs=(InputRef(kind="node_output", ref="collect"),),
                 output=StepOutput(kind="text", description="草稿"), acceptance_criteria=("覆盖要点",)),
        PlanNode(node_id="review", objective="核对周报", depends_on=("draft",),
                 inputs=(InputRef(kind="node_output", ref="draft"),),
                 output=StepOutput(kind="text", description="正文"), acceptance_criteria=("核对出处",)),
    )
    plan = TaskPlan(ref=ref, created_at=started_at, nodes=nodes, acceptance_criteria=("标明资料缺口",))
    return {"request": request, "task": task, "plan": plan}


def test_graph_dispatches_three_step_plan_as_one_work_order(graph_input):
    from orchestration.graph import build_execution_graph

    received = []

    def receive_harness(request):
        received.append(request)
        return OutgoingResponse(
            request_id=request.request_id, planning=request.planning, run_id=request.work_order.run_id,
            execution_status="completed", reply="周一完成发布。",
        )

    result = build_execution_graph(receive_harness=receive_harness).compile().invoke(graph_input)

    request, = received
    order = request.work_order
    assert replace(request, work_order=None) == graph_input["request"]
    assert graph_input["request"].work_order is None
    assert order.agent_ref == AgentRef("cli-assistant", "v1")
    assert order.plan_ref == PlanRef("weekly-report", 2)
    assert order.objective == "完成周报"
    assert order.constraints == ("只依据已提供的记录",)
    assert order.inputs == (("用户原始请求", "周一完成发布，请写本周周报。"),)
    assert order.acceptance_criteria == ("标明资料缺口",)
    steps = json.loads(order.plan)["nodes"]
    assert [(step["node_id"], step["depends_on"]) for step in steps] == [
        ("collect", []), ("draft", ["collect"]), ("review", ["draft"]),
    ]
    assert steps[2]["inputs"] == [{"kind": "node_output", "ref": "draft"}]
    assert result == {
        "plan_ref": order.plan_ref,
        "run_id": order.run_id,
        "status": "completed",
        "reason": "自由文本验收条件尚未独立核验。",
        "reply": "周一完成发布。",
    }
    assert order.run_id


def test_single_step_uses_the_same_graph_and_checks_in_before_dispatch(graph_input):
    from orchestration.graph import build_execution_graph

    plan = graph_input["plan"]
    graph_input["plan"] = plan.model_copy(update={"nodes": plan.nodes[:1]})
    config = {"configurable": {"thread_id": "weekly-report-execution"}}
    received = []

    def receive_harness(request):
        order = request.work_order
        checkpoint = graph.get_state(config)
        assert checkpoint.values["run_id"] == order.run_id
        assert checkpoint.values["work_order"]["run_id"] == order.run_id
        assert order.inputs == (("用户原始请求", "周一完成发布，请写本周周报。"),)
        received.append(order)
        return OutgoingResponse(
            request_id=request.request_id, planning=request.planning, run_id=order.run_id,
            execution_status="completed", reply="工作记录已整理。",
        )

    serde = JsonPlusSerializer(allowed_msgpack_modules=[
        (record.__module__, record.__name__)
        for record in (IncomingRequest, CliPayload, AgentRef, PlanRef, Task, TaskPlan, RunResult)
    ])
    graph = build_execution_graph(receive_harness=receive_harness).compile(checkpointer=InMemorySaver(serde=serde))

    result = graph.invoke(graph_input, config, durability="sync")

    order, = received
    assert len(json.loads(order.plan)["nodes"]) == 1
    assert result["reply"] == "工作记录已整理。"


@pytest.mark.parametrize(("reported", "output", "reason", "expected", "expected_reason"), [
    ("waiting", "部分正文", "需要确认记录", "waiting", "需要确认记录"),
    ("failed", "部分正文", "执行端已结束", "failed", "执行端已结束"),
    ("completed", " \n", None, "failed", "执行结果缺少有效正文。"),
    ("completed", None, None, "failed", "执行结果缺少有效正文。"),
])
def test_graph_maps_waiting_and_invalid_run_results(
    graph_input, reported, output, reason, expected, expected_reason,
):
    from orchestration.graph import build_execution_graph

    calls = []

    def receive_harness(request):
        order = request.work_order
        calls.append(order)
        return OutgoingResponse(
            request_id=request.request_id, planning=request.planning, run_id=order.run_id,
            execution_status=reported, reply=output, execution_reason=reason,
        )

    result = build_execution_graph(receive_harness=receive_harness).compile().invoke(graph_input)

    order, = calls
    assert result["plan_ref"] == order.plan_ref
    assert result["run_id"] == order.run_id
    assert result["status"] == expected
    assert result["reason"] == expected_reason
    assert result["reply"] is None


@pytest.mark.parametrize(("changes", "expected_reason"), [
    pytest.param({"request_id": "another-request"}, "执行结果的请求标识不匹配。", id="request-id"),
    pytest.param({"planning": PlanRef("weekly-report", 3)}, "执行结果的计划引用不匹配。", id="plan-ref"),
    pytest.param({"run_id": "another-run"}, "执行结果的 Run 标识不匹配。", id="run-id"),
    pytest.param({"run_id": None}, "执行结果的 Run 标识不匹配。", id="missing-run-id"),
    pytest.param({"execution_status": None}, "执行结果缺少有效状态。", id="missing-status"),
    pytest.param({"execution_status": "running"}, "执行结果缺少有效状态。", id="unknown-status"),
])
def test_graph_rejects_harness_response_with_invalid_binding_or_status(graph_input, changes, expected_reason):
    from orchestration.graph import build_execution_graph

    dispatched = []

    def receive_harness(request):
        dispatched.append(request.work_order)
        response = OutgoingResponse(
            request_id=request.request_id, planning=request.planning, run_id=request.work_order.run_id,
            execution_status="completed", reply="正文", execution_reason="执行端返回的原因",
        )
        return replace(response, **changes)

    result = build_execution_graph(receive_harness=receive_harness).compile().invoke(graph_input)

    order, = dispatched
    assert result["run_id"] == order.run_id
    assert result["plan_ref"] == order.plan_ref
    assert result["status"] == "failed"
    assert result["reason"] == expected_reason
    assert result["reply"] is None


def test_graph_waits_for_a_required_source_before_dispatch(graph_input):
    from orchestration.graph import build_execution_graph

    plan = graph_input["plan"]
    collect, *later = plan.nodes
    collect = collect.model_copy(update={"inputs": (*collect.inputs, InputRef(kind="source", ref="journal"))})
    graph_input["plan"] = plan.model_copy(update={"nodes": (collect, *later)})

    def unexpected_dispatch(_):
        pytest.fail("缺少资料源时不应派发工作单")

    result = build_execution_graph(receive_harness=unexpected_dispatch).compile().invoke(graph_input)

    assert result == {
        "plan_ref": plan.ref,
        "run_id": None,
        "status": "waiting",
        "reason": "缺少计划所需的资料源。",
        "reply": None,
    }

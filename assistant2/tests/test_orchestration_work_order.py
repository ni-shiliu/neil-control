from dataclasses import replace
from datetime import UTC, datetime
import json

import pytest

from common.contracts import AgentRef, PlanRef
from perception.inputs import CliPayload, IncomingRequest
from task_plan.contracts import PlanNode, StepOutput, Task, TaskPlan


@pytest.fixture
def published_request():
    received_at = datetime(2026, 12, 11, tzinfo=UTC)
    agent_ref = AgentRef("cli-assistant", "v1")
    ref = PlanRef("weekly-report", 2)
    request = IncomingRequest(
        source="cli", principal_id="local:42", request_id="request-001",
        received_at=received_at, payload=CliPayload("周一完成计划发布，请写周报。"),
        agent_ref=agent_ref, planning=ref,
    )
    task = Task(
        task_id=ref.task_id, principal_id=request.principal_id, source=request.source,
        request_id=request.request_id, received_at=received_at, agent_ref=agent_ref,
        objective="完成本周周报", constraints=("只依据已提供的记录",), current_plan_version=3,
    )
    plan = TaskPlan(
        ref=ref, created_at=received_at, acceptance_criteria=("标明缺失资料",),
        nodes=(
            PlanNode(node_id="collect", objective="整理记录", output=StepOutput(kind="text", description="工作要点"),
                     acceptance_criteria=("保留来源",)),
            PlanNode(node_id="draft", objective="起草周报", depends_on=("collect",),
                     output=StepOutput(kind="text", description="周报草稿"), acceptance_criteria=("覆盖工作要点",)),
            PlanNode(node_id="review", objective="核对周报", depends_on=("draft",),
                     output=StepOutput(kind="text", description="周报正文"), acceptance_criteria=("检查出处",)),
        ),
    )
    return request, task, plan


def test_prepares_one_work_order_for_the_entire_published_plan(published_request):
    from orchestration.contracts import WorkOrder
    from orchestration.work_order import prepare_work_order

    request, task, plan = published_request

    work_order = prepare_work_order(request, task, plan, run_id="run-001")

    assert isinstance(work_order, WorkOrder)
    assert work_order.principal_id == "local:42"
    assert work_order.plan_ref == PlanRef("weekly-report", 2)
    assert work_order.agent_ref == AgentRef("cli-assistant", "v1")
    assert work_order.run_id == "run-001"
    assert work_order.objective == "完成本周周报"
    assert work_order.constraints == ("只依据已提供的记录",)
    assert work_order.inputs == (("用户原始请求", "周一完成计划发布，请写周报。"),)
    assert work_order.acceptance_criteria == ("标明缺失资料",)
    steps = json.loads(work_order.plan)["nodes"]
    assert [(step["node_id"], step["depends_on"]) for step in steps] == [
        ("collect", []), ("draft", ["collect"]), ("review", ["draft"]),
    ]


@pytest.mark.parametrize("changes", [
    {"planning": PlanRef("weekly-report", 3)},
    {"agent_ref": AgentRef("other-agent", "v1")},
    {"principal_id": "local:84"},
])
def test_rejects_a_request_with_inconsistent_task_binding(published_request, changes):
    from orchestration.work_order import prepare_work_order

    request, task, plan = published_request

    with pytest.raises(ValueError, match="任务绑定不一致"):
        prepare_work_order(replace(request, **changes), task, plan, run_id="run-001")

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from langchain_core.messages import HumanMessage

from common.contracts import AgentRef, NeedsInput, PlanRef, WorkOrder
from perception.inputs import IncomingRequest


@pytest.fixture
def execution_request() -> IncomingRequest[object]:
    agent_ref = AgentRef("cli-assistant", "v1")
    plan_ref = PlanRef("weekly-report", 2)
    work_order = WorkOrder(
        principal_id="local:42",
        plan_ref=plan_ref,
        run_id="run-001",
        agent_ref=agent_ref,
        objective="完成本周周报",
        constraints=("只依据提供的记录", "保留原有出处"),
        inputs=(("本周记录", "周一发布计划\n周二完成联调"), ("读者", "项目成员")),
        plan=(
            '{"nodes":['
            '{"node_id":"collect","objective":"整理记录","depends_on":[]},'
            '{"node_id":"draft","objective":"起草周报","depends_on":["collect"]},'
            '{"node_id":"review","objective":"核对出处","depends_on":["draft"]}]}'
        ),
        acceptance_criteria=("覆盖本周交付", "标明缺失资料"),
    )
    return IncomingRequest(
        source="cli",
        principal_id="local:42",
        request_id="request-001",
        received_at=datetime(2026, 12, 12, tzinfo=UTC),
        payload=object(),
        agent_ref=agent_ref,
        planning=plan_ref,
        work_order=work_order,
    )


def test_prepares_one_message_for_the_entire_work_order(execution_request):
    from harness.context import prepare_run

    order, message = prepare_run(execution_request)

    assert order is execution_request.work_order
    assert isinstance(message, HumanMessage)
    assert isinstance(message.content, str)
    assert order.plan in message.content
    expected = (
        "完成本周周报",
        "只依据提供的记录",
        "保留原有出处",
        "整理记录",
        "起草周报",
        "核对出处",
        "本周记录",
        "周一发布计划\n周二完成联调",
        "读者",
        "项目成员",
        "覆盖本周交付",
        "标明缺失资料",
    )
    positions = [message.content.index(text) for text in expected]
    assert positions == sorted(positions)


@pytest.mark.parametrize(
    ("request_changes", "order_changes"),
    [
        pytest.param({"work_order": None}, {}, id="missing-work-order"),
        pytest.param({"planning": None}, {}, id="unplanned"),
        pytest.param({"planning": NeedsInput("还需要周报资料")}, {}, id="needs-input"),
        pytest.param({"request_id": " "}, {}, id="blank-request-id"),
        pytest.param({"principal_id": " "}, {"principal_id": " "}, id="blank-principal"),
        pytest.param({}, {"run_id": " "}, id="blank-run-id"),
        pytest.param({"principal_id": "local:84"}, {}, id="principal-mismatch"),
        pytest.param({"agent_ref": None}, {}, id="missing-agent"),
        pytest.param({"agent_ref": AgentRef("cli-assistant", "v2")}, {}, id="agent-mismatch"),
        pytest.param({"planning": PlanRef("other-task", 2)}, {}, id="task-mismatch"),
        pytest.param({"planning": PlanRef("weekly-report", 3)}, {}, id="plan-version-mismatch"),
    ],
)
def test_invalid_execution_binding_is_rejected(execution_request, request_changes, order_changes):
    from harness.context import prepare_run

    order = replace(execution_request.work_order, **order_changes)
    request = replace(execution_request, **({"work_order": order} | request_changes))

    with pytest.raises(ValueError):
        prepare_run(request)

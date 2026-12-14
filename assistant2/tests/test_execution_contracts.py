from dataclasses import replace
from datetime import UTC, datetime

from common import contracts
from common.contracts import AgentRef, OutgoingResponse, PlanRef
from orchestration.contracts import WorkOrder
from perception.inputs import CliPayload, IncomingRequest


def _planned_request() -> IncomingRequest[CliPayload]:
    return IncomingRequest(
        "cli",
        "local:42",
        "request-001",
        datetime(2026, 12, 12, tzinfo=UTC),
        CliPayload("整理本周周报"),
        AgentRef("cli-assistant", "v1"),
        PlanRef("weekly-report", 2),
    )


def test_execution_fields_are_optional_for_existing_callers():
    request = _planned_request()
    response = OutgoingResponse("request-001", request.planning)

    assert request.work_order is None
    assert response.run_id is None


def test_work_order_can_be_attached_without_changing_original_request():
    request = _planned_request()
    order = WorkOrder(
        principal_id=request.principal_id,
        plan_ref=PlanRef("weekly-report", 2),
        run_id="run-001",
        agent_ref=AgentRef("cli-assistant", "v1"),
        objective="完成本周周报",
        constraints=("使用已提供的记录",),
        inputs=(("本周记录", "已发布计划"),),
        plan="整理记录、起草、核对",
        acceptance_criteria=("覆盖本周工作",),
    )

    execution_request = replace(request, work_order=order)

    assert execution_request.work_order is order
    assert request.work_order is None
    assert replace(execution_request, work_order=None) == request


def test_response_carries_run_association():
    ref = PlanRef("weekly-report", 2)
    response = OutgoingResponse("request-001", ref, run_id="run-001")

    assert (response.request_id, response.planning, response.run_id) == ("request-001", ref, "run-001")


def test_old_work_order_import_resolves_to_the_shared_type():
    assert getattr(contracts, "WorkOrder", None) is WorkOrder

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import UTC, datetime
from threading import Barrier, Event

import pytest

from common.contracts import AgentRef, NeedsInput, OutgoingResponse, PlanRef
from orchestration.contracts import RunResult
from perception.inputs import CliPayload, IncomingRequest
from task_plan.contracts import PatchSubmission, PlanningScope, Task, TaskPlan
from task_plan.repository import SqliteTaskPlanRepository, SubmissionKey, TaskNotAccessibleError


@pytest.fixture
def published_request(tmp_path):
    since = datetime(2026, 12, 11, tzinfo=UTC)
    agent_ref = AgentRef("cli-assistant", "v1")
    ref = PlanRef("weekly-report", 1)
    request = IncomingRequest(
        source="cli", principal_id="local:42", request_id="request-001", received_at=since,
        payload=CliPayload("周一完成发布，请写本周周报。"), agent_ref=agent_ref, planning=ref,
    )
    task = Task(
        task_id=ref.task_id, principal_id=request.principal_id, source=request.source,
        request_id=request.request_id, received_at=since, agent_ref=agent_ref,
        objective="完成周报", current_plan_version=1,
    )
    plan = TaskPlan(
        ref=ref, created_at=since, acceptance_criteria=("标明资料缺口",),
        nodes=({"node_id": "draft", "objective": "起草周报",
                "output": {"kind": "text", "description": "周报正文"},
                "acceptance_criteria": ("覆盖工作要点",)},),
    )
    repository = SqliteTaskPlanRepository(tmp_path / "task_plan.sqlite3")
    repository.publish_initial(SubmissionKey(request.principal_id, request.request_id, "create", "original"), task, plan)
    return request, repository, tmp_path / "orchestration" / "state.sqlite3"


def entry(repository, db_path, run_work_order):
    from orchestration.app import configure_orchestration_entry

    return configure_orchestration_entry(
        get_task=repository.get_task, get_plan=repository.get_plan, run_work_order=run_work_order, db_path=db_path,
    )


def test_archived_plan_version_and_principal_are_checked(published_request):
    request, repository, db_path = published_request
    patch = PatchSubmission(principal_id=request.principal_id, request_id="patch-001", patch={
        "task_id": "weekly-report", "base_version": 1,
        "operations": ({"kind": "set_acceptance_criteria", "criteria": ("标注出处",)},),
    })
    published = repository.publish_patch(
        SubmissionKey(request.principal_id, patch.request_id, "patch", "patch-digest"), patch, scope=PlanningScope(),
    )
    assert published.plan.ref == PlanRef("weekly-report", 2)
    orders = []

    def run_work_order(order):
        orders.append(order)
        return RunResult(order.run_id, "completed", output="这是周报正文。")

    receive = entry(repository, db_path, run_work_order)
    with pytest.raises(TaskNotAccessibleError):
        receive(replace(request, principal_id="local:84"))
    with pytest.raises(ValueError, match="任务绑定不一致"):
        receive(replace(request, agent_ref=AgentRef("other-agent", "v1")))
    assert orders == []
    assert not db_path.parent.exists()

    response = receive(request)

    order, = orders
    assert order.plan_ref == PlanRef("weekly-report", 1)
    assert order.agent_ref == request.agent_ref
    assert order.acceptance_criteria == ("标明资料缺口",)
    assert response == OutgoingResponse(
        request_id=request.request_id, planning=order.plan_ref, reply="这是周报正文。",
        execution_status="completed", execution_reason="自由文本验收条件尚未独立核验。",
    )


@pytest.mark.parametrize("status", ["completed", "failed", "waiting"])
def test_terminal_response_replays_after_reopen(published_request, status):
    request, repository, db_path = published_request

    def run_work_order(order):
        return RunResult(order.run_id, status, output="周报正文", reason="执行端已返回。")

    original = entry(repository, db_path, run_work_order)(request)

    def unexpected_dispatch(_):
        pytest.fail("重投应复用已经保存的响应")

    replay = entry(repository, db_path, unexpected_dispatch)(request)

    assert db_path.is_file()
    assert original.execution_status == status
    assert replay == original


def test_concurrent_submission_dispatches_once(published_request):
    request, repository, db_path = published_request
    start = Barrier(2)
    dispatched = Event()
    release = Event()
    orders = []

    def run_work_order(order):
        orders.append(order)
        dispatched.set()
        assert release.wait(timeout=10)
        return RunResult(order.run_id, "completed", output="周报正文")

    def submit():
        receive = entry(repository, db_path, run_work_order)
        start.wait(timeout=5)
        return receive(request)

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(submit) for _ in range(2)]
        try:
            if not dispatched.wait(timeout=5):
                for future in pending:
                    future.result(timeout=1)
                pytest.fail("收到并发提交后没有派发工作单")
            done, _ = wait(pending, timeout=5, return_when=FIRST_COMPLETED)
            waiting, = done
            assert waiting.result().execution_status == "waiting"
        finally:
            release.set()
        completed = next(future.result(timeout=5) for future in pending if future is not waiting)

    assert len(orders) == 1
    assert completed.execution_status == "completed"
    assert entry(repository, db_path, run_work_order)(request) == completed
    assert len(orders) == 1


def test_unconfirmed_run_is_not_redispatched_after_reopen(published_request):
    request, repository, db_path = published_request
    orders = []

    def interrupted(order):
        orders.append(order)
        raise RuntimeError("执行端中断，结果未知")

    with pytest.raises(RuntimeError, match="结果未知"):
        entry(repository, db_path, interrupted)(request)

    pending = entry(repository, db_path, interrupted)(request)

    assert len(orders) == 1
    assert pending.request_id == request.request_id
    assert pending.planning == request.planning
    assert pending.execution_status == "waiting"
    assert "待核对" in pending.execution_reason
    assert pending.reply is None


def test_invalid_plan_input_does_not_create_database(published_request):
    request, repository, db_path = published_request

    def unexpected_dispatch(_):
        pytest.fail("还没有已发布计划，不应派发")

    receive = entry(repository, db_path, unexpected_dispatch)
    assert not db_path.parent.exists()
    with pytest.raises(ValueError, match="已发布计划"):
        receive(replace(request, planning=NeedsInput("工作记录在哪里？")))
    assert not db_path.parent.exists()


def test_changed_text_cannot_reuse_the_same_execution(published_request):
    request, repository, db_path = published_request
    orders = []

    def run_work_order(order):
        orders.append(order)
        return RunResult(order.run_id, "completed", output="周报正文")

    receive = entry(repository, db_path, run_work_order)
    receive(request)

    with pytest.raises(ValueError, match="请求标识与原执行内容冲突"):
        receive(replace(request, payload=CliPayload("另一份周报。")))
    assert len(orders) == 1


def test_environment_can_override_default_database_path(published_request, monkeypatch):
    from orchestration.app import configure_orchestration_entry

    request, repository, db_path = published_request
    monkeypatch.setenv("ORCHESTRATION_DB_PATH", str(db_path))
    receive = configure_orchestration_entry(
        get_task=repository.get_task,
        get_plan=repository.get_plan,
        run_work_order=lambda order: RunResult(order.run_id, "completed", output="周报正文"),
    )

    assert not db_path.parent.exists()
    assert receive(request).execution_status == "completed"
    assert db_path.is_file()

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import UTC, datetime
from threading import Barrier, Event

import pytest

from common.contracts import AgentRef, NeedsInput, OutgoingResponse, PlanRef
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


def entry(repository, db_path, receive_harness):
    from orchestration.app import configure_orchestration_entry

    return configure_orchestration_entry(
        get_task=repository.get_task, get_plan=repository.get_plan, receive_harness=receive_harness, db_path=db_path,
    )


def harness_response(request, *, status="completed", reply="周报正文", reason=None):
    return OutgoingResponse(
        request_id=request.request_id, planning=request.planning, run_id=request.work_order.run_id,
        execution_status=status, reply=reply, execution_reason=reason,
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

    def receive_harness(request):
        orders.append(request.work_order)
        return harness_response(request, reply="这是周报正文。")

    receive = entry(repository, db_path, receive_harness)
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
        request_id=request.request_id, planning=order.plan_ref, run_id=order.run_id, reply="这是周报正文。",
        execution_status="completed", execution_reason="自由文本验收条件尚未独立核验。",
    )


@pytest.mark.parametrize("status", ["completed", "failed", "waiting"])
def test_terminal_response_replays_after_reopen(published_request, status):
    request, repository, db_path = published_request
    orders = []

    def receive_harness(request):
        orders.append(request.work_order)
        return harness_response(request, status=status, reason="执行端已返回。")

    original = entry(repository, db_path, receive_harness)(request)
    replay = entry(repository, db_path, receive_harness)(request)

    order, = orders
    assert db_path.is_file()
    assert original.run_id == order.run_id
    assert original.execution_status == status
    assert replay == original


def test_concurrent_submission_dispatches_once(published_request):
    request, repository, db_path = published_request
    start = Barrier(2)
    dispatched = Event()
    release = Event()
    orders = []

    def receive_harness(request):
        orders.append(request.work_order)
        dispatched.set()
        assert release.wait(timeout=10)
        return harness_response(request)

    def submit():
        receive = entry(repository, db_path, receive_harness)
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
            pending_response = waiting.result()
            assert pending_response.execution_status == "waiting"
            # 并发请求可能先读到派发记录，再由首个请求保存 Run。
            assert pending_response.run_id in (None, orders[0].run_id)
            active = entry(repository, db_path, receive_harness)(request)
            assert active.execution_status == "waiting"
            assert active.run_id == orders[0].run_id
        finally:
            release.set()
        completed = next(future.result(timeout=5) for future in pending if future is not waiting)

    assert len(orders) == 1
    assert completed.execution_status == "completed"
    assert completed.run_id == orders[0].run_id
    assert entry(repository, db_path, receive_harness)(request) == completed
    assert len(orders) == 1


def test_unconfirmed_run_is_not_redispatched_after_reopen(published_request):
    request, repository, db_path = published_request
    run_ids = []

    def interrupted(request):
        run_ids.append(request.work_order.run_id)
        raise RuntimeError("执行端中断，结果未知")

    with pytest.raises(RuntimeError, match="结果未知"):
        entry(repository, db_path, interrupted)(request)

    pending = entry(repository, db_path, interrupted)(request)

    run_id, = run_ids
    assert pending.request_id == request.request_id
    assert pending.planning == request.planning
    assert pending.run_id == run_id
    assert pending.execution_status == "waiting"
    assert "待核对" in pending.execution_reason
    assert pending.reply is None


def test_claim_without_checkpoint_returns_waiting_without_run_id(published_request):
    from orchestration.checkpoints import claim_execution, execution_thread_id, open_checkpoints

    request, repository, db_path = published_request
    thread_id = execution_thread_id(request.principal_id, request.request_id, request.planning)
    with open_checkpoints(db_path) as checkpointer:
        assert claim_execution(checkpointer.conn, thread_id, request.payload.text)

    def unexpected_dispatch(_):
        pytest.fail("已有派发记录的请求不能派发第二次")

    pending = entry(repository, db_path, unexpected_dispatch)(request)

    assert pending.request_id == request.request_id
    assert pending.planning == request.planning
    assert pending.execution_status == "waiting"
    assert pending.run_id is None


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

    def receive_harness(request):
        orders.append(request.work_order)
        return harness_response(request)

    receive = entry(repository, db_path, receive_harness)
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
        receive_harness=harness_response,
    )

    assert not db_path.parent.exists()
    assert receive(request).execution_status == "completed"
    assert db_path.is_file()

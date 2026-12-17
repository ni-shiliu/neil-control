"""接收已规划请求，协调编排图执行和重投。"""

import os
from collections.abc import Callable
from pathlib import Path
from typing import cast

from langchain_core.runnables import RunnableConfig

from common.contracts import AgentRef, OutgoingResponse, PlanRef
from perception.inputs import CliPayload, IncomingRequest
from task_plan.contracts import Task, TaskPlan

from .checkpoints import claim_execution, execution_thread_id, open_checkpoints, read_approval, read_execution_checkpoint
from .graph import ExecutionOutput, build_execution_graph


DEFAULT_DB_PATH = Path(__file__).resolve().parents[1] / ".data" / "orchestration-text.sqlite3"
DB_PATH_ENV = "ORCHESTRATION_DB_PATH"


def resolve_db_path(db_path: Path | None = None) -> Path:
    return db_path if db_path is not None else Path(os.environ.get(DB_PATH_ENV) or DEFAULT_DB_PATH)


def _waiting_receipt(request_id: str, ref: PlanRef, run_id: str | None) -> OutgoingResponse:
    return OutgoingResponse(request_id=request_id, planning=ref, run_id=run_id,
                            execution_status="waiting", execution_reason="已有执行记录，结果待核对。")


def _completed_receipt(request_id: str, ref: PlanRef, result: ExecutionOutput) -> OutgoingResponse:
    return OutgoingResponse(request_id=request_id, planning=ref, run_id=result.get("run_id"), reply=result["reply"],
                            execution_status=result["status"], execution_reason=result["reason"])


def lookup_execution_receipt(*, principal_id: str, request_id: str, plan_ref: PlanRef, db_path: Path,
                             settled_only: bool = False) -> OutgoingResponse | None:
    """读取原计划版本的执行回执。待核对的状态可用于展示，不能作为最终结算。"""
    thread_id = execution_thread_id(principal_id, request_id, plan_ref)
    claimed, saved = read_execution_checkpoint(db_path, thread_id)
    if not claimed:
        return None
    approval = read_approval(db_path, thread_id)
    if approval is not None:
        if approval.result is None:
            return None if settled_only else _waiting_receipt(
                request_id, plan_ref, saved.checkpoint["channel_values"].get("run_id") if saved else None,
            )
        result = approval.result
        return OutgoingResponse(request_id, planning=plan_ref, run_id=result.run_id, reply=result.output,
                                execution_status=result.status, execution_reason=result.reason)
    # 只用已提交的图状态。尚未被图收口的节点写入不能当最终回执。
    values = saved.checkpoint["channel_values"] if saved is not None else {}
    if "status" in values:
        return _completed_receipt(request_id, plan_ref, cast(ExecutionOutput, values))
    return None if settled_only else _waiting_receipt(request_id, plan_ref, values.get("run_id"))


def _load_execution_input(
    request: IncomingRequest[object],
    get_task: Callable[[str, str], Task],
    get_plan: Callable[[str, PlanRef], TaskPlan],
) -> tuple[IncomingRequest[CliPayload], Task, TaskPlan]:
    ref = request.planning
    if not isinstance(ref, PlanRef):
        raise ValueError("编排入口需要已发布计划的引用。")
    if request.source != "cli" or not isinstance(request.payload, CliPayload) or not request.payload.text.strip():
        raise ValueError("当前编排入口需要 CLI 文本请求。")
    if not isinstance(request.agent_ref, AgentRef) or not request.principal_id.strip() or not request.request_id.strip():
        raise ValueError("编排请求缺少主体、请求标识或 Agent 绑定。")

    task = get_task(request.principal_id, ref.task_id)
    if task.task_id != ref.task_id or task.principal_id != request.principal_id or task.agent_ref != request.agent_ref:
        raise ValueError("编排请求与任务绑定不一致。")
    # 始终读取提交时的确切版本，即使任务又发布了新计划。
    plan = get_plan(request.principal_id, ref)
    if plan.ref != ref:
        raise ValueError("编排请求与任务绑定不一致。")
    return cast(IncomingRequest[CliPayload], request), task, plan


def configure_orchestration_entry(
    *,
    get_task: Callable[[str, str], Task],
    get_plan: Callable[[str, PlanRef], TaskPlan],
    receive_harness: Callable[[IncomingRequest[object]], OutgoingResponse],
    db_path: Path | None = None,
    prepare_dispatch: Callable[[AgentRef], None] | None = None,
    on_dispatch: Callable[[], None] | None = None,
) -> Callable[[IncomingRequest[object]], OutgoingResponse]:
    path = resolve_db_path(db_path)

    def dispatch(request: IncomingRequest[object]) -> OutgoingResponse:
        if on_dispatch is not None:
            on_dispatch()
        return receive_harness(request)

    def receive(request: IncomingRequest[object]) -> OutgoingResponse:
        request, task, plan = _load_execution_input(request, get_task, get_plan)
        ref = plan.ref
        thread_id = execution_thread_id(request.principal_id, request.request_id, ref)
        config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
        with open_checkpoints(path) as checkpointer:
            prepare = None if prepare_dispatch is None else lambda: prepare_dispatch(task.agent_ref)
            claimed = claim_execution(checkpointer.conn, thread_id, request.payload.text, prepare=prepare)
            graph = build_execution_graph(dispatch).compile(checkpointer=checkpointer)
            if claimed:
                # 每个图步骤同步落盘，派发前已保存工作单和 Run 标识。
                result = graph.invoke({"request": request, "task": task, "plan": plan}, config, durability="sync")
            else:
                approval = read_approval(path, thread_id)
                if approval is not None:
                    return lookup_execution_receipt(principal_id=request.principal_id, request_id=request.request_id,
                                                    plan_ref=ref, db_path=path)
                checkpoint = graph.get_state(config)
                if checkpoint.next or "status" not in checkpoint.values:
                    return _waiting_receipt(request.request_id, ref, checkpoint.values.get("run_id"))
                # 已收口的图状态就是最终回执，重投只读取它。
                result = cast(ExecutionOutput, checkpoint.values)

        return _completed_receipt(request.request_id, ref, result)

    return receive

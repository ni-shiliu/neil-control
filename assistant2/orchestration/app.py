"""接收已规划请求，协调编排图执行和重投。"""

import os
from collections.abc import Callable
from pathlib import Path
from typing import cast

from langchain_core.runnables import RunnableConfig

from common.contracts import AgentRef, OutgoingResponse, PlanRef
from perception.inputs import CliPayload, IncomingRequest
from task_plan.contracts import Task, TaskPlan

from .checkpoints import claim_execution, execution_thread_id, open_checkpoints
from .graph import ExecutionOutput, build_execution_graph


DEFAULT_DB_PATH = Path(__file__).resolve().parents[1] / ".data" / "orchestration.sqlite3"
DB_PATH_ENV = "ORCHESTRATION_DB_PATH"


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
) -> Callable[[IncomingRequest[object]], OutgoingResponse]:
    path = db_path if db_path is not None else Path(os.environ.get(DB_PATH_ENV) or DEFAULT_DB_PATH)

    def receive(request: IncomingRequest[object]) -> OutgoingResponse:
        request, task, plan = _load_execution_input(request, get_task, get_plan)
        ref = plan.ref
        thread_id = execution_thread_id(request.principal_id, request.request_id, ref)
        config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
        with open_checkpoints(path) as checkpointer:
            claimed = claim_execution(checkpointer.conn, thread_id, request.payload.text)
            graph = build_execution_graph(receive_harness).compile(checkpointer=checkpointer)
            if claimed:
                # 每个图步骤同步落盘，派发前已保存工作单和 Run 标识。
                result = graph.invoke({"request": request, "task": task, "plan": plan}, config, durability="sync")
            else:
                checkpoint = graph.get_state(config)
                if checkpoint.next or "status" not in checkpoint.values:
                    return OutgoingResponse(
                        request_id=request.request_id, planning=ref, run_id=checkpoint.values.get("run_id"),
                        execution_status="waiting", execution_reason="已有执行记录，结果待核对。",
                    )
                # 已收口的图状态就是最终回执，重投只读取它。
                result = cast(ExecutionOutput, checkpoint.values)

        return OutgoingResponse(
            request_id=request.request_id, planning=ref, run_id=result.get("run_id"), reply=result["reply"],
            execution_status=result["status"], execution_reason=result["reason"],
        )

    return receive

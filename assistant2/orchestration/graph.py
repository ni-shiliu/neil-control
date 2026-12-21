"""组织整项任务的单次派发，并验收执行端返回的结果。"""

from collections.abc import Callable
from dataclasses import replace
from typing import Literal, TypedDict
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from pydantic import TypeAdapter

from common.contracts import EXECUTION_STATUSES, ExecutionStatus, OutgoingResponse, PlanRef
from perception.inputs import CliPayload, IncomingRequest
from task_plan.contracts import Task, TaskPlan

from .contracts import RunResult, WorkOrder
from .work_order import prepare_work_order


class ExecutionInput(TypedDict):
    request: IncomingRequest[CliPayload]
    task: Task
    plan: TaskPlan


class ExecutionOutput(TypedDict):
    plan_ref: PlanRef
    run_id: str | None
    status: ExecutionStatus
    reason: str | None
    reply: str | None


class ExecutionState(ExecutionInput, ExecutionOutput, total=False):
    work_order: dict[str, object]
    run_result: RunResult


_work_order_adapter = TypeAdapter(WorkOrder)


def _prepare(state: ExecutionState) -> dict[str, object]:
    plan = state["plan"]
    # 首版 CLI 只有请求原文，计划中的独立资料源暂时无法读取。
    if any(input_ref.kind == "source" for node in plan.nodes for input_ref in node.inputs):
        return {"plan_ref": plan.ref, "run_id": None, "status": "waiting", "reason": "缺少计划所需的资料源。", "reply": None}

    run_id = uuid4().hex
    # 保持准备和派发为两个节点，启用检查点时可先保存本次派发的 Run 标识。
    order = prepare_work_order(state["request"], state["task"], plan, run_id=run_id)
    return {"plan_ref": plan.ref, "run_id": run_id, "work_order": _work_order_adapter.dump_python(order, mode="json")}


def _route_prepared_order(state: ExecutionState) -> Literal["dispatch", "__end__"]:
    return "dispatch" if state["run_id"] is not None else END


def _accept_result(state: ExecutionState) -> dict[str, object]:
    result = state["run_result"]
    if result.status != "completed":
        return {"status": result.status, "reason": result.reason, "reply": None}
    if not result.output or not result.output.strip():
        return {"status": "failed", "reason": "执行结果缺少有效正文。", "reply": None}
    return {"status": "completed", "reason": result.reason or "自由文本验收条件尚未独立核验。", "reply": result.output}


def build_execution_graph(
    receive_harness: Callable[[IncomingRequest[object]], OutgoingResponse],
) -> StateGraph[ExecutionState, None, ExecutionInput, ExecutionOutput]:
    """装配编排图，执行端由调用方注入。"""

    def dispatch(state: ExecutionState) -> dict[str, RunResult]:
        # 工作单落盘后才补到请求中，跨层仍传一份请求和一份响应。
        order = _work_order_adapter.validate_python(state["work_order"])
        request = replace(state["request"], work_order=order)
        response = receive_harness(request)
        status = response.execution_status
        if response.request_id != request.request_id:
            reason = "执行结果的请求标识不匹配。"
        elif response.planning != order.plan_ref:
            reason = "执行结果的计划引用不匹配。"
        elif response.run_id != order.run_id:
            reason = "执行结果的 Run 标识不匹配。"
        elif status not in EXECUTION_STATUSES:
            reason = "执行结果缺少有效状态。"
        else:
            return {"run_result": RunResult(order.run_id, status, output=response.reply, reason=response.execution_reason)}

        return {"run_result": RunResult(order.run_id, "failed", reason=reason)}

    graph = StateGraph(ExecutionState, input_schema=ExecutionInput, output_schema=ExecutionOutput)
    graph.add_node("prepare", _prepare)
    graph.add_node("dispatch", dispatch)
    graph.add_node("accept_result", _accept_result)
    graph.add_edge(START, "prepare")
    graph.add_conditional_edges("prepare", _route_prepared_order)
    graph.add_edge("dispatch", "accept_result")
    graph.add_edge("accept_result", END)
    return graph

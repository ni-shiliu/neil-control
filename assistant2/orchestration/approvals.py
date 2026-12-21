"""核对原工作单并协调一个 Run 的审批处理权。"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from pydantic import TypeAdapter

from common.contracts import (
    EXECUTION_STATUSES, TERMINAL_EXECUTION_STATUSES, AgentRef, OutgoingResponse, PlanRef, RunApproval, WorkOrder,
)
from perception.inputs import IncomingRequest

from .checkpoints import (
    ApprovalRecord, claim_approval, execution_thread_id, finish_approval, read_approval, read_execution_checkpoint,
)
from .contracts import RunResult


ApprovalDecision = Literal["approve", "reject", "cancel"]
_order_adapter = TypeAdapter(WorkOrder)


@dataclass(frozen=True)
class ApprovalRun:
    request: IncomingRequest[object]
    execution_key: str
    record: ApprovalRecord | None

    @property
    def run_id(self) -> str:
        return self.request.work_order.run_id

    def verify_result(self, response: OutgoingResponse) -> RunResult:
        if (response.request_id != self.request.request_id or response.planning != self.request.planning
                or response.run_id != self.run_id or response.execution_status not in EXECUTION_STATUSES):
            raise ValueError("审批回执与原 Run 不匹配。")
        return RunResult(self.run_id, response.execution_status, response.reply, response.execution_reason)


def consume_batch(path: Path, run: ApprovalRun, approval_id: str, decision: ApprovalDecision, *,
                  resume: Callable[[IncomingRequest[object]], OutgoingResponse]) -> RunResult:
    previous_id = run.record.approval_id if run.record else None
    # 取消在取得处理权的同一事务内结算，Agent 图停留在原检查点。
    cancelled = RunResult(run.run_id, "failed", reason="用户取消了待审批的 Run。") if decision == "cancel" else None
    if not claim_approval(path, run.execution_key, approval_id, previous_id=previous_id, result=cancelled):
        raise ValueError("审批批次已被处理，请用 /pending 查询。")
    if decision == "cancel":
        return cancelled
    request = replace(run.request, approval=RunApproval(approval_id, decision))
    result = run.verify_result(resume(request))
    finish_approval(path, run.execution_key, approval_id, result)
    return result


def load_approval_run(path: Path, *, principal_id: str, thread_id: str, request_id: str,
                      agent_ref: AgentRef, plan_ref: PlanRef) -> ApprovalRun | None:
    key = execution_thread_id(principal_id, request_id, plan_ref)
    claimed, saved = read_execution_checkpoint(path, key)
    if not claimed or saved is None:
        return None
    state = saved.checkpoint["channel_values"]
    if "work_order" not in state:
        return None
    if state.get("status") in TERMINAL_EXECUTION_STATUSES:
        return None
    original = state["request"]
    order = _order_adapter.validate_python(state["work_order"])
    if ((original.principal_id, original.thread_id, original.request_id, original.agent_ref, original.planning)
            != (principal_id, thread_id, request_id, agent_ref, plan_ref)
            or (order.run_id, order.principal_id, order.agent_ref, order.plan_ref)
            != (state.get("run_id"), principal_id, agent_ref, plan_ref)):
        raise ValueError("会话与原 Run 的绑定不一致。")
    return ApprovalRun(replace(original, work_order=order), key, read_approval(path, key))

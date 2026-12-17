"""将 Deep Agent 图的返回状态映射为上行响应。"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from langchain_core.messages import AIMessage
from langgraph.types import Interrupt

from common.contracts import OutgoingResponse, PlanRef


@dataclass(frozen=True)
class ApprovalBatch:
    approval_id: str
    actions: tuple[dict, ...]


def approval_batch(interrupts: tuple[Interrupt, ...]) -> ApprovalBatch | None:
    if len(interrupts) != 1:
        return None
    (pause,) = interrupts
    payload = pause.value
    actions = payload.get("action_requests") if isinstance(payload, dict) else None
    if not isinstance(actions, list) or not actions or not all(
        isinstance(action, dict) and action.get("name") == "execute" and isinstance(action.get("args"), dict)
        for action in actions
    ):
        return None
    return ApprovalBatch(pause.id, tuple(actions))


def to_outgoing_response(
    *,
    request_id: str,
    plan_ref: PlanRef,
    run_id: str,
    state: Mapping[str, object],
) -> OutgoingResponse:
    """保留本次运行的关联，并返回可展示的状态和正文。"""
    status: Literal["completed", "waiting", "failed"] = "failed"
    reason: str | None = "执行结果缺少有效正文。"
    reply: str | None = None

    # v1 图状态在中断时可能已有草稿，优先报告等待审批。
    if state.get("__interrupt__"):
        status = "waiting"
        reason = "等待审批工具调用。"
    else:
        messages = state.get("messages")
        last_message = messages[-1] if isinstance(messages, (list, tuple)) and messages else None
        if isinstance(last_message, AIMessage) and not last_message.tool_calls and not last_message.invalid_tool_calls:
            text = str(last_message.text)
            if text.strip():
                status = "completed"
                reason = None
                reply = text

    return OutgoingResponse(
        request_id=request_id,
        planning=plan_ref,
        execution_status=status,
        execution_reason=reason,
        reply=reply,
        run_id=run_id,
    )

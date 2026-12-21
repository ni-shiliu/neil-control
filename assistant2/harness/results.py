"""将 Deep Agent 图的返回状态映射为上行响应。"""

from collections.abc import Mapping
from dataclasses import dataclass
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage, get_notification_metadata
from langgraph.types import Interrupt

from common.contracts import ExecutionStatus, OutgoingResponse, PlanRef, SHELL_CAPABILITY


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
    required_capabilities: tuple[str, ...] = (),
) -> OutgoingResponse:
    """保留本次运行的关联，并返回可展示的状态和正文。"""
    status: ExecutionStatus = "failed"
    reason: str | None = "执行结果缺少有效正文。"
    reply: str | None = None

    # v1 图状态在中断时可能已有草稿，优先报告等待审批。
    if state.get("__interrupt__"):
        status = "waiting"
        reason = "等待审批工具调用。"
    else:
        values = state.get("messages")
        messages = values if isinstance(values, (list, tuple)) else ()
        last_message = messages[-1] if messages else None
        text = ""
        if isinstance(last_message, AIMessage) and not last_message.tool_calls and not last_message.invalid_tool_calls:
            text = str(last_message.text)
        shell = _shell_result(messages, required=SHELL_CAPABILITY in required_capabilities)
        if shell is not None:
            status, reason = shell
            if status == "completed":
                reply = text if text.strip() else "Shell 命令已执行。"
        elif text.strip():
            status, reason, reply = "completed", None, text

    return OutgoingResponse(
        request_id=request_id,
        planning=plan_ref,
        execution_status=status,
        execution_reason=reason,
        reply=reply,
        run_id=run_id,
    )


def _shell_result(messages: list[BaseMessage] | tuple[BaseMessage, ...], *,
                  required: bool) -> tuple[ExecutionStatus, str] | None:
    calls = {
        call["id"] for message in messages if isinstance(message, AIMessage)
        for call in message.tool_calls if call["name"] == SHELL_CAPABILITY
    }
    results = [message for message in messages if isinstance(message, ToolMessage)
               and (message.name == SHELL_CAPABILITY or message.tool_call_id in calls)]
    if not results and not calls:
        return ("not_executed", "工作单要求执行 Shell，但当前 Run 未发起 Shell 工具调用。") if required else None

    # 拒绝通知由审批中间件生成。执行是否成功取自工具 artifact 的退出码。
    for message in results:
        metadata = get_notification_metadata(message)
        if (metadata and metadata["source"] == "hitl_interrupt_decision"
                and metadata.get("data", {}).get("decision") == "reject"):
            return "rejected", "用户拒绝了 Shell 调用，被拒绝的命令未执行。"

    results_by_id = {message.tool_call_id: message for message in results}
    if calls - results_by_id.keys():
        return "failed", "存在未收到回执的 Shell 调用，执行结果无法确认。"
    for message in results_by_id.values():
        artifact = message.artifact
        exit_code = artifact.get("exit_code") if isinstance(artifact, dict) else None
        if type(exit_code) is int and exit_code != 0:
            return "failed", f"Shell 命令返回非零退出码 {exit_code}。"
        if message.status == "error" or type(exit_code) is not int:
            return "failed", "Shell 工具未返回可核验的退出码，执行结果无法确认。"
    return "completed", "已核对 Shell 工具回执，退出码为 0。"

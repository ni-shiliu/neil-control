"""接收整份工作单，并在已有 Agent 上启动一次 Run。"""

from collections.abc import Callable
from typing import TYPE_CHECKING

from langchain_core.exceptions import ContextOverflowError
from langchain_core.runnables import Runnable, RunnableConfig
from langgraph.errors import GraphRecursionError
from langgraph.types import Command

from common.contracts import AgentRef, OutgoingResponse
from perception.inputs import IncomingRequest

from .context import prepare_run, validate_order
from .results import approval_batch, to_outgoing_response

if TYPE_CHECKING:
    from memory.execution import ExecutionMemory


def configure_harness_entry(
    *, get_built_agent: Callable[[AgentRef], Runnable], execution_memory: "ExecutionMemory | None" = None,
) -> Callable[[IncomingRequest[object]], OutgoingResponse]:
    """装配 Harness 入口，Agent 实例由调用方预先准备。"""
    budget_errors: tuple[type[Exception], ...] = ()
    if execution_memory is not None:
        from memory.checkpoints import execution_checkpoint_key
        from memory.context import ContextBudgetError

        budget_errors = (ContextBudgetError, ContextOverflowError)

    def receive(request: IncomingRequest[object]) -> OutgoingResponse:
        order = validate_order(request)
        approval = request.approval
        if approval is not None and execution_memory is None:
            raise ValueError("审批恢复需要持久 Run。")
        try:
            agent = get_built_agent(order.agent_ref)
        except LookupError:
            if approval is not None:
                raise ValueError("已绑定的 Agent 实例未就绪。") from None
            reason = "已绑定的 Agent 实例未就绪。"
        else:
            # 用 WorkOrder 的 Run 标识关联图状态，整份工作单只调用一次。
            config: RunnableConfig = {"configurable": {"thread_id": order.run_id}}
            try:
                if execution_memory is None:
                    _, message = prepare_run(request)
                    state = agent.invoke({"messages": [message]}, config=config)
                else:
                    config = {"configurable": {"thread_id": execution_checkpoint_key(order.run_id)}}
                    if approval is None:
                        _, message = prepare_run(request)
                        context, messages = execution_memory.prepare(request, order, message)
                        graph_input = {"messages": messages}
                    else:
                        batch = approval_batch(agent.get_state(config).interrupts)
                        if batch is None or batch.approval_id != approval.approval_id:
                            raise ValueError("审批 ID 已失效。")
                        context = execution_memory.context_for(request, order)
                        graph_input = Command(resume={batch.approval_id: {
                            "decisions": [{"type": approval.decision} for _ in batch.actions],
                        }})
                    state = agent.invoke(graph_input, config=config, context=context, durability="sync")
            except GraphRecursionError:
                reason = "执行达到图的步数上限。"
            except budget_errors:
                reason = "执行上下文超过模型预算，请缩小输入或分批提交。"
            else:
                return to_outgoing_response(
                    request_id=request.request_id,
                    plan_ref=order.plan_ref,
                    run_id=order.run_id,
                    state=state,
                    required_capabilities=order.required_capabilities,
                )

        return OutgoingResponse(
            request_id=request.request_id,
            planning=order.plan_ref,
            execution_status="failed",
            execution_reason=reason,
            run_id=order.run_id,
        )

    return receive

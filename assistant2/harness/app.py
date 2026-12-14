"""接收整份工作单，并在已有 Agent 上启动一次 Run。"""

from collections.abc import Callable

from langchain_core.runnables import Runnable, RunnableConfig
from langgraph.errors import GraphRecursionError

from common.contracts import AgentRef, OutgoingResponse
from perception.inputs import IncomingRequest

from .context import prepare_run
from .results import to_outgoing_response


def configure_harness_entry(
    *, get_built_agent: Callable[[AgentRef], Runnable],
) -> Callable[[IncomingRequest[object]], OutgoingResponse]:
    """装配 Harness 入口，Agent 实例由调用方预先准备。"""

    def receive(request: IncomingRequest[object]) -> OutgoingResponse:
        order, message = prepare_run(request)
        try:
            agent = get_built_agent(order.agent_ref)
        except LookupError:
            reason = "已绑定的 Agent 实例未就绪。"
        else:
            # 用 WorkOrder 的 Run 标识关联图状态，整份工作单只调用一次。
            config: RunnableConfig = {"configurable": {"thread_id": order.run_id}}
            try:
                state = agent.invoke({"messages": [message]}, config=config)
            except GraphRecursionError:
                reason = "执行达到图的步数上限。"
            else:
                return to_outgoing_response(
                    request_id=request.request_id,
                    plan_ref=order.plan_ref,
                    run_id=order.run_id,
                    state=state,
                )

        return OutgoingResponse(
            request_id=request.request_id,
            planning=order.plan_ref,
            execution_status="failed",
            execution_reason=reason,
            run_id=order.run_id,
        )

    return receive

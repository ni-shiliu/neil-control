"""校验编排交接并组装一次 Run 的输入。"""

from langchain_core.messages import HumanMessage

from common.contracts import AgentRef, PlanRef, SHELL_CAPABILITY, WorkOrder
from perception.inputs import IncomingRequest


def validate_order(request: IncomingRequest[object]) -> WorkOrder:
    order = request.work_order
    if not isinstance(order, WorkOrder):
        raise ValueError("Harness 执行请求需要完整的工作单。")

    identifiers = (request.request_id, request.principal_id, order.run_id)
    if not all(isinstance(value, str) and value.strip() for value in identifiers):
        raise ValueError("Harness 执行请求缺少请求标识、主体或 Run 标识。")

    if not isinstance(request.planning, PlanRef) or not isinstance(request.agent_ref, AgentRef):
        raise ValueError("Harness 执行请求需要已发布的计划和 Agent 绑定。")
    if (
        request.principal_id != order.principal_id
        or request.agent_ref != order.agent_ref
        or request.planning != order.plan_ref
    ):
        raise ValueError("执行请求与工作单的绑定不一致。")
    return order


def prepare_run(request: IncomingRequest[object]) -> tuple[WorkOrder, HumanMessage]:
    """返回已校验的整份工作单和一条执行消息。"""
    order = validate_order(request)

    constraints = "\n".join(f"- {constraint}" for constraint in order.constraints)
    inputs = "\n".join(f"- {name}：{value}" for name, value in order.inputs)
    criteria = "\n".join(f"- {criterion}" for criterion in order.acceptance_criteria)
    shell_instruction = ("\n\nShell 节点需要发起 execute 工具调用。需要人工审批时，应用会在工具执行前暂停，"
                         "调用返回后根据工具回执报告结果。"
                         if SHELL_CAPABILITY in order.required_capabilities else "")

    # 保留发布计划的原始内容，一条消息携带整份工作单。
    content = (
        "请按下面已发布的计划完成任务，完成后给出结果。\n\n"
        f"任务目标\n{order.objective}\n\n"
        f"约束\n{constraints}\n\n"
        f"计划步骤\n{order.plan}\n\n"
        f"执行输入\n{inputs}\n\n"
        f"计划整体验收条件\n{criteria}{shell_instruction}"
    )
    return order, HumanMessage(content=content)

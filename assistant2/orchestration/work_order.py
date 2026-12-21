"""把已发布的任务及计划装成一份可派发的工作单。"""

from perception.inputs import CliPayload, IncomingRequest
from task_plan.contracts import Task, TaskPlan

from .contracts import WorkOrder


def prepare_work_order(
    request: IncomingRequest[CliPayload], task: Task, plan: TaskPlan, *, run_id: str,
) -> WorkOrder:
    if (
        request.planning != plan.ref
        or plan.ref.task_id != task.task_id
        or request.principal_id != task.principal_id
        or request.agent_ref != task.agent_ref
    ):
        raise ValueError("工作单的任务绑定不一致。")

    # 携带发布时的完整计划及依赖，首版由当前 Agent 在一次 Run 内完成。
    return WorkOrder(
        principal_id=task.principal_id,
        plan_ref=plan.ref,
        run_id=run_id,
        agent_ref=task.agent_ref,
        objective=task.objective,
        constraints=task.constraints,
        inputs=(("用户原始请求", request.payload.text),),
        plan=plan.model_dump_json(),
        acceptance_criteria=plan.acceptance_criteria,
        required_capabilities=tuple(dict.fromkeys(capability for node in plan.nodes for capability in node.capabilities)),
    )

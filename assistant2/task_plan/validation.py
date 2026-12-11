"""校验计划的依赖图和授权范围，并生成修订后的快照。"""

from datetime import datetime
from graphlib import CycleError, TopologicalSorter

from common.contracts import PlanRef
from task_plan.contracts import (
    AddNode,
    PlanNode,
    PlanPatch,
    PlanningScope,
    RemoveNode,
    SetAcceptanceCriteria,
    TaskPlan,
    UpdateNode,
)


class PlanValidationError(ValueError):
    """计划或补丁不符合领域规则。"""


def validate_plan(
    nodes: tuple[PlanNode, ...],
    acceptance_criteria: tuple[str, ...],
    scope: PlanningScope,
) -> None:
    # 校验原因会传给 Planner 修正草案，错误消息只描述规则。
    if not nodes:
        raise PlanValidationError("计划必须至少包含一个节点。")
    if not acceptance_criteria or any(not item.strip() for item in acceptance_criteria):
        raise PlanValidationError("计划验收条件必须包含非空条目。")

    dependencies = {node.node_id: node.depends_on for node in nodes}
    if len(dependencies) != len(nodes):
        raise PlanValidationError("计划中的节点 ID 重复。")

    sources = {item.id for item in scope.sources}
    capabilities = {item.id for item in scope.capabilities}
    for node in nodes:
        if not node.node_id.strip():
            raise PlanValidationError("节点 ID 不能为空。")
        if not node.objective.strip():
            raise PlanValidationError("节点目标不能为空。")
        if not node.output.kind.strip() or not node.output.description.strip():
            raise PlanValidationError("节点产出必须有类型和描述。")
        if not node.acceptance_criteria or any(not item.strip() for item in node.acceptance_criteria):
            raise PlanValidationError("节点验收条件必须包含非空条目。")

        predecessors = set(node.depends_on)
        if len(predecessors) != len(node.depends_on):
            raise PlanValidationError("节点声明了重复依赖。")
        if node.node_id in predecessors:
            raise PlanValidationError("节点不能依赖自身。")
        if not predecessors.issubset(dependencies):
            raise PlanValidationError("节点依赖引用了未知节点。")
        if not capabilities.issuperset(node.capabilities):
            raise PlanValidationError("节点需要未授权能力。")

        for input_ref in node.inputs:
            match input_ref.kind:
                case "request" if input_ref.ref != "text":
                    raise PlanValidationError("请求输入只能引用 text。")
                case "source" if input_ref.ref not in sources:
                    raise PlanValidationError("节点引用了未授权资料源。")
                case "node_output" if input_ref.ref not in predecessors:
                    raise PlanValidationError("节点只能使用直接依赖节点的产出。")

    try:
        # prepare 检查环，依赖仍以用户声明的顺序保存在快照中。
        TopologicalSorter(dependencies).prepare()
    except CycleError:
        raise PlanValidationError("计划中存在循环依赖。") from None


def apply_patch(
    base: TaskPlan,
    patch: PlanPatch,
    *,
    scope: PlanningScope,
    created_at: datetime,
) -> TaskPlan:
    if patch.task_id != base.ref.task_id:
        raise PlanValidationError("补丁的目标任务与计划快照不符。")
    if patch.base_version != base.ref.version:
        raise PlanValidationError("补丁的基准版本与计划快照不符。")
    if not patch.operations:
        raise PlanValidationError("补丁必须至少包含一个操作。")

    original_nodes = {node.node_id: node for node in base.nodes}
    nodes = original_nodes.copy()
    criteria = base.acceptance_criteria
    # 按顺序修改暂存图，允许同一补丁内更新已删除节点的下游引用。
    for operation in patch.operations:
        match operation:
            case AddNode(node=node):
                if node.node_id in nodes:
                    raise PlanValidationError("补丁要添加的节点已存在。")
                nodes[node.node_id] = node
            case UpdateNode(node=node):
                if node.node_id not in nodes:
                    raise PlanValidationError("补丁要更新的节点不存在。")
                nodes[node.node_id] = node
            case RemoveNode(node_id=node_id):
                if node_id not in nodes:
                    raise PlanValidationError("补丁要移除的节点不存在。")
                del nodes[node_id]
            case SetAcceptanceCriteria(criteria=new_criteria):
                criteria = new_criteria

    if nodes == original_nodes and criteria == base.acceptance_criteria:
        raise PlanValidationError("补丁应用后计划内容未变化。")

    updated_nodes = tuple(nodes.values())
    validate_plan(updated_nodes, criteria, scope)
    return TaskPlan(
        ref=PlanRef(task_id=base.ref.task_id, version=base.ref.version + 1),
        nodes=updated_nodes,
        acceptance_criteria=criteria,
        created_at=created_at,
    )

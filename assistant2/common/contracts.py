"""各层共用的数据契约。"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import ConfigDict, Field
from pydantic.dataclasses import dataclass as validated_dataclass

if TYPE_CHECKING:
    # 仅供类型检查；运行时不在 common 导入 task_plan。
    from task_plan.contracts import TaskPlan


PlanVersion = Annotated[int, Field(strict=True, gt=0)]
SHELL_CAPABILITY = "execute"
ExecutionStatus = Literal["completed", "waiting", "failed", "rejected", "not_executed"]
TERMINAL_EXECUTION_STATUSES = frozenset(("completed", "failed", "rejected", "not_executed"))
EXECUTION_STATUSES = TERMINAL_EXECUTION_STATUSES | {"waiting"}


@dataclass(frozen=True)
class AgentRef:
    agent_id: str
    version: str


@validated_dataclass(frozen=True, config=ConfigDict(extra="forbid"))
class PlanRef:
    task_id: str
    version: PlanVersion


@validated_dataclass(frozen=True, config=ConfigDict(extra="forbid"))
class NeedsInput:
    question: str


@dataclass(frozen=True)
class WorkOrder:
    """编排生成并交给 Harness 执行的完整工作单。"""

    principal_id: str
    plan_ref: PlanRef
    run_id: str
    agent_ref: AgentRef
    objective: str
    constraints: tuple[str, ...]
    inputs: tuple[tuple[str, str], ...]
    plan: str
    acceptance_criteria: tuple[str, ...]
    required_capabilities: tuple[str, ...] = ()


@dataclass(frozen=True)
class RunApproval:
    approval_id: str
    decision: Literal["approve", "reject"]


@dataclass(frozen=True)
class OutgoingResponse:
    """携带规划结果与可选的执行结果，沿调用链逐层上行。"""

    request_id: str
    planning: PlanRef | NeedsInput | None = None
    task_plan: "TaskPlan | None" = None
    reply: str | None = None
    execution_status: ExecutionStatus | None = None
    execution_reason: str | None = None
    # 有执行记录时，供编排核对本次运行的关联标识。
    run_id: str | None = None
    memory_notice: str | None = None

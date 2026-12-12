"""各层共用的数据契约。"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import ConfigDict, Field
from pydantic.dataclasses import dataclass as validated_dataclass

if TYPE_CHECKING:
    # 仅供类型检查；运行时不在 common 导入 task_plan。
    from task_plan.contracts import TaskPlan


PlanVersion = Annotated[int, Field(strict=True, gt=0)]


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
class OutgoingResponse:
    """携带规划结果与可选的执行结果，沿调用链逐层上行。"""

    request_id: str
    planning: PlanRef | NeedsInput | None = None
    task_plan: "TaskPlan | None" = None
    reply: str | None = None
    execution_status: Literal["completed", "waiting", "failed"] | None = None
    execution_reason: str | None = None

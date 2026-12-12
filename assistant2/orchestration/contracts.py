"""编排层的工作单和预留的执行结果契约。"""

from dataclasses import dataclass
from typing import Literal

from common.contracts import AgentRef, PlanRef


@dataclass(frozen=True)
class WorkOrder:
    principal_id: str
    plan_ref: PlanRef
    run_id: str
    agent_ref: AgentRef
    objective: str
    constraints: tuple[str, ...]
    inputs: tuple[tuple[str, str], ...]
    plan: str
    acceptance_criteria: tuple[str, ...]


@dataclass(frozen=True)
class RunResult:
    run_id: str
    status: Literal["completed", "waiting", "failed"]
    output: str | None = None
    reason: str | None = None

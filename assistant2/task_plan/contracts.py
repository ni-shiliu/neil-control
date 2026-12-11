"""任务、计划快照与补丁的数据契约。"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field

from common.contracts import AgentRef, PlanRef, PlanVersion


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


UtcDatetime = Annotated[AwareDatetime, AfterValidator(_to_utc)]


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class Task(_Record):
    task_id: str
    principal_id: str
    source: str
    request_id: str
    received_at: UtcDatetime
    agent_ref: AgentRef
    objective: str
    constraints: tuple[str, ...] = ()
    current_plan_version: PlanVersion


class InputRef(_Record):
    kind: Literal["request", "source", "node_output"]
    ref: str


class StepOutput(_Record):
    kind: str
    description: str


class PlanNode(_Record):
    node_id: str
    objective: str
    depends_on: tuple[str, ...] = ()
    inputs: tuple[InputRef, ...] = ()
    output: StepOutput
    capabilities: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...]


class PlanDraft(_Record):
    objective: str
    constraints: tuple[str, ...] = ()
    nodes: tuple[PlanNode, ...]
    acceptance_criteria: tuple[str, ...]


class TaskPlan(_Record):
    ref: PlanRef
    nodes: tuple[PlanNode, ...]
    acceptance_criteria: tuple[str, ...]
    created_at: UtcDatetime


class ScopeItem(_Record):
    id: str
    description: str


class PlanningScope(_Record):
    sources: tuple[ScopeItem, ...] = ()
    capabilities: tuple[ScopeItem, ...] = ()


ScopeResolver = Callable[[str, AgentRef], PlanningScope]


class AddNode(_Record):
    kind: Literal["add_node"] = "add_node"
    node: PlanNode


class UpdateNode(_Record):
    kind: Literal["update_node"] = "update_node"
    node: PlanNode


class RemoveNode(_Record):
    kind: Literal["remove_node"] = "remove_node"
    node_id: str


class SetAcceptanceCriteria(_Record):
    kind: Literal["set_acceptance_criteria"] = "set_acceptance_criteria"
    criteria: tuple[str, ...]


PatchOperation = Annotated[
    AddNode | UpdateNode | RemoveNode | SetAcceptanceCriteria,
    Field(discriminator="kind"),
]


class PlanPatch(_Record):
    task_id: str
    base_version: PlanVersion
    operations: tuple[PatchOperation, ...]


class PatchSubmission(_Record):
    principal_id: str
    request_id: str
    proposer_agent_ref: AgentRef | None = None
    patch: PlanPatch

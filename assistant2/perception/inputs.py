from dataclasses import dataclass
from datetime import datetime
from typing import Generic, TypeVar

from common.contracts import AgentRef, NeedsInput, PlanRef


Payload = TypeVar("Payload", covariant=True)


@dataclass(frozen=True)
class CliInput:
    text: str
    principal_id: str


@dataclass(frozen=True)
class CliPayload:
    text: str


@dataclass(frozen=True)
class IncomingRequest(Generic[Payload]):
    source: str
    principal_id: str
    request_id: str
    received_at: datetime
    payload: Payload
    agent_ref: AgentRef | None = None
    planning: PlanRef | NeedsInput | None = None

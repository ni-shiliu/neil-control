from collections.abc import Callable
from datetime import UTC, datetime
from typing import TypeVar
from uuid import uuid4

from .inputs import CliInput, CliPayload, IncomingRequest


Result = TypeVar("Result")


def build_input_dispatcher(
    *, submit: Callable[[IncomingRequest[object]], Result], get_thread_id: Callable[[], str] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> Callable[[CliInput], Result]:
    def dispatch(cli_input: CliInput) -> Result:
        request = IncomingRequest(
            source="cli",
            principal_id=cli_input.principal_id,
            request_id=str(uuid4()),
            received_at=datetime.now(UTC) if clock is None else clock().astimezone(UTC),
            payload=CliPayload(text=cli_input.text),
            thread_id=get_thread_id() if get_thread_id is not None else None,
        )
        return submit(request)

    return dispatch

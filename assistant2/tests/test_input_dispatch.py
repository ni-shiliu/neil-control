from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest


def test_dispatch_builds_and_submits_one_common_request():
    from perception.input_dispatch import build_input_dispatcher
    from perception.inputs import CliInput, CliPayload, IncomingRequest

    received = []
    receipt = {"accepted": True}

    def submit(request):
        received.append(request)
        return receipt

    dispatch = build_input_dispatcher(submit=submit)
    result = dispatch(CliInput(text="  你好  ", principal_id="local:42"))

    request, = received
    assert result is receipt
    assert isinstance(request, IncomingRequest)
    assert request.source == "cli"
    assert request.payload == CliPayload(text="  你好  ")
    assert request.principal_id == "local:42"
    assert request.request_id
    assert request.received_at.utcoffset() == timedelta(0)
    assert request.thread_id is None


def test_dispatch_reads_the_selected_thread_for_each_input():
    from perception.input_dispatch import build_input_dispatcher
    from perception.inputs import CliInput

    selected = iter(("chat-a", "chat-b", "chat-a"))
    dispatch = build_input_dispatcher(submit=lambda request: request, get_thread_id=lambda: next(selected))
    request = CliInput(text="继续", principal_id="local:42")
    first, second, third = [dispatch(request) for _ in range(3)]

    assert [item.thread_id for item in (first, second, third)] == ["chat-a", "chat-b", "chat-a"]
    assert len({first.request_id, second.request_id, third.request_id}) == 3


def test_dispatch_assigns_a_fresh_request_id_for_each_submission():
    from perception.input_dispatch import build_input_dispatcher
    from perception.inputs import CliInput

    dispatch = build_input_dispatcher(submit=lambda request: request)
    cli_input = CliInput(text="相同输入", principal_id="local:42")

    first = dispatch(cli_input)
    second = dispatch(cli_input)

    assert first.request_id != second.request_id


def test_dispatch_propagates_downstream_failure_after_one_submission():
    from perception.input_dispatch import build_input_dispatcher
    from perception.inputs import CliInput

    received = []

    def submit(request):
        received.append(request)
        raise RuntimeError("接收端不可用")

    dispatch = build_input_dispatcher(submit=submit)
    with pytest.raises(RuntimeError, match="接收端不可用"):
        dispatch(CliInput(text="你好", principal_id="local:42"))

    assert len(received) == 1


def test_old_incoming_request_construction_keeps_thread_optional():
    from common.contracts import AgentRef, PlanRef, WorkOrder
    from perception.inputs import CliPayload, IncomingRequest

    agent = AgentRef("assistant", "v1")
    plan = PlanRef("weekly-report", 1)
    order = WorkOrder("local:42", plan, "run-1", agent, "写周报", (), (), "整理并起草", ())
    request = IncomingRequest(
        "cli", "local:42", "req-1", datetime(2026, 12, 15, tzinfo=UTC), CliPayload("写周报"), agent, plan, order,
    )

    assert request.thread_id is None
    updated = replace(request, thread_id="chat-1")
    assert updated.thread_id == "chat-1"
    assert updated.agent_ref is agent
    assert updated.planning is plan
    assert updated.work_order is order
    assert replace(updated, thread_id=None) == request

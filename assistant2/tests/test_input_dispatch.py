from datetime import timedelta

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

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from perception.input_dispatch import build_input_dispatcher
from perception.inputs import CliInput, CliPayload, IncomingRequest


def build_catalog(*, selectable=True):
    from agents.catalog import AgentCatalog
    from agents.definition import AgentDefinition, ModelConfig, PromptDefinition, PromptRef
    from common.contracts import AgentRef

    ref = AgentRef("cli-assistant", "v1")
    other_ref = AgentRef("notes-assistant", "v1")
    prompt_ref = PromptRef("cli-system", "v1")
    definition = AgentDefinition(ref, "对话助手", ModelConfig(model="example-model", base_url="https://example.invalid"), prompt_ref)
    catalog = AgentCatalog(
        definitions=(definition, replace(definition, ref=other_ref, role="笔记助手")),
        prompts=(PromptDefinition(prompt_ref, "回答用户消息。"),),
        selectable_refs=(ref, other_ref) if selectable else (other_ref,),
    )
    return catalog, ref


def make_request():
    return IncomingRequest(
        source="cli",
        principal_id="local:42",
        request_id="request-001",
        received_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        payload=CliPayload(text="使用 notes-assistant v1 回答。"),
    )


def test_binds_only_agent_ref_and_returns_the_downstream_receipt():
    from agents.entry import build_agent_entry
    from common.contracts import OutgoingResponse, PlanRef

    catalog, ref = build_catalog()
    request = make_request()
    receipt = OutgoingResponse(
        request_id=request.request_id, planning=PlanRef("task-001", 1),
        execution_status="completed", reply="这是周报正文。",
    )
    received = []

    def submit(bound_request):
        received.append(bound_request)
        return receipt

    entry = build_agent_entry(catalog=catalog, routes={"cli": ref}, submit=submit)

    assert entry(request) is receipt
    assert received == [replace(request, agent_ref=ref)]
    assert request.agent_ref is None


def test_perception_dispatch_can_submit_to_the_agent_entry():
    from agents.entry import build_agent_entry

    catalog, ref = build_catalog()
    received = []
    entry = build_agent_entry(catalog=catalog, routes={"cli": ref}, submit=received.append)
    dispatch = build_input_dispatcher(submit=entry)

    dispatch(CliInput(text="  你好  ", principal_id="local:42"))

    request, = received
    assert request.agent_ref == ref
    assert request.source == "cli"
    assert request.payload.text == "  你好  "
    assert request.principal_id == "local:42"


@pytest.mark.parametrize("failure", ["source", "missing_version", "disabled_version"])
def test_selection_errors_are_distinct_and_stop_submission(failure):
    from agents.catalog import AgentDisabledError, AgentNotFoundError
    from agents.entry import AgentSourceNotConfiguredError, build_agent_entry

    catalog, ref = build_catalog(selectable=failure != "disabled_version")
    request = make_request()
    received = []
    if failure == "source":
        routes = {"cli": ref}
        request = replace(request, source="cron")
        error = AgentSourceNotConfiguredError
    elif failure == "missing_version":
        routes = {"cli": replace(ref, version="missing")}
        error = AgentNotFoundError
    else:
        routes = {"cli": ref}
        error = AgentDisabledError
    entry = build_agent_entry(catalog=catalog, routes=routes, submit=received.append)

    with pytest.raises(error):
        entry(request)

    assert received == []


def test_downstream_exception_is_returned_to_the_caller_without_retry():
    from agents.entry import build_agent_entry

    catalog, ref = build_catalog()
    request = make_request()
    received = []

    def submit(bound_request):
        received.append(bound_request)
        raise RuntimeError("接收端不可用")

    entry = build_agent_entry(catalog=catalog, routes={"cli": ref}, submit=submit)

    with pytest.raises(RuntimeError, match="接收端不可用"):
        entry(request)

    assert received == [replace(request, agent_ref=ref)]

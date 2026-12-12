from dataclasses import replace
from datetime import UTC, datetime

import pytest
from langchain_core.runnables import RunnableLambda

from agents.catalog import AgentCatalog
from agents.definition import AgentDefinition, ModelConfig, PromptDefinition, PromptRef
from common.contracts import AgentRef, NeedsInput, OutgoingResponse, PlanRef
from perception.inputs import CliPayload, IncomingRequest
from task_plan.app import configure_task_entry
from task_plan.contracts import PatchSubmission, PlanDraft, PlanningScope
from task_plan.planner import PlanningDecision
from task_plan.repository import SubmissionKey


@pytest.fixture
def task_app(tmp_path):
    db_path = tmp_path / "state" / "tasks.sqlite3"
    agent = AgentRef("cli-assistant", "v1")
    prompt = PromptRef("cli", "v1")
    catalog = AgentCatalog(
        definitions=(AgentDefinition(agent, "写作助手", ModelConfig(), prompt),),
        prompts=(PromptDefinition(prompt, "整理用户提供的记录。"),),
        selectable_refs=(agent,),
    )
    incoming = IncomingRequest(
        source="cli", principal_id="local:42", request_id="request-001",
        received_at=datetime(2026, 12, 12, tzinfo=UTC), agent_ref=agent,
        payload=CliPayload("周一发布了计划，请写本周周报。"),
    )
    draft = PlanDraft(
        objective="完成周报", acceptance_criteria=("包含本周成果",),
        nodes=({"node_id": "draft", "objective": "起草周报",
                "output": {"kind": "text", "description": "周报正文"},
                "acceptance_criteria": ("覆盖工作要点",)},),
    )
    prompts = []

    def configure(decision=PlanningDecision(kind="plan", draft=draft), **options):
        class PlanningModel:
            def with_structured_output(self, schema, *, method):
                def invoke(prompt_value):
                    prompts.append(prompt_value)
                    return decision

                return RunnableLambda(invoke)

        return configure_task_entry(catalog=catalog, make_model=lambda _: PlanningModel(), db_path=db_path, **options)

    return incoming, db_path, configure, prompts


def test_publishes_before_forwarding_one_request_and_returns_same_response(task_app):
    incoming, _, configure, _ = task_app
    forwarded = []

    def make_plan_receiver(repository):
        def receive(planned):
            assert isinstance(planned.planning, PlanRef)
            assert repository.get_plan(incoming.principal_id, planned.planning).nodes[0].node_id == "draft"
            response = OutgoingResponse(
                request_id=planned.request_id, planning=planned.planning,
                execution_status="completed", reply="这是周报正文。",
            )
            forwarded.append((planned, response))
            return response

        return receive

    result = configure(make_plan_receiver=make_plan_receiver)(incoming)

    (planned, expected), = forwarded
    assert planned == replace(incoming, planning=expected.planning)
    assert planned.payload is incoming.payload
    assert incoming.planning is None
    assert result is expected


def test_needs_input_skips_orchestration(task_app):
    incoming, db_path, configure, _ = task_app

    def unexpected_receive(_):
        pytest.fail("规划需要补充信息时不应调用编排")

    receive = configure(
        decision=PlanningDecision(kind="needs_input", question="本周工作记录在哪里？"),
        make_plan_receiver=lambda _: unexpected_receive,
    )

    assert receive(incoming) == OutgoingResponse(
        request_id=incoming.request_id, planning=NeedsInput("本周工作记录在哪里？"),
    )
    assert not db_path.parent.exists()


def test_replay_reuses_original_plan_after_downstream_failure(task_app):
    incoming, _, configure, prompts = task_app
    repositories = []
    forwarded = []

    def make_plan_receiver(repository):
        repositories.append(repository)

        def receive(planned):
            forwarded.append(planned)
            if len(forwarded) == 1:
                raise RuntimeError("编排暂时不可用")
            return OutgoingResponse(request_id=planned.request_id, planning=planned.planning, execution_status="waiting")

        return receive

    receive = configure(make_plan_receiver=make_plan_receiver)
    with pytest.raises(RuntimeError, match="编排暂时不可用"):
        receive(incoming)
    original_ref = forwarded[0].planning
    assert isinstance(original_ref, PlanRef)
    repository, = repositories
    patch = PatchSubmission(principal_id=incoming.principal_id, request_id="patch-001", patch={
        "task_id": original_ref.task_id, "base_version": 1,
        "operations": ({"kind": "set_acceptance_criteria", "criteria": ("标明出处",)},),
    })
    updated = repository.publish_patch(
        SubmissionKey(incoming.principal_id, patch.request_id, "patch", "patch-digest"), patch, scope=PlanningScope(),
    )
    assert updated.plan.ref.version == 2

    result = receive(incoming)

    assert result.planning == original_ref == PlanRef(updated.plan.ref.task_id, 1)
    assert forwarded == [replace(incoming, planning=original_ref)] * 2
    assert len(prompts) == 1
    assert len(repositories) == 1


def test_without_a_receiver_the_task_app_returns_the_existing_plan_response(task_app):
    incoming, _, configure, _ = task_app

    response = configure()(incoming)

    assert response.request_id == incoming.request_id
    assert response.task_plan.ref == response.planning
    assert response.execution_status is None

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from langchain_core.runnables import RunnableLambda

from common.contracts import AgentRef, NeedsInput, PlanRef
from perception.inputs import CliPayload, IncomingRequest
from task_plan.contracts import (
    InputRef,
    PatchSubmission,
    PlanDraft,
    PlanNode,
    PlanningScope,
    PlanPatch,
    ScopeItem,
    SetAcceptanceCriteria,
    StepOutput,
)
from task_plan.entry import InvalidTaskRequestError, build_patch_submit, build_task_submit
from task_plan.planner import PlanningDecision, PlanningError
from task_plan.repository import RequestConflictError, SqliteTaskPlanRepository, TaskNotAccessibleError
from task_plan.validation import PlanValidationError


def request(**changes):
    return replace(IncomingRequest(
        source="cli", principal_id="local:42", request_id="request-01",
        received_at=datetime(2026, 12, 11, tzinfo=UTC), payload=CliPayload(text="写一下本周周报"),
        agent_ref=AgentRef("cli-assistant", "v1"),
    ), **changes)


def decision(*, dependencies=()):
    node = PlanNode(
        node_id="collect", objective="收集已提供的工作记录", depends_on=dependencies,
        output=StepOutput(kind="notes", description="工作记录"), acceptance_criteria=("保留出处",),
    )
    return PlanningDecision(kind="plan", draft=PlanDraft(
        objective="写周报", nodes=(node,), acceptance_criteria=("结论有出处",),
    ))


@pytest.fixture
def harness(tmp_path):
    path = tmp_path / "state" / "tasks.sqlite3"
    repository = SqliteTaskPlanRepository(path)
    contexts = []

    def make_submit(*results):
        replies = iter(results)

        def planner(context):
            contexts.append(context)
            result = next(replies)
            if isinstance(result, BaseException):
                raise result
            return result

        return build_task_submit(
            repository, planner=RunnableLambda(planner),
            resolve_scope=lambda *_: PlanningScope(sources=(ScopeItem(id="weekly", description="工作记录"),)),
        )

    return path, repository, contexts, make_submit


def test_create_only_enriches_the_bound_request(harness):
    _, repository, contexts, make_submit = harness
    original = request()
    submit = make_submit(decision())

    outcome = submit.invoke(original)

    assert isinstance(outcome.planning, PlanRef)
    assert outcome == replace(original, planning=PlanRef(outcome.planning.task_id, 1))
    assert outcome.payload is original.payload
    assert original.planning is None
    assert repository.get_plan(original.principal_id, outcome.planning).nodes[0].node_id == "collect"
    assert repository.get_task(original.principal_id, outcome.planning.task_id).agent_ref == original.agent_ref
    assert contexts[0].scope.sources[0].id == "weekly"
    assert submit.invoke(replace(original, received_at=original.received_at + timedelta(seconds=1))) == replace(
        outcome, received_at=original.received_at + timedelta(seconds=1),
    )
    assert len(contexts) == 1
    with pytest.raises(RequestConflictError):
        submit.invoke(replace(original, payload=CliPayload(text="写月报")))


@pytest.mark.parametrize("changes", [
    {"agent_ref": None}, {"principal_id": " "}, {"request_id": ""}, {"payload": CliPayload(text="  ")},
    {"source": "other"}, {"planning": NeedsInput("资料在哪里？")}, {"payload": "正文"},
    {"received_at": datetime(2026, 12, 11)},
])
def test_invalid_input_skips_planning_and_storage(harness, changes):
    path, _, contexts, make_submit = harness
    with pytest.raises(InvalidTaskRequestError):
        make_submit().invoke(request(**changes))
    assert not contexts
    assert not path.parent.exists()


def test_needs_input_returns_a_copy_without_creating_storage(harness):
    path, _, contexts, make_submit = harness
    original = request()
    outcome = make_submit(PlanningDecision(kind="needs_input", question="周报资料在哪里？")).invoke(original)
    assert outcome == replace(original, planning=NeedsInput("周报资料在哪里？"))
    assert len(contexts) == 1
    assert not path.parent.exists()


def test_task_submit_canonicalizes_only_the_request_reference(harness):
    _, repository, contexts, make_submit = harness
    first = decision()
    collect, = first.draft.nodes
    source = InputRef(kind="source", ref="weekly")
    previous_output = InputRef(kind="node_output", ref="collect")
    reported_request = InputRef(kind="request", ref="user_message")
    prepare = collect.model_copy(update={"inputs": (source,)})
    draft = PlanNode(
        node_id="draft", objective="起草周报", depends_on=("collect",),
        inputs=(reported_request, previous_output), output=StepOutput(kind="text", description="周报"),
        acceptance_criteria=("覆盖记录",),
    )
    first = first.model_copy(update={"draft": first.draft.model_copy(update={"nodes": (prepare, draft)})})
    original = request()

    result = make_submit(first, first).invoke(original)

    stored = repository.get_plan(original.principal_id, result.planning)
    assert len(contexts) == 1
    assert stored.nodes[0].inputs == (source,)
    assert stored.nodes[1].inputs == (InputRef(kind="request", ref="text"), previous_output)
    assert draft.inputs == (reported_request, previous_output)


@pytest.mark.parametrize(("kind", "message"), [
    ("source", "未授权资料源"),
    ("node_output", "只能使用直接依赖节点的产出"),
])
def test_task_submit_keeps_validation_for_non_request_references(harness, kind, message):
    path, _, contexts, make_submit = harness
    initial = decision()
    node, = initial.draft.nodes
    inputs = (InputRef(kind="request", ref="user_message"), InputRef(kind=kind, ref="unknown"))
    node = node.model_copy(update={"inputs": inputs})
    bad = initial.model_copy(update={"draft": initial.draft.model_copy(update={"nodes": (node,)})})

    with pytest.raises(PlanValidationError, match=message):
        make_submit(bad, bad).invoke(request())

    assert len(contexts) == 2
    assert not path.parent.exists()


@pytest.mark.parametrize("first, provides_feedback", [
    (PlanningError("transient"), False), (PlanningError("invalid_output"), True),
    (decision(dependencies=("collect",)), True),
])
def test_internal_repair_preserves_scope_and_publishes_once(harness, first, provides_feedback):
    _, _, contexts, make_submit = harness
    original = request()
    submit = make_submit(first, decision())
    result = submit.invoke(original)
    assert isinstance(result.planning, PlanRef)
    assert result.planning.version == 1
    assert len(contexts) == 2
    assert contexts[1].request is original and contexts[1].scope == contexts[0].scope
    assert bool(contexts[1].validation_feedback) is provides_feedback
    assert submit.invoke(original).planning == result.planning
    assert len(contexts) == 2


@pytest.mark.parametrize("replies, expected", [
    ((PlanningError("transient"), decision(dependencies=("collect",))), PlanValidationError),
    ((PlanningError("invalid_output"), PlanningError("transient")), PlanningError),
    ((PlanningError("unavailable"),), PlanningError),
])
def test_terminal_planning_failure_never_initializes_db(harness, replies, expected):
    path, _, contexts, make_submit = harness
    with pytest.raises(expected):
        make_submit(*replies).invoke(request())
    assert len(contexts) == len(replies)
    assert not path.parent.exists()


def test_patch_publishes_v2_and_original_request_still_replays_v1(harness):
    _, repository, contexts, make_submit = harness
    original = request()
    submit = make_submit(decision())
    first = submit.invoke(original).planning
    assert isinstance(first, PlanRef)
    resolved = []

    def scope_for(principal, ref):
        resolved.append((principal, ref))
        return PlanningScope()

    apply = build_patch_submit(repository, resolve_scope=scope_for)
    change = PlanPatch(task_id=first.task_id, base_version=1, operations=(
        SetAcceptanceCriteria(criteria=("核对出处",)),
    ))
    with pytest.raises(TaskNotAccessibleError):
        apply.invoke(PatchSubmission(principal_id="local:99", request_id="change-01", patch=change,
                                     proposer_agent_ref=None))
    assert resolved == []
    submission = PatchSubmission(principal_id=original.principal_id, request_id="change-01", patch=change,
                                 proposer_agent_ref=None)
    updated = apply.invoke(submission)
    assert updated.plan.ref.version == 2
    assert updated.plan.acceptance_criteria == ("核对出处",)
    assert resolved == [(original.principal_id, original.agent_ref)]
    assert apply.invoke(submission).plan == updated.plan
    assert len(resolved) == 1
    assert submit.invoke(original).planning == first
    assert len(contexts) == 1

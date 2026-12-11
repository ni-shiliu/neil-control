from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError


NOW = datetime(2026, 12, 11, 4, 30, tzinfo=UTC)


def test_agent_binding_preserves_the_default_planning_value():
    from agents.entry import build_agent_entry
    from test_agent_entry import build_catalog, make_request

    catalog, agent_ref = build_catalog()
    request = make_request()
    bind = build_agent_entry(
        catalog=catalog, routes={"cli": agent_ref}, submit=lambda bound: bound
    )

    assert request.planning is None
    assert bind(request) == replace(request, agent_ref=agent_ref, planning=None)


@pytest.mark.parametrize("version", [True, False, 0, -1, "1", 1.0])
def test_plan_ref_requires_a_positive_integer_version(version):
    from common.contracts import PlanRef

    with pytest.raises(ValueError):
        PlanRef(task_id="report", version=version)


@pytest.fixture
def weekly_report():
    from task_plan.contracts import (
        InputRef,
        PlanDraft,
        PlanNode,
        PlanningScope,
        ScopeItem,
        StepOutput,
    )

    collect = PlanNode(
        node_id="collect",
        objective="收集工作记录",
        inputs=(InputRef(kind="source", ref="work-log"),),
        output=StepOutput(kind="records", description="工作记录和出处"),
        capabilities=("read-records",),
        acceptance_criteria=("每条记录附有出处。",),
    )
    summarize = PlanNode(
        node_id="summarize",
        objective="按项目汇总工作",
        depends_on=("collect",),
        inputs=(InputRef(kind="node_output", ref="collect"),),
        output=StepOutput(kind="summary", description="成果、阻塞和下一步"),
        acceptance_criteria=("每个项目都有进展摘要。",),
    )
    draft = PlanNode(
        node_id="draft",
        objective="起草周报",
        depends_on=("summarize",),
        inputs=(
            InputRef(kind="request", ref="text"),
            InputRef(kind="node_output", ref="summarize"),
        ),
        output=StepOutput(kind="report_draft", description="周报草稿"),
        acceptance_criteria=("覆盖本周成果和下周工作。",),
    )
    verify = PlanNode(
        node_id="verify",
        objective="核对事实",
        depends_on=("draft", "collect"),
        inputs=(
            InputRef(kind="node_output", ref="draft"),
            InputRef(kind="node_output", ref="collect"),
        ),
        output=StepOutput(kind="report", description="完成事实核对的周报"),
        acceptance_criteria=("关键结论可追溯到来源。",),
    )
    return (
        PlanDraft(
            objective="交付本周周报",
            nodes=(collect, summarize, draft, verify),
            acceptance_criteria=("周报中的事实有工作记录支持。",),
        ),
        PlanningScope(
            sources=(ScopeItem(id="work-log", description="本周工作记录"),),
            capabilities=(ScopeItem(id="read-records", description="读取工作记录"),),
        ),
    )


def test_weekly_report_validates_its_graph_and_authorized_scope(weekly_report):
    from task_plan.validation import validate_plan

    draft, scope = weekly_report
    assert validate_plan(draft.nodes, draft.acceptance_criteria, scope) is None


@pytest.mark.parametrize(
    ("dependencies", "message"),
    [
        (("collect", "collect"), "重复依赖"),
        (("untrusted-missing-node",), "未知节点"),
        (("summarize",), "自身"),
        (("draft", "collect"), "循环依赖"),
    ],
)
def test_graph_rejects_invalid_dependencies(weekly_report, dependencies, message):
    from task_plan.validation import PlanValidationError, validate_plan

    draft, scope = weekly_report
    collect, summarize, write, verify = draft.nodes
    changed = summarize.model_copy(update={"depends_on": dependencies, "inputs": ()})

    with pytest.raises(PlanValidationError, match=message) as error:
        validate_plan((collect, changed, write, verify), draft.acceptance_criteria, scope)

    assert "untrusted-missing-node" not in str(error.value)


def test_graph_rejects_empty_graph(weekly_report):
    from task_plan.validation import PlanValidationError, validate_plan

    draft, scope = weekly_report
    with pytest.raises(PlanValidationError, match="至少包含一个节点"):
        validate_plan((), draft.acceptance_criteria, scope)


def test_graph_rejects_duplicate_nodes(weekly_report):
    from task_plan.validation import PlanValidationError, validate_plan

    draft, scope = weekly_report
    with pytest.raises(PlanValidationError, match="节点 ID 重复"):
        validate_plan(draft.nodes + draft.nodes[:1], draft.acceptance_criteria, scope)


@pytest.mark.parametrize("criteria", [(), (" ",)])
def test_graph_requires_nonblank_plan_acceptance_criteria(weekly_report, criteria):
    from task_plan.validation import PlanValidationError, validate_plan

    draft, scope = weekly_report
    with pytest.raises(PlanValidationError, match="计划验收条件"):
        validate_plan(draft.nodes, criteria, scope)


@pytest.mark.parametrize("criteria", [(), (" ",)])
def test_graph_requires_nonblank_node_acceptance_criteria(weekly_report, criteria):
    from task_plan.validation import PlanValidationError, validate_plan

    draft, scope = weekly_report
    collect = draft.nodes[0].model_copy(update={"acceptance_criteria": criteria})

    with pytest.raises(PlanValidationError, match="节点验收条件"):
        validate_plan((collect, *draft.nodes[1:]), draft.acceptance_criteria, scope)


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("request", "请求输入"),
        ("source", "未授权资料源"),
        ("node_output", "直接依赖"),
    ],
)
def test_graph_rejects_invalid_input_references(weekly_report, kind, message):
    from task_plan.contracts import InputRef
    from task_plan.validation import PlanValidationError, validate_plan

    draft, scope = weekly_report
    collect, summarize, write, verify = draft.nodes
    ref = "summarize" if kind == "node_output" else "untrusted-value"
    changed = verify.model_copy(update={"inputs": (InputRef(kind=kind, ref=ref),)})

    with pytest.raises(PlanValidationError, match=message) as error:
        validate_plan((collect, summarize, write, changed), draft.acceptance_criteria, scope)

    assert ref not in str(error.value)


def test_graph_rejects_unauthorized_capability(weekly_report):
    from task_plan.validation import PlanValidationError, validate_plan

    draft, scope = weekly_report
    changed = draft.nodes[0].model_copy(update={"capabilities": ("untrusted-tool",)})

    with pytest.raises(PlanValidationError, match="未授权能力") as error:
        validate_plan((changed, *draft.nodes[1:]), draft.acceptance_criteria, scope)

    assert "untrusted-tool" not in str(error.value)


@pytest.mark.parametrize(
    ("field", "message"),
    [("node_id", "节点 ID"), ("objective", "节点目标"), ("output", "节点产出")],
)
def test_graph_requires_a_node_identifier_objective_and_output(weekly_report, field, message):
    from task_plan.contracts import StepOutput
    from task_plan.validation import PlanValidationError, validate_plan

    draft, scope = weekly_report
    value = StepOutput(kind="report", description=" ") if field == "output" else " "
    changed = draft.nodes[-1].model_copy(update={field: value})

    with pytest.raises(PlanValidationError, match=message):
        validate_plan((*draft.nodes[:-1], changed), draft.acceptance_criteria, scope)


@pytest.fixture
def initial_plan(weekly_report):
    from common.contracts import PlanRef
    from task_plan.contracts import TaskPlan

    draft, scope = weekly_report
    return (
        TaskPlan(
            ref=PlanRef(task_id="report", version=1),
            nodes=draft.nodes,
            acceptance_criteria=draft.acceptance_criteria,
            created_at=NOW,
        ),
        scope,
    )


def test_patch_validates_final_graph_and_preserves_base(initial_plan):
    from task_plan.contracts import (
        InputRef,
        PlanPatch,
        RemoveNode,
        SetAcceptanceCriteria,
        UpdateNode,
    )
    from task_plan.validation import apply_patch

    base, scope = initial_plan
    collect, summarize, draft, verify = base.nodes
    backup = base.model_dump_json()
    changed = draft.model_copy(update={
        "depends_on": ("collect",),
        "inputs": (InputRef(kind="node_output", ref="collect"),),
    })
    patch = PlanPatch(task_id="report", base_version=1, operations=(
        RemoveNode(node_id="summarize"),
        UpdateNode(node=changed),
        SetAcceptanceCriteria(criteria=("所有结论均已核对。",)),
    ))

    published = apply_patch(base, patch, scope=scope, created_at=NOW + timedelta(seconds=1))

    assert (published.ref.task_id, published.ref.version) == ("report", 2)
    assert published.nodes == (collect, changed, verify)
    assert published.nodes[1].inputs[0].ref == "collect"
    assert published.acceptance_criteria == ("所有结论均已核对。",)
    assert published.created_at == NOW + timedelta(seconds=1)
    assert base.model_dump_json() == backup


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("empty", "至少包含一个操作"),
        ("unchanged", "内容未变化"),
        ("remove_then_readd", "内容未变化"),
        ("add_existing", "已存在"),
        ("update_missing", "不存在"),
        ("remove_missing", "不存在"),
        ("dangling_dependency", "未知节点"),
        ("wrong_task", "目标任务"),
        ("wrong_version", "基准版本"),
    ],
)
def test_patch_rejects_invalid_operations(initial_plan, problem, message):
    from task_plan.contracts import AddNode, PlanPatch, RemoveNode, UpdateNode
    from task_plan.validation import PlanValidationError, apply_patch

    base, scope = initial_plan
    collect = base.nodes[0]
    new_node = collect.model_copy(update={"node_id": "untrusted-id"})
    operations = {
        "empty": (),
        "unchanged": (UpdateNode(node=collect),),
        "remove_then_readd": (RemoveNode(node_id="collect"), AddNode(node=collect)),
        "add_existing": (AddNode(node=collect),),
        "update_missing": (UpdateNode(node=new_node),),
        "remove_missing": (RemoveNode(node_id="untrusted-id"),),
        "dangling_dependency": (RemoveNode(node_id="collect"),),
        "wrong_task": (AddNode(node=new_node),),
        "wrong_version": (AddNode(node=new_node),),
    }
    patch = PlanPatch(
        task_id="other-report" if problem == "wrong_task" else "report",
        base_version=2 if problem == "wrong_version" else 1,
        operations=operations[problem],
    )

    with pytest.raises(PlanValidationError, match=message) as error:
        apply_patch(base, patch, scope=scope, created_at=NOW)

    assert "untrusted-id" not in str(error.value)


def test_plan_snapshot_round_trips_immutable_nodes_at_utc(initial_plan):
    from task_plan.contracts import TaskPlan

    base, _ = initial_plan
    payload = base.model_dump(mode="json")
    payload["created_at"] = NOW.astimezone(timezone(timedelta(hours=8))).isoformat()

    restored = TaskPlan.model_validate(payload)

    assert restored == base
    assert restored.created_at.tzinfo is UTC
    with pytest.raises(ValidationError):
        restored.nodes[0].objective = "改写已发布节点"


def test_plan_snapshot_rejects_naive_creation_time(initial_plan):
    from task_plan.contracts import TaskPlan

    base, _ = initial_plan
    with pytest.raises(ValidationError):
        TaskPlan.model_validate({**base.model_dump(), "created_at": NOW.replace(tzinfo=None)})


def test_plan_draft_rejects_nested_unknown_fields(weekly_report):
    from task_plan.contracts import PlanDraft

    draft, _ = weekly_report
    payload = draft.model_dump(mode="json")
    payload["nodes"][0]["output"]["unexpected"] = "unsupported"

    with pytest.raises(ValidationError):
        PlanDraft.model_validate(payload)


def test_patch_schema_uses_only_supported_operation_kinds():
    from task_plan.contracts import PlanPatch, RemoveNode

    payload = {
        "task_id": "report",
        "base_version": 1,
        "operations": [{"kind": "remove_node", "node_id": "collect"}],
    }
    patch = PlanPatch.model_validate(payload)
    assert patch.operations == (RemoveNode(node_id="collect"),)

    payload["operations"] = [{"kind": "execute", "node_id": "collect"}]
    with pytest.raises(ValidationError):
        PlanPatch.model_validate(payload)

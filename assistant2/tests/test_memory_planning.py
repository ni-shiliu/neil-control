import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from pydantic import PrivateAttr

from agents.decision import RequestDecision
from agents.definitions import load_agents
from agents.environment import ShellAccess
from common.contracts import NeedsInput, OutgoingResponse
from memory.checkpoints import open_memory_checkpoints
from memory.context import ContextBudgetError, ContextService, ModelBudget
from memory.notes import NoteStore
from memory.reading import MemoryReader
from memory.scope import MemoryPaths, resolve_scope
from memory.sessions import SessionDirectory
from memory.turns import ConversationStore, TurnConflictError
from memory.usage import UsageStore
from perception.inputs import CliPayload, IncomingRequest
from task_plan.app import configure_task_entry
from task_plan.contracts import PlanningScope
from task_plan.repository import RequestConflictError, SqliteTaskPlanRepository
from task_plan.validation import PlanValidationError


NOW = datetime(2026, 12, 15, tzinfo=UTC)
TEXT = "按之前的范围写周报"
PLAN = {"kind": "plan", "draft": {"objective": "写周报", "acceptance_criteria": ["列出结果"], "nodes": [{
    "node_id": "draft", "objective": "起草", "output": {"kind": "text", "description": "周报"},
    "inputs": [{"kind": "request", "ref": "会话摘要"}], "acceptance_criteria": ["基于原请求"],
}]}}


def unexpected(*_):
    pytest.fail("不应再次调用模型或派发")


class PlannerModel(GenericFakeChatModel):
    _inputs: list = PrivateAttr(default_factory=list)
    _results: list = PrivateAttr(default_factory=list)

    def with_structured_output(self, schema, *, method):
        return self | RunnableLambda(lambda msg: schema.model_validate_json(msg.text))

    def _generate(self, messages, *args, **kwargs):
        self._inputs.append(messages)
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        self.messages = iter([AIMessage(content=json.dumps(result), usage_metadata={
            "input_tokens": 7, "output_tokens": 3, "total_tokens": 10,
        })])
        return super()._generate(messages, *args, **kwargs)


@pytest.fixture
def planning(tmp_path, agent_settings):
    from memory.runtime import MemoryRuntime

    catalog, routes = load_agents(agent_settings)
    workspace = tmp_path / "workspace"
    scope = resolve_scope("local:42", workspace=workspace)
    paths = MemoryPaths(tmp_path / "data")
    directory = SessionDirectory(paths.sessions_db, clock=lambda: NOW)
    a, b = (directory.create(scope).thread_id for _ in range(2))
    reader = MemoryReader(paths=paths)
    rule = paths.rule_file(scope, level="project")
    rule.parent.mkdir(parents=True)
    rule.write_text("项目规则要求保留出处", encoding="utf-8")
    usage = UsageStore(paths.sessions_db)
    plan_db = tmp_path / "task" / "plans.sqlite3"
    execution_db = tmp_path / "execution" / "runs.sqlite3"

    def request(key, *, thread=a, text=TEXT):
        return IncomingRequest("cli", scope.principal_id, key, NOW, CliPayload(text), routes["cli"], thread_id=thread)

    with open_memory_checkpoints(paths.sessions_db) as saver:
        store = ConversationStore(directory)
        service = ContextService(store, reader, usage, recent_turns=1)
        runtime = MemoryRuntime(store, service, NoteStore(reader, clock=lambda: NOW), usage, workspace=workspace,
                                model_budget=ModelBudget(configured_limit=1000), estimate=lambda _: 100,
                                summarize=lambda *_: "旧范围：本周上线与验收")
        for thread, name, count in ((a, "A", 3), (b, "B", 1)):
            for n in range(count):
                old = request(f"{name}{n}", thread=thread, text=f"会话{name}材料{n}")
                store.complete(store.claim(scope, old), text=old.payload.text, response=OutgoingResponse(old.request_id, reply="已确认"))

        def entry(*results, limit=1000, multiplier=100, make_plan_receiver=None):
            from task_plan.planner import planning_prompt

            model = PlannerModel(messages=iter(()))
            model._results.extend(results)

            def prepare(context, force_shrink):
                def estimate(candidate):
                    messages = planning_prompt(candidate).to_messages()
                    assert messages[-1].text == TEXT
                    return 100 + multiplier * len(candidate.memory.recent_turns)

                return runtime.prepare_planning_context(context, budget=ModelBudget(configured_limit=limit),
                                                        estimate=estimate, force_shrink=force_shrink)

            receive = configure_task_entry(catalog=catalog, make_model=lambda _: model, db_path=plan_db,
                                           resolve_scope=lambda *_: PlanningScope(), prepare_memory=prepare,
                                           usage_for_request=runtime.usage_for_request, make_plan_receiver=make_plan_receiver)
            return receive, model._inputs

        yield runtime, store, usage, scope, a, b, request, entry, plan_db, execution_db, catalog


def run_turn(runtime, request, submit, get_receipt=unexpected):
    return runtime.handle_turn(request, decide=lambda *_: RequestDecision(kind="plan"), submit=submit,
                               get_receipt=get_receipt, system_prompt="已绑定 Agent 提示")


@pytest.mark.parametrize("mode", [ShellAccess.OFF, ShellAccess.CONFIRM])
def test_shell_plan_scope_follows_execution_mode(planning, mode):
    *_, request, _, plan_db, _, catalog = planning
    model = PlannerModel(messages=iter(()))
    decision = deepcopy(PLAN)
    decision["draft"]["nodes"][0]["capabilities"] = ["execute"]
    model._results.extend([decision, decision])
    receive = configure_task_entry(catalog=catalog, make_model=lambda _: model, db_path=plan_db,
                                   shell_access=mode)
    incoming = request("shell-scope", text="执行给定的 Shell 命令")
    if mode is ShellAccess.CONFIRM:
        response = receive(incoming)
        assert response.task_plan.nodes[0].capabilities == ("execute",)
        assert '"capabilities":[{"id":"execute"' in model._inputs[0][0].text
    else:
        with pytest.raises(PlanValidationError, match="未授权能力"):
            receive(incoming)
        assert '"capabilities":[]' in model._inputs[0][0].text and not plan_db.exists()


def test_planner_reads_bounded_context_and_keeps_request_text(planning):
    runtime, store, usage, scope, a, _, request, entry, plan_db, *_ = planning
    receive, prompts = entry({"kind": "needs_input", "question": "要覆盖哪几项？"}, limit=350)
    original = request("need")
    result = run_turn(runtime, original, receive)

    assert result.planning == NeedsInput("要覆盖哪几项？")
    assert not plan_db.exists()
    (messages,) = prompts
    prompt = "\n".join(message.text for message in messages)
    assert "项目规则要求保留出处" in prompt and "旧范围：本周上线与验收" in prompt
    assert "会话A材料2" in prompt and "会话A材料0" not in prompt and "会话B材料0" not in prompt
    assert messages[-1].text == TEXT and prompt.count(TEXT) == 1
    assert store.read(scope, a).turns[-1].text == TEXT
    assert usage.summarize(scope, a, request_id="need").total_tokens == 10

    receive, _ = entry(PLAN)
    result = run_turn(runtime, request("plan"), receive)
    assert result.task_plan.nodes[0].inputs[0].ref == "text"


@pytest.mark.parametrize("first_is_overflow", [False, True])
def test_planner_retry_preserves_context_and_counts_calls(planning, first_is_overflow):
    runtime, _, usage, scope, a, _, request, entry, *_ = planning
    bad = json.loads(json.dumps(PLAN))
    bad["draft"]["nodes"][0]["depends_on"] = ["absent"]
    receive, prompts = entry(ContextOverflowError("内部上下文详情") if first_is_overflow else bad, PLAN)
    response = run_turn(runtime, request("retry"), receive)
    assert response.task_plan.nodes[0].inputs[0].ref == "text"
    first, second = ("\n".join(message.text for message in messages) for messages in prompts)
    for prompt in (first, second):
        assert TEXT in prompt and "项目规则要求保留出处" in prompt and "会话A材料2" in prompt
    if first_is_overflow:
        assert "旧范围：本周上线与验收" in second
    else:
        assert "节点依赖引用了未知节点" in second
        assert "会话A材料0" in second
    assert usage.summarize(scope, a, request_id="retry").call_count == 2


@pytest.mark.parametrize("order", ["validation_then_overflow", "overflow_then_validation", "cannot_shrink"])
def test_planner_uses_one_shared_recovery_budget(planning, order):
    runtime, _, usage, scope, a, _, request, entry, *_ = planning
    invalid = json.loads(json.dumps(PLAN))
    invalid["draft"]["nodes"][0]["depends_on"] = ["missing"]
    overflow = ContextOverflowError("内部上下文详情")
    results = {"validation_then_overflow": (invalid, overflow),
               "overflow_then_validation": (overflow, invalid), "cannot_shrink": (overflow,)}[order]
    receive, prompts = entry(*results, multiplier=0 if order == "cannot_shrink" else 100)
    error = PlanValidationError if order == "overflow_then_validation" else ContextBudgetError
    with pytest.raises(error) as raised:
        run_turn(runtime, request("overflow"), receive)
    assert "内部上下文详情" not in str(raised.value)
    assert len(prompts) == len(results)
    assert usage.summarize(scope, a, request_id="overflow").call_count == len(results)


def test_planning_replay_skips_model_and_usage(planning):
    from memory.runtime import build_receipt_lookup
    from orchestration.app import configure_orchestration_entry

    runtime, store, usage, scope, a, b, request, entry, plan_db, execution_db, catalog = planning
    runs = []

    def execute(incoming):
        runs.append(incoming.work_order.run_id)
        return OutgoingResponse(incoming.request_id, planning=incoming.planning, run_id=runs[-1],
                                execution_status="completed", reply="原周报")

    def receiver(repository):
        return configure_orchestration_entry(get_task=repository.get_task, get_plan=repository.get_plan,
                                             db_path=execution_db, receive_harness=execute)

    receive, prompts = entry(PLAN, make_plan_receiver=receiver)
    request_a = request("published")

    def crash_after_dispatch(incoming):
        receive(incoming)
        raise RuntimeError("模拟 Agent 结算前退出")

    with pytest.raises(RuntimeError, match="结算前"):
        run_turn(runtime, request_a, crash_after_dispatch)

    repository = SqliteTaskPlanRepository(plan_db)
    lookup = build_receipt_lookup(repository, db_path=execution_db)
    assert repository.find_published_ref(scope.principal_id, request_a.request_id, replace(request_a.agent_ref, version="other")) is None
    with pytest.raises(TurnConflictError):
        runtime.handle_turn(replace(request_a, thread_id=b), decide=unexpected, submit=unexpected, get_receipt=unexpected)
    recovered = runtime.handle_turn(request_a, decide=unexpected, submit=unexpected, get_receipt=lookup)
    assert recovered.reply == "原周报" and recovered.run_id == runs[0]
    assert runtime.handle_turn(request_a, decide=unexpected, submit=unexpected, get_receipt=unexpected) == recovered
    assert store.read(scope, a).turns[-1].response == recovered
    assert len(runs) == len(prompts) == usage.summarize(scope, a, request_id="published").call_count == 1

    reopened = configure_task_entry(catalog=catalog, make_model=unexpected, db_path=plan_db,
                                    memory_context=unexpected, usage_for_request=unexpected)
    assert reopened(request_a).planning == recovered.planning
    with pytest.raises(RequestConflictError):
        reopened(replace(request_a, thread_id=b))


def test_published_plan_without_dispatch_stays_pending_on_agent_replay(planning):
    from memory.runtime import build_receipt_lookup

    runtime, store, usage, scope, a, _, request, entry, plan_db, execution_db, _ = planning
    receive, prompts = entry(PLAN)
    incoming = request("published-only")
    before = store.read(scope, a)

    def crash_after_publish(bound):
        assert receive(bound).planning is not None
        raise RuntimeError("模拟发布后尚未派发")

    with pytest.raises(RuntimeError, match="尚未派发"):
        run_turn(runtime, incoming, crash_after_publish)
    lookup = build_receipt_lookup(SqliteTaskPlanRepository(plan_db), db_path=execution_db)
    waiting = runtime.handle_turn(incoming, decide=unexpected, submit=unexpected, get_receipt=lookup)
    assert "待核对" in waiting.reply
    assert not execution_db.parent.exists()
    assert store.read(scope, a) == before
    assert len(prompts) == usage.summarize(scope, a, request_id=incoming.request_id).call_count == 1

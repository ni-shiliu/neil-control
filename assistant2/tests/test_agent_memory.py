import json
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from agents import definitions
from agents.decision import RequestDecision
from agents.entry import receive
from common.contracts import AgentRef, NeedsInput, OutgoingResponse
from memory.checkpoints import open_memory_checkpoints
from memory.context import ContextBudgetError, ContextService, ModelBudget
from memory.notes import NoteCandidate, NoteStore
from memory.reading import MemoryReader
from memory.scope import MemoryPaths, resolve_scope
from memory.sessions import SessionDirectory
from memory.turns import ConversationStore, TurnConflictError
from memory.usage import UsageStore
from perception.inputs import CliPayload, IncomingRequest


NOW = datetime(2026, 12, 15, tzinfo=UTC)
AGENT = AgentRef("cli-assistant", "v1")
SOURCE = "今后的周报请先写结论，细节放到后面。"


@pytest.fixture
def memory_session(tmp_path):
    paths = MemoryPaths(tmp_path / "data")
    workspace = tmp_path / "workspace"
    scope = resolve_scope("local:42", workspace=workspace)
    directory = SessionDirectory(paths.sessions_db, clock=lambda: NOW)
    a, b = (directory.create(scope).thread_id for _ in range(2))
    reader = MemoryReader(paths=paths)
    notes = NoteStore(reader, clock=lambda: NOW)
    usage = UsageStore(paths.sessions_db)

    def request(request_id, *, text=SOURCE, thread=a, bound=True):
        return IncomingRequest("cli", scope.principal_id, request_id, NOW, CliPayload(text),
                               AGENT if bound else None, thread_id=thread)

    @contextmanager
    def open_runtime(*, estimate=None, summarize=None, note_store=notes):
        from memory.runtime import MemoryRuntime

        with open_memory_checkpoints(paths.sessions_db):
            store = ConversationStore(directory)
            context = ContextService(store, reader, usage, recent_turns=1)
            runtime = MemoryRuntime(store, context, note_store, usage, workspace=workspace,
                                    model_budget=ModelBudget(configured_limit=1000),
                                    estimate=estimate or (lambda ctx: 200 + 100 * len(ctx.recent_turns)),
                                    summarize=summarize or _unexpected)
            yield store, runtime

    return paths, scope, a, b, notes, usage, request, open_runtime


def _unexpected(*_):
    pytest.fail("不应调用此入口")


def _candidate(*, evidence="周报请先写结论"):
    return NoteCandidate("weekly", "user", "周报格式", "周报使用结论优先的格式。",
                         evidence=evidence, durable=True)


def _recorded_model_outputs(*outputs):
    """用真实 LangChain 模型回调和结构化解析边界，替代供应商调用。"""
    class DecisionModel(GenericFakeChatModel):
        def with_structured_output(self, schema, *, method):
            assert method == "function_calling"
            return self | RunnableLambda(lambda msg: schema.model_validate_json(msg.text))

    return DecisionModel(messages=iter(AIMessage(content=json.dumps(output, ensure_ascii=False), usage_metadata={
        "input_tokens": 17, "output_tokens": 5, "total_tokens": 22,
    }) for output in outputs))


def test_default_agent_import_does_not_require_memory_checkpointer():
    result = subprocess.run([sys.executable, "-c", """
import sys
sys.modules['langgraph.checkpoint.sqlite'] = None
from agents.definitions import configure_agents_entry
"""], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_direct_reply_reads_only_selected_thread_and_records_turn(memory_session, monkeypatch, agent_settings):
    paths, scope, a, b, notes, usage, request, open_runtime = memory_session
    rule = paths.rule_file(scope, level="project")
    rule.parent.mkdir(parents=True)
    rule.write_text("项目交付规则", encoding="utf-8")
    notes.apply(scope, notes.validate(scope, candidate=_candidate(), source_text=SOURCE))
    model = _recorded_model_outputs({"kind": "reply", "reply": "按之前的约定。"})
    prompts = []
    invoke = model._generate

    def observe(messages, *args, **kwargs):
        prompts.append(tuple(messages))
        return invoke(messages, *args, **kwargs)

    monkeypatch.setattr(type(model), "_generate", lambda self, messages, *a, **kw: observe(messages, *a, **kw))
    monkeypatch.setattr(definitions, "build_model_client", lambda *_, **__: model)

    with open_runtime() as (store, runtime):
        for thread, marker in ((a, "会话A独有"), (b, "会话B独有")):
            old = request(f"old-{thread}", text=marker, thread=thread)
            store.complete(store.claim(scope, old), text=marker, response=OutgoingResponse(old.request_id, reply="收到"))
        definitions.configure_agents_entry(memory_runtime=runtime, task_receive=_unexpected, get_receipt=_unexpected)
        incoming = request("new", text="周报格式是什么？", bound=False)
        answer = receive(incoming)
        assert answer.reply == "按之前的约定。"
        assert receive(incoming) == answer
        assert [turn.response.request_id for turn in store.read(scope, a).turns] == [f"old-{a}", "new"]
        assert len(store.read(scope, b).turns) == 1
        with pytest.raises(TurnConflictError):
            receive(replace(incoming, thread_id=b))

    (messages,) = prompts
    text = "\n".join(message.text for message in messages)
    assert "测试提示词 {literal}" in text and "项目交付规则" in text
    assert "会话A独有" in text and "会话B独有" not in text
    assert "周报使用结论优先的格式" in text
    assert text.count(incoming.payload.text) == 1
    assert usage.summarize(scope, a, request_id="new").total_tokens == 22
    assert usage.summarize(scope, b).call_count == 0


def test_needs_input_is_saved_using_same_finalizer(memory_session):
    _, scope, a, b, _, _, request, open_runtime = memory_session
    incoming = request("plan", text="写上周周报")
    receipt = OutgoingResponse("plan", planning=NeedsInput("请给出上周的工作记录。"))
    calls = []

    with open_runtime() as (store, runtime):
        def submit(bound):
            calls.append(bound)
            assert bound is incoming
            assert runtime.read_for_request(bound, stage="planning").text == incoming.payload.text
            projected = runtime.read_for_request(bound, stage="planning", budget=ModelBudget(configured_limit=300),
                                                 estimate=lambda _: 150)
            assert projected.diagnostics.stage == "planning"
            assert projected.diagnostics.input_budget == 300
            with pytest.raises(TurnConflictError):
                runtime.read_for_request(replace(bound, thread_id=b), stage="planning")
            with pytest.raises(TurnConflictError):
                runtime.read_for_request(replace(bound, payload=CliPayload("一下其他资料")), stage="planning")
            return receipt

        response = runtime.handle_turn(incoming, decide=lambda *_: RequestDecision(kind="plan"), submit=submit,
                                       get_receipt=_unexpected)
        assert response is receipt
        assert store.read(scope, a).turns[0].response == receipt
        with pytest.raises(TurnConflictError):
            runtime.read_for_request(incoming, stage="planning")
        assert runtime.handle_turn(incoming, decide=_unexpected, submit=_unexpected, get_receipt=_unexpected) == receipt
    assert calls == [incoming]


def test_pending_request_only_looks_up_old_receipt(memory_session):
    _, scope, thread, _, _, usage, request, open_runtime = memory_session
    incoming = request("dispatched")
    receipt = OutgoingResponse(incoming.request_id, reply="恢复的下游回执")
    looked_up = []

    with open_runtime() as (store, runtime):
        store.claim(scope, incoming)
        waiting = runtime.handle_turn(incoming, decide=_unexpected, submit=_unexpected, get_receipt=lambda _: None)
        assert "待核对" in waiting.reply
        assert store.read(scope, thread).turns == ()

        def lookup(prior):
            looked_up.append(prior.request_id)
            return receipt

        assert runtime.handle_turn(incoming, decide=_unexpected, submit=_unexpected, get_receipt=lookup) is receipt
        assert runtime.handle_turn(incoming, decide=_unexpected, submit=_unexpected, get_receipt=_unexpected) == receipt
        turn, = store.read(scope, thread).turns
        assert turn.response == receipt
    assert looked_up == [incoming.request_id]
    assert usage.summarize(scope, thread).call_count == 0


@pytest.mark.parametrize("evidence", ["周报请先写结论", "工具中发现一条新规则"])
def test_note_is_written_after_turn_and_replay_is_idempotent(memory_session, monkeypatch, evidence):
    paths, scope, a, _, notes, _, request, open_runtime = memory_session
    incoming = request("note")
    applied = []
    real_apply = notes.apply
    topic = paths.topic_file(scope, level="project", note_id="weekly")

    with open_runtime() as (store, runtime):
        def observe(owner, pending):
            assert store.read(scope, a).turns[0].response.memory_notice == "记忆待补写。"
            assert not topic.exists()
            applied.append(pending)
            return real_apply(owner, pending)

        monkeypatch.setattr(notes, "apply", observe)
        reply = runtime.handle_turn(incoming, decide=lambda *_: RequestDecision(kind="reply", reply="记住了。",
                                                                                 note_candidate=_candidate(evidence=evidence)),
                                    submit=_unexpected, get_receipt=_unexpected)
        assert runtime.handle_turn(incoming, decide=_unexpected, submit=_unexpected, get_receipt=_unexpected) == reply
        assert len(store.read(scope, a).turns) == 1
        assert reply.reply is None
        assert reply.memory_notice == ("记忆已保存。用 /memory show project weekly 查看。"
                                       if evidence in SOURCE else "记忆未保存。")

    assert len(applied) == (1 if evidence in SOURCE else 0)
    assert topic.exists() == bool(applied)
    if applied:
        assert "revision: 1" in topic.read_text(encoding="utf-8")


@pytest.mark.parametrize("recover_with_new_turn", [False, True])
def test_note_failure_keeps_reply_and_durable_retry_intent(memory_session, monkeypatch, recover_with_new_turn):
    paths, scope, a, _, notes, _, request, open_runtime = memory_session
    incoming = request("note")
    real_apply = notes.apply
    ids = []

    def fail_once(owner, pending):
        ids.append(pending.candidate_id)
        if len(ids) == 1:
            raise OSError("临时写入故障")
        return real_apply(owner, pending)

    monkeypatch.setattr(notes, "apply", fail_once)
    with open_runtime() as (store, runtime):
        reply = runtime.handle_turn(incoming, decide=lambda *_: RequestDecision(kind="reply", reply="已收到。",
                                                                                 note_candidate=_candidate()),
                                    submit=_unexpected, get_receipt=_unexpected)
        recorded, = store.pending_notes(store.claim(scope, incoming))
        assert reply.memory_notice == "记忆待补写。"
        assert ids == [recorded.candidate_id]
    with open_runtime() as (store, runtime):
        if recover_with_new_turn:
            runtime.handle_turn(request("next"), decide=lambda *_: RequestDecision(kind="reply", reply="继续。"),
                                submit=_unexpected, get_receipt=_unexpected)
            assert ids == [recorded.candidate_id] * 2
        recovered = runtime.handle_turn(incoming, decide=_unexpected, submit=_unexpected, get_receipt=_unexpected)
        assert recovered.reply == reply.reply and "记忆已保存" in recovered.memory_notice
        assert len(store.read(scope, a).turns) == 1 + recover_with_new_turn
        assert store.pending_notes(store.claim(scope, incoming)) == ()
    assert ids == [recorded.candidate_id] * 2
    assert "revision: 1" in paths.topic_file(scope, level="project", note_id="weekly").read_text(encoding="utf-8")


def test_remembering_without_candidate_does_not_claim_a_write(memory_session):
    paths, scope, _, _, _, _, request, open_runtime = memory_session
    with open_runtime() as (_, runtime):
        incoming = request("missing-candidate")
        response = runtime.handle_turn(
            incoming, decide=lambda *_: RequestDecision(kind="reply", reply="我已经记住了。", memory_intent=True),
            submit=_unexpected, get_receipt=_unexpected,
        )
        assert response.memory_notice == "记忆未保存。" and response.reply is None
        assert runtime.handle_turn(incoming, decide=_unexpected, submit=_unexpected, get_receipt=_unexpected) == response
    assert not paths.index_file(scope, level="project").exists()


def test_explicit_memory_is_available_to_agent_in_a_new_session(memory_session):
    _, scope, _, new_thread, notes, _, request, open_runtime = memory_session
    note_id = notes.remember(scope, level="user", text="周报采用风险优先格式")

    def decide(value, _config):
        assert any(note.entry.note_id == note_id and note.body == "周报采用风险优先格式"
                   for note in value.context.notes)
        return RequestDecision(kind="reply", reply="按风险优先格式处理。")

    with open_runtime() as (_, runtime):
        response = runtime.handle_turn(request("recall", text="周报用什么格式？", thread=new_thread),
                                       decide=decide, submit=_unexpected, get_receipt=_unexpected)
    assert response.reply == "按风险优先格式处理。"


@pytest.mark.parametrize("can_shrink,second_overflow", [(False, False), (True, False), (True, True)])
def test_decision_overflow_is_retried_only_after_smaller_input(memory_session, monkeypatch, can_shrink, second_overflow):
    from agents.decision import build_request_decider

    _, scope, a, _, _, usage, request, open_runtime = memory_session
    incoming = request("overflow")
    sizes = []
    model = _recorded_model_outputs({"kind": "reply", "reply": "缩小后回复"})
    invoke = model._generate

    def generate(self, messages, *args, **kwargs):
        if len(sizes) == 1 or second_overflow:
            raise ContextOverflowError("供应商错误详情")
        return invoke(messages, *args, **kwargs)

    monkeypatch.setattr(type(model), "_generate", generate)
    decider = build_request_decider(model, system_prompt="测试提示词")

    def decide(payload, config):
        sizes.append(payload.context.diagnostics.estimated_input_tokens)
        return decider.invoke(payload, config=config)

    with open_runtime(summarize=lambda *_: "压缩后的历史") as (store, runtime):
        if can_shrink:
            for n in range(3):
                old = request(f"old-{n}")
                store.complete(store.claim(scope, old), text=old.payload.text, response=OutgoingResponse(old.request_id, reply="旧回复"))
        before = store.read(scope, a)
        if can_shrink and not second_overflow:
            reply = runtime.handle_turn(incoming, decide=decide, submit=_unexpected, get_receipt=_unexpected)
            assert reply.reply == "缩小后回复"
        else:
            with pytest.raises(ContextBudgetError, match="缩小") as error:
                runtime.handle_turn(incoming, decide=decide, submit=_unexpected, get_receipt=_unexpected)
            assert "供应商错误详情" not in str(error.value)
            *previous, failed = store.read(scope, a).turns
            assert tuple(previous) == before.turns
            assert failed.text == incoming.payload.text
            assert failed.response.execution_status == "failed"
            assert failed.response.execution_reason == f"意图判断失败。{error.value}"
            assert store.claim(scope, request("following")).status == "new"
    assert sizes == ([500, 300] if can_shrink else [200])
    assert usage.summarize(scope, a, request_id="overflow").call_count == len(sizes)

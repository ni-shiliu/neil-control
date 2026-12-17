from dataclasses import replace
from datetime import UTC, datetime

import pytest
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage

from agents.decision import RequestDecision
from agents.environment import ShellAccess
from common.contracts import AgentRef, OutgoingResponse, PlanRef, WorkOrder
from fake_model import tool_call
from harness.app import configure_harness_entry
from memory.checkpoints import execution_checkpoint_key, open_memory_checkpoints
from memory.context import ContextService, ModelBudget
from memory.notes import NoteStore
from memory.reading import MemoryReader
from memory.runtime import MemoryRuntime
from memory.scope import MemoryPaths, resolve_scope
from memory.sessions import SessionDirectory
from memory.turns import ConversationStore, ConversationSummary
from memory.usage import UsageStore
from perception.inputs import CliPayload, IncomingRequest


NOW = datetime(2026, 12, 15, tzinfo=UTC)
AGENT = AgentRef("cli-assistant", "v1")
PLAN = PlanRef("weekly", 1)


def observed(text, **kwargs):
    return AIMessage(content=text, usage_metadata={"input_tokens": 20, "output_tokens": 5, "total_tokens": 25}, **kwargs)


@pytest.fixture
def session(tmp_path):
    paths = MemoryPaths(tmp_path / "data")
    workspace = tmp_path / "workspace"
    scope = resolve_scope("local:42", workspace=workspace)
    directory = SessionDirectory(paths.sessions_db, clock=lambda: NOW)
    threads = tuple(directory.create(scope).thread_id for _ in range(2))
    reader = MemoryReader(paths=paths)
    rule = paths.rule_file(scope, level="project")
    rule.parent.mkdir(parents=True)
    rule.write_text("项目规则：核对全部交付", encoding="utf-8")
    usage = UsageStore(paths.sessions_db)

    def request(key, thread):
        return IncomingRequest("cli", scope.principal_id, key, NOW, CliPayload("写周报"), AGENT, thread_id=thread)

    with open_memory_checkpoints(paths.sessions_db) as saver:
        store = ConversationStore(directory)
        runtime = MemoryRuntime(store, ContextService(store, reader, usage, recent_turns=1), NoteStore(reader, clock=lambda: NOW),
                                usage, workspace=workspace, model_budget=ModelBudget(configured_limit=1000),
                                estimate=lambda _: 50, summarize=lambda *_: pytest.fail("Run 整理不能调用会话摘要"))
        for i, thread in enumerate(threads):
            original = request(f"history-{i}", thread)
            store.complete(store.claim(scope, original), text=original.payload.text,
                           response=OutgoingResponse(original.request_id, reply="会话事实"))
            history = store.read(scope, thread)
            assert store.save_summary(scope, thread, expected_revision=history.revision, summary=ConversationSummary(
                f"会话 {i} 的摘要", (history.turns[0].sequence,), history.revision + 1,
            ))

        def assemble(*, budget=300, estimate=None, summarize=None):
            from memory.execution import ExecutionMemory

            return ExecutionMemory(
                usage, workspace=workspace, read_context=lambda req: runtime.read_for_request(req, stage="execution"),
                model_budget=ModelBudget(configured_limit=budget), token_counter=estimate or (lambda messages, **_: 30),
                summarize=summarize or (lambda *_: pytest.fail("不应生成 Run 摘要")),
            )

        def execute(graph, memory, *, key="request", thread=threads[0], run_id="run-a"):
            receive = configure_harness_entry(get_built_agent={graph.ref: graph.graph}.__getitem__, execution_memory=memory)
            order = WorkOrder(scope.principal_id, PLAN, run_id, AGENT, "生成周报", ("来源须可追溯",),
                              (("材料", "本周交付"),), "整理记录再核对", ("列出结果",))
            return runtime.handle_turn(request(key, thread), decide=lambda *_: RequestDecision(kind="plan"),
                                       submit=lambda req: receive(replace(req, planning=PLAN, work_order=order)),
                                       get_receipt=lambda _: None)

        yield paths, scope, threads, store, usage, saver, assemble, execute


def _config(run_id):
    return {"configurable": {"thread_id": execution_checkpoint_key(run_id)}}


def test_harness_uses_existing_agent_once_with_persistent_run_state(session, prepared_deep_agent):
    paths, scope, threads, _, usage, saver, assemble, execute = session
    memory = assemble()
    prepared = prepared_deep_agent([
        tool_call("read_file", {"file_path": "/skills/harness-test/records.md"}, "records"),
        observed("已完成核对。"), observed("第二段会话。"),
    ], checkpointer=saver, execution_memory=memory)
    assert execute(prepared, memory).reply == "已完成核对。"
    (_, config, _), = prepared.calls
    assert config == _config("run-a")
    assert prepared.invoke_options[0]["durability"] == "sync"
    second = prepared.model.model_inputs[1]
    tool, = [msg for msg in second if isinstance(msg, ToolMessage)]
    assert tool.tool_call_id == "records" and "编排验收已完成" in tool.text
    assert "task" not in prepared.model.bound_tools
    assert execute(prepared, memory, key="another", thread=threads[1], run_id="run-b").reply == "第二段会话。"
    with open_memory_checkpoints(paths.sessions_db) as reopened:
        observer = prepared_deep_agent([], checkpointer=reopened, execution_memory=memory)
        a = observer.graph.get_state(_config("run-a")).values
        b = observer.graph.get_state(_config("run-b")).values
        assert a["messages"][-1].text == "已完成核对。"
        assert b["messages"][-1].text == "第二段会话。"
        assert reopened.conn.execute("SELECT COUNT(*) FROM checkpoints WHERE thread_id LIKE 'conversation:%'").fetchone() == (0,)
        assert not observer.model.model_inputs and not observer.calls
    assert usage.summarize(scope, threads[0], request_id="request").call_count == 2
    assert usage.summarize(scope, threads[1], request_id="another").total_tokens == 25


@pytest.mark.parametrize("summary_fails", [False, True])
def test_large_tool_result_compacts_only_run_history(session, prepared_deep_agent, summary_fails):
    import sqlite3
    from contextlib import closing

    paths, scope, threads, store, usage, saver, assemble, execute = session
    observed_estimates = []

    def estimate(messages, *, tools=None):
        if tools:
            observed_estimates.append((messages, tools))
        return 30 + sum((140 if "大量记录" in msg.text else 40) for msg in messages if isinstance(msg, ToolMessage))

    summary_model = GenericFakeChatModel(messages=iter([observed("Run 摘要：早期记录已经核对")]))
    summary_sources = []

    def summarize(source, config):
        summary_sources.extend(source)
        if summary_fails:
            raise TimeoutError("摘要服务临时不可用")
        return summary_model.invoke(source, config=config).text

    memory = assemble(budget=230, estimate=estimate, summarize=summarize)
    prepared = prepared_deep_agent([
        tool_call("read_file", {"file_path": "/skills/harness-test/large.md"}, "large"),
        tool_call("read_file", {"file_path": "/skills/harness-test/records.md"}, "recent"),
        observed("完成。"),
    ], checkpointer=saver, execution_memory=memory)
    (prepared.records_dir / "large.md").write_text("大量记录\n" * 700, encoding="utf-8")
    before = store.read(scope, threads[0]).summary
    assert execute(prepared, memory).reply == "完成。"
    assert len(prepared.calls) == 1
    assert summary_sources and any(isinstance(msg, ToolMessage) and msg.tool_call_id == "large" for msg in summary_sources), [
        [(msg.type, msg.text[:80]) for msg in messages] for messages in prepared.model.model_inputs
    ]
    assert all("整理记录再核对" not in msg.text and "项目规则" not in msg.text for msg in summary_sources)
    final = prepared.model.model_inputs[-1]
    final_text = "\n".join(msg.text for msg in final)
    assert all(text in final_text for text in ("整理记录再核对", "项目规则", "会话 0 的摘要", "来源须可追溯"))
    assert any(isinstance(msg, ToolMessage) and msg.tool_call_id == "recent" for msg in final)
    assert any(isinstance(msg, AIMessage) and any(call["id"] == "recent" for call in msg.tool_calls) for msg in final)
    assert any(tools and "整理记录再核对" in "\n".join(msg.text for msg in messages)
               for messages, tools in observed_estimates)
    values = prepared.graph.get_state(_config("run-a")).values
    if summary_fails:
        assert "_summarization_event" not in values
        assert "大量记录" in final_text
    else:
        assert "Run 摘要" in values["_summarization_event"]["summary_message"].text
        assert "/run-memory/conversation_history/" in final_text
        assert any(path.startswith("/conversation_history/") for path in values["files"])
    assert store.read(scope, threads[0]).summary == before
    assert usage.summarize(scope, threads[0], request_id="request").call_count == (3 if summary_fails else 4)
    with closing(sqlite3.connect(paths.sessions_db)) as conn:
        expected = [("execution", 3)]
        if not summary_fails:
            expected.append(("run_summary", 1))
        assert conn.execute("SELECT stage, COUNT(*) FROM model_usage GROUP BY stage ORDER BY stage").fetchall() == expected


@pytest.mark.parametrize("reducible,second_overflow", [(True, False), (True, True), (False, False)])
def test_overflow_retry_stays_inside_one_graph_invocation(session, prepared_deep_agent, monkeypatch, reducible, second_overflow):
    _, _, _, _, _, saver, assemble, execute = session
    memory = assemble(estimate=lambda messages, **_: 20 + sum(len(msg.text) // 100 for msg in messages))
    prepared = prepared_deep_agent([
        tool_call("read_file", {"file_path": "/skills/harness-test/large.md"}, "large"), observed("重试完成。"),
    ], checkpointer=saver, execution_memory=memory)
    (prepared.records_dir / "large.md").write_text("材料比较长\n" * 900, encoding="utf-8")
    generate = prepared.model._generate
    actual = []

    def outcome(self, messages, *args, **kwargs):
        actual.append(messages)
        if len(actual) == (2 if reducible else 1) or second_overflow and len(actual) == 3:
            raise ContextOverflowError("供应商输入详情")
        return generate(messages, *args, **kwargs)

    monkeypatch.setattr(type(prepared.model), "_generate", outcome)
    reply = execute(prepared, memory)
    assert len(prepared.calls) == 1
    if reducible:
        assert len(actual) == 3
        original, = [msg for msg in actual[1] if isinstance(msg, ToolMessage)]
        smaller, = [msg for msg in actual[2] if isinstance(msg, ToolMessage)]
        assert len(smaller.text) < len(original.text) and smaller.tool_call_id == original.tool_call_id
    else:
        assert len(actual) == 1
    if not reducible or second_overflow:
        assert reply.execution_status == "failed" and reply.run_id == "run-a"
        assert "缩小" in reply.execution_reason
    else:
        assert reply.reply == "重试完成。"


def test_persistent_graph_honors_approval_without_executing(session, prepared_deep_agent, monkeypatch):
    from deepagents.backends.local_shell import LocalShellBackend

    paths, _, _, _, _, saver, assemble, execute = session
    monkeypatch.setattr(LocalShellBackend, "execute", lambda *_: pytest.fail("待审批时不得执行工具"))
    memory = assemble()
    prepared = prepared_deep_agent([tool_call("execute", {"command": "echo should-wait"}, "approve")],
                                   shell_access=ShellAccess.CONFIRM, checkpointer=saver, execution_memory=memory)
    assert execute(prepared, memory).execution_status == "waiting"
    with open_memory_checkpoints(paths.sessions_db) as reopened:
        assert reopened.get_tuple(_config("run-a")) is not None
    assert prepared.graph.get_state(_config("run-a")).interrupts
    assert len(prepared.calls) == 1


def test_fixed_work_order_over_budget_stops_before_any_model_call(session, prepared_deep_agent):
    _, scope, threads, _, usage, saver, assemble, execute = session

    def estimate(messages, **_):
        return 500 if any("整理记录再核对" in msg.text for msg in messages) else 10

    memory = assemble(estimate=estimate)
    prepared = prepared_deep_agent([], checkpointer=saver, execution_memory=memory)
    failed = execute(prepared, memory)
    assert failed.execution_status == "failed" and failed.run_id == "run-a"
    assert "缩小" in failed.execution_reason
    assert len(prepared.calls) == 1 and not prepared.model.model_inputs
    values = prepared.graph.get_state(_config("run-a")).values
    assert any("整理记录再核对" in msg.text for msg in values["messages"])
    assert usage.summarize(scope, threads[0]).call_count == 0

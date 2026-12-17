import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from io import StringIO
from os import geteuid
import sys

import pytest
from langgraph.checkpoint.base import empty_checkpoint

from common.contracts import AgentRef, OutgoingResponse, PlanRef
from memory.checkpoints import execution_checkpoint_key, open_memory_checkpoints
from memory.context import ContextService, ModelBudget
from memory.notes import NoteCandidate, NoteStore
from memory.reading import MemoryReader
from memory.runtime import MemoryRuntime
from memory.scope import MemoryPaths, resolve_scope
from memory.sessions import SessionDirectory
from memory.turns import ConversationStore, TurnConflictError
from memory.usage import ModelUsage, UsageStore
from perception.cli.conversations import ConversationController
from perception.inputs import CliPayload, IncomingRequest


NOW = datetime(2026, 12, 15, tzinfo=UTC)
AGENT = AgentRef("agent", "v1")


@pytest.fixture
def setup(tmp_path):
    paths = MemoryPaths(tmp_path / "data")
    workspace = tmp_path / "project"
    scope = resolve_scope(f"local:{geteuid()}", workspace=workspace)
    now = [NOW]
    directory = SessionDirectory(paths.sessions_db, clock=lambda: now[0])
    reader = MemoryReader(paths=paths)
    rules = paths.rule_file(scope, level="project")
    rules.parent.mkdir(parents=True)
    rules.write_text("项目周报保留出处", encoding="utf-8")
    notes = NoteStore(reader, clock=lambda: now[0])
    usage = UsageStore(paths.sessions_db)
    summary_calls = []

    with open_memory_checkpoints(paths.sessions_db) as saver:
        store = ConversationStore(directory)

        def summarize(source, config):
            summary_calls.append(source)
            return "会话摘要"

        runtime = MemoryRuntime(store, ContextService(store, reader, usage, recent_turns=1), notes, usage,
                                workspace=workspace, model_budget=ModelBudget(configured_limit=800),
                                estimate=lambda ctx: 30 + 10 * len(ctx.recent_turns), summarize=summarize)

        def service(*, retention_days=30, checkpointer=saver):
            from memory.maintenance import MemoryMaintenance

            return MemoryMaintenance(paths, directory, checkpointer, reader, notes, usage, runtime,
                                     system_prompt=lambda _: "Agent 指令", retention_days=retention_days)

        def request(thread_id, key):
            return IncomingRequest("cli", scope.principal_id, key, now[0], CliPayload("周报格式"), AGENT, thread_id=thread_id)

        def finish(thread_id, key, *, run_id=None, status=None):
            incoming = request(thread_id, key)
            claim = store.claim(scope, incoming)
            response = OutgoingResponse(key, reply="已确认", planning=PlanRef("task", 1) if run_id else None,
                                        run_id=run_id, execution_status=status)
            store.complete(claim, text=incoming.payload.text, response=response)
            if run_id:
                saver.put({"configurable": {"thread_id": execution_checkpoint_key(run_id), "checkpoint_ns": ""}},
                          empty_checkpoint(), {"source": "input", "step": 0, "parents": {}}, {})
            return claim

        yield paths, scope, now, directory, store, saver, usage, notes, runtime, service, request, finish, summary_calls


def test_context_shows_estimate_actual_and_sources(setup):
    _, scope, _, directory, store, _, usage, _, _, service, _, finish, summary_calls = setup
    a = directory.create(scope).thread_id
    finish(a, "r1")
    usage.record(ModelUsage("call-1", scope, a, "r1", "decision", NOW, total_tokens=17))
    maintenance = service()
    ctl = ConversationController(scope, directory, store, resolve_agent_id=lambda: AGENT.agent_id, maintenance=maintenance)
    ctl.handle(f"/resume {a}")
    output = ctl.handle("/context")
    assert "估算" in output and "40" in output and "实际" in output and "17" in output
    assert "800" in output and "INSTRUCTIONS.md" in output and "Agent" in output
    assert summary_calls == []


def test_manual_compact_updates_only_selected_conversation(setup):
    _, scope, now, directory, store, _, _, _, _, service, _, finish, summary_calls = setup
    a, b = (directory.create(scope).thread_id for _ in range(2))
    for thread, key in ((a, "a"), (b, "b")):
        for i in range(2):
            finish(thread, f"{key}{i}")
    original = directory.list(scope)
    original_b = store.read(scope, b)
    now[0] += timedelta(days=1)
    ctl = ConversationController(scope, directory, store, resolve_agent_id=lambda: AGENT.agent_id, maintenance=service())
    ctl.handle(f"/resume {a}")
    assert summary_calls == []
    assert "完成" in ctl.handle("/compact")
    assert store.read(scope, a).summary.content == "会话摘要"
    assert store.read(scope, b) == original_b
    assert [entry.thread_id for entry in directory.list(scope)] == [entry.thread_id for entry in original]
    assert directory.get(scope, a).last_activity_at == NOW


def test_preview_delete_is_read_only_and_confirmation_clears_owned_state(setup, tmp_path):
    paths, scope, _, directory, store, saver, usage, notes, _, service, _, finish, _ = setup
    a, b = (directory.create(scope).thread_id for _ in range(2))
    finish(a, "a", run_id="only-a", status="completed")
    finish(a, "shared-a", run_id="shared", status="completed")
    finish(b, "shared-b", run_id="shared", status="completed")
    usage.record(ModelUsage("call-a", scope, a, "a", "execution", NOW, total_tokens=12))
    note = notes.validate(scope, candidate=NoteCandidate("weekly", "user", "周报格式", "使用简洁标题。",
                                                         "周报格式", True), source_text="以后记住周报格式。")
    notes.apply(scope, note)
    retained = [paths.rule_file(scope, level="project"), paths.topic_file(scope, level="project", note_id="weekly"),
                tmp_path / "task_plan.sqlite3", tmp_path / "orchestration.sqlite3"]
    for path in retained[-2:]:
        path.write_text("独立存储", encoding="utf-8")
    ctl = ConversationController(scope, directory, store, resolve_agent_id=lambda: AGENT.agent_id, maintenance=service())
    ctl.handle(f"/resume {a}")
    assert "确认" in ctl.handle(f"/delete {a}")
    assert directory.get(scope, a) and usage.summarize(scope, a).call_count == 1
    with closing(sqlite3.connect(paths.sessions_db)) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_purges'").fetchone()
    assert "完成" in ctl.handle("/delete confirm")
    with pytest.raises(LookupError):
        ctl.handle(f"/resume {a}")
    assert directory.get(scope, b)
    assert ctl.ensure_current() != a
    assert saver.get_tuple({"configurable": {"thread_id": execution_checkpoint_key("only-a")}}) is None
    assert saver.get_tuple({"configurable": {"thread_id": execution_checkpoint_key("shared")}})
    assert all(path.exists() for path in retained)
    with closing(sqlite3.connect(paths.sessions_db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM model_usage WHERE thread_id=?", (a,)).fetchone() == (0,)


def test_delete_preview_expires_on_switch_cancel_and_revision_change(setup):
    _, scope, _, directory, store, _, _, _, _, service, _, finish, _ = setup
    a, b = (directory.create(scope).thread_id for _ in range(2))
    directory.rename(scope, a, "周报 A")
    ctl = ConversationController(scope, directory, store, resolve_agent_id=lambda: AGENT.agent_id, maintenance=service())
    ctl.handle(f"/resume {a}")
    preview = ctl.handle(f"/delete {a}")
    assert a in preview and "周报 A" in preview
    ctl.handle(f"/resume {b}")
    with pytest.raises(ValueError, match="先预览"):
        ctl.handle("/delete confirm")
    ctl.handle(f"/delete {a}")
    assert "已取消" in ctl.handle("/delete cancel")
    with pytest.raises(ValueError, match="先预览"):
        ctl.handle("/delete confirm")
    ctl.handle(f"/delete {a}")
    directory.rename(scope, a, "外部改名")
    with pytest.raises(ValueError):
        ctl.handle("/delete confirm")
    ctl.handle(f"/delete {a}")
    finish(a, "concurrent-turn")
    with pytest.raises(ValueError):
        ctl.handle("/delete confirm")
    assert {chat.thread_id for chat in directory.list(scope)} == {a, b}


def test_retention_defaults_to_30_days_and_skips_waiting_runs(setup):
    _, scope, now, directory, store, _, _, _, _, service, request, finish, _ = setup
    now[0] = NOW - timedelta(days=31)
    old, waiting, busy, unknown, waiting_id = (directory.create(scope).thread_id for _ in range(5))
    finish(old, "expired")
    finish(waiting, "waiting", run_id="approval", status="waiting")
    finish(waiting_id, "waiting-without-run", status="waiting")
    stale = store.claim(scope, request(unknown, "unknown"))
    store.release(stale)
    now[0] = NOW - timedelta(days=30)
    boundary = directory.create(scope).thread_id
    finish(boundary, "boundary")
    now[0] = NOW
    store.claim(scope, request(busy, "busy"))
    assert service(retention_days=0).prune_due(scope).reason
    before = directory.list(scope)
    ctl = ConversationController(scope, directory, store, resolve_agent_id=lambda: AGENT.agent_id, maintenance=service())
    ctl.handle("/sessions")
    assert directory.list(scope) == before
    result = service().prune_due(scope)
    assert old in result.completed and {waiting, waiting_id, busy, unknown} <= set(result.skipped)
    assert {c.thread_id for c in directory.list(scope)} == {waiting, waiting_id, busy, unknown, boundary}


def test_enabled_cli_startup_prunes_only_authorized_scope(setup, tmp_path, monkeypatch, capsys):
    from perception.app import run

    _, scope, now, directory, store, _, _, _, _, service, *_ = setup
    now[0] = NOW - timedelta(days=31)
    local = directory.create(scope)
    other_scope = resolve_scope(scope.principal_id, workspace=tmp_path / "elsewhere")
    foreign = directory.create(other_scope)
    now[0] = NOW
    ctl = ConversationController(scope, directory, store, resolve_agent_id=lambda: AGENT.agent_id, maintenance=service())
    monkeypatch.setattr(sys, "stdin", StringIO(""))
    run(conversations=ctl)
    assert "已清理过期会话" in capsys.readouterr().out
    with pytest.raises(LookupError):
        directory.get(scope, local.thread_id)
    assert directory.get(other_scope, foreign.thread_id) == foreign


def test_delayed_write_cannot_recreate_removed_session(setup):
    _, scope, _, directory, store, _, usage, _, _, service, request, finish, _ = setup
    thread = directory.create(scope).thread_id
    old = finish(thread, "old")
    maintenance = service()
    preview = maintenance.preview_delete(scope, thread)
    with store.claim_compaction(scope, thread):
        assert maintenance.delete_conversation(scope, preview).skipped == (thread,)
    pending = store.claim(scope, request(thread, "pending"))
    assert maintenance.delete_conversation(scope, preview).skipped == (thread,)
    store.complete(pending, text="周报格式", response=OutgoingResponse("pending", reply="结束"))
    with pytest.raises(ValueError, match="预览"):
        maintenance.delete_conversation(scope, preview)
    assert maintenance.delete_conversation(scope, maintenance.preview_delete(scope, thread)).completed
    with pytest.raises(TurnConflictError):
        store.complete(old, text="周报格式", response=OutgoingResponse("old", reply="迟到"))
    with pytest.raises(LookupError):
        usage.record(ModelUsage("late", scope, thread, "old", "execution", NOW, total_tokens=2))
    with pytest.raises(LookupError):
        store.claim(scope, request(thread, "new"))


def test_failed_purge_rolls_back_and_can_be_retried(setup):
    paths, scope, _, directory, store, saver, _, _, _, service, _, finish, _ = setup
    thread = directory.create(scope).thread_id
    finish(thread, "old", run_id="owned", status="completed")
    maintenance = service()
    preview = maintenance.preview_delete(scope, thread)
    run_key = execution_checkpoint_key("owned")
    with closing(sqlite3.connect(paths.sessions_db)) as conn, conn:
        conn.execute("""CREATE TRIGGER fail_cleanup BEFORE DELETE ON checkpoints
                       BEGIN SELECT RAISE(ABORT, '模拟检查点删除失败'); END""")
    result = maintenance.delete_conversation(scope, preview)
    assert result.completed == () and result.pending == (thread, run_key)
    assert directory.get(scope, thread)
    assert len(store.read(scope, thread).turns) == 1
    assert saver.get_tuple({"configurable": {"thread_id": run_key}})

    with closing(sqlite3.connect(paths.sessions_db)) as conn, conn:
        conn.execute("DROP TRIGGER fail_cleanup")
    retried = maintenance.delete_conversation(scope, preview)
    assert retried.pending == () and retried.completed == (thread, run_key)
    assert saver.get_tuple({"configurable": {"thread_id": run_key}}) is None
    with pytest.raises(LookupError):
        directory.get(scope, thread)


def test_project_note_plan_stays_in_authorized_directory(setup):
    paths, scope, _, directory, store, _, _, notes, _, service, *_ = setup
    note = NoteCandidate("weekly", "user", "周报格式", "使用简洁标题。", "所有项目的周报格式", True)
    source = "以后记住所有项目的周报格式。"
    project = notes.validate(scope, candidate=note, source_text=source)
    unwritten = notes.validate(scope, candidate=NoteCandidate("unwritten", "user", "尚未提交", "使用短标题。",
                                                               "所有项目的周报格式", True), source_text=source)
    user = notes.validate(scope, candidate=NoteCandidate("weekly", "user", "个人周报格式", "用短段落。",
                                                         "所有项目的周报格式", True, "user"), source_text=source)
    notes.apply(scope, project)
    notes.apply(scope, user)
    maintenance = service()
    preview = maintenance.preview_project_notes(scope)
    assert preview.target == str(paths.note_dir(scope, level="project"))
    result = maintenance.delete_project_notes(scope, preview)
    assert not result.pending
    assert notes.apply(scope, project).status == "conflict"
    assert notes.apply(scope, unwritten).status == "conflict"
    assert paths.rule_file(scope, level="project").exists()
    assert not paths.topic_file(scope, level="project", note_id="weekly").exists()
    ctl = ConversationController(scope, directory, store, resolve_agent_id=lambda: AGENT.agent_id, maintenance=maintenance)
    assert "个人周报格式" in ctl.handle("/memory")
    assert "用短段落" in ctl.handle("/memory show user weekly")
    assert "确认" in ctl.handle("/memory forget user weekly")
    assert paths.topic_file(scope, level="user", note_id="weekly").exists()
    assert "完成" in ctl.handle("/memory forget confirm")
    assert not paths.topic_file(scope, level="user", note_id="weekly").exists()


def test_project_purge_rejects_a_revised_preview(setup):
    paths, scope, _, _, _, _, _, notes, _, service, *_ = setup
    candidate = NoteCandidate("note", "project", "项目周报", "使用原格式。", "约定项目周报", True)
    source = "团队约定项目周报长期沿用。"
    notes.apply(scope, notes.validate(scope, candidate=candidate, source_text=source))
    maintenance = service()
    stale = maintenance.preview_project_notes(scope)
    updated = NoteCandidate("note", "project", "新周报", "使用新格式。", "约定项目周报", True, expected_revision=1)
    notes.apply(scope, notes.validate(scope, candidate=updated, source_text=source))
    with pytest.raises(ValueError, match="预览"):
        maintenance.delete_project_notes(scope, stale)
    assert "使用新格式" in paths.topic_file(scope, level="project", note_id="note").read_text(encoding="utf-8")

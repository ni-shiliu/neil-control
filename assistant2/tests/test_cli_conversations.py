import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import StringIO
from os import geteuid

import pytest

from common.contracts import AgentRef, OutgoingResponse, PlanRef
from memory.checkpoints import open_memory_checkpoints
from memory.scope import MemoryPaths, resolve_scope
from memory.sessions import ConversationNotAccessibleError, SessionDirectory
from memory.turns import ConversationStore


NOW = datetime(2026, 12, 15, 2, tzinfo=UTC)
AGENT = AgentRef("assistant", "v1")


@pytest.fixture
def cli_conversations(tmp_path):
    scope = resolve_scope(f"local:{geteuid()}", workspace=tmp_path / "repo")
    paths = MemoryPaths(tmp_path / "app")
    directory = SessionDirectory(paths.sessions_db, clock=lambda: NOW)

    @contextmanager
    def open_cli(agent_id=AGENT.agent_id):
        from perception.cli.conversations import ConversationController

        with open_memory_checkpoints(paths.sessions_db) as saver:
            store = ConversationStore(directory)
            yield ConversationController(scope, directory, store, resolve_agent_id=lambda: agent_id), store

    return scope, paths, directory, open_cli


def test_create_two_chats_list_and_resume_selected(cli_conversations, monkeypatch, capsys):
    from perception.app import run

    scope, _, directory, open_cli = cli_conversations
    inputs = ["/new", "A 的周报资料", "/pin", "/new", "B 的会议资料", "/sessions", "/resume 1", "A 继续"]
    seen = []

    with open_cli() as (controller, store):
        def submit(request):
            bound = replace(request, agent_ref=AGENT)
            previous = store.read(scope, bound.thread_id).turns
            seen.append((bound, [turn.text for turn in previous]))
            prior_text = previous[-1].text if previous else "空会话"
            response = OutgoingResponse(bound.request_id, reply=f"本会话上一条：{prior_text}")
            store.complete(store.claim(scope, bound), text=bound.payload.text, response=response)
            return response

        monkeypatch.setattr(sys, "stdin", StringIO("\n".join(inputs) + "\n"))
        run(submit=submit, conversations=controller)

        (first, first_history), (second, second_history), (third, third_history) = seen
        assert first.thread_id != second.thread_id
        assert first.thread_id == third.thread_id
        assert len({first.request_id, second.request_id, third.request_id}) == 3
        assert (first_history, second_history, third_history) == ([], [], ["A 的周报资料"])
        assert [turn.text for turn in store.read(scope, first.thread_id).turns] == ["A 的周报资料", "A 继续"]
        assert [turn.text for turn in store.read(scope, second.thread_id).turns] == ["B 的会议资料"]
        assert directory.list(scope)[0].thread_id == first.thread_id

    output = capsys.readouterr()
    assert output.err == ""
    assert "★ A 的周报资料" in output.out
    assert "输入 /resume <编号> 切换会话，例如 /resume 1。" in output.out
    assert any("→" in row and "B 的会议资料" in row for row in output.out.splitlines())
    assert "已切换到「A 的周报资料」" in output.out
    assert output.out.rstrip().endswith(">")
    assert "本会话上一条：A 的周报资料" in output.out


def test_history_limits_preserves_originals_and_includes_compacted_turns(cli_conversations):
    from memory.turns import ConversationSummary
    from perception.inputs import CliPayload, IncomingRequest
    from common.contracts import NeedsInput

    scope, _, directory, open_cli = cli_conversations
    a, b = (directory.create(scope).thread_id for _ in range(2))
    original = "第一行\n第二行 📝 " + "中文长文" * 120
    with open_cli() as (controller, store):
        for thread, key, text in ((a, "first", original), (a, "second", "同一会话第二轮"), (b, "other", "其他会话")):
            request = IncomingRequest("cli", scope.principal_id, key, NOW, CliPayload(text), AGENT, thread_id=thread)
            store.complete(store.claim(scope, request), text=text, response=OutgoingResponse(key, planning=NeedsInput("哪一周？")))
        history = store.read(scope, a)
        assert store.save_summary(scope, a, expected_revision=history.revision, summary=ConversationSummary(
            "压缩摘要", (history.turns[0].sequence,), history.revision + 1,
        ))
        controller.handle(f"/resume {a}")
        output = controller.handle("/history")
        assert original in output and output.index(original) < output.index("同一会话第二轮")
        assert "哪一周？" in output and "其他会话" not in output
        assert original not in controller.handle("/history 1")
        with pytest.raises(ValueError, match="1 到 50"):
            controller.handle("/history 51")
        controller.handle("/new")
        assert "没有已保存" in controller.handle("/history")


def test_invalid_snapshot_or_foreign_session_keeps_current_chat(cli_conversations, tmp_path):
    scope, paths, directory, open_cli = cli_conversations
    other_scope = resolve_scope(scope.principal_id, workspace=tmp_path / "other-repo")
    foreign_chat = directory.create(other_scope)

    with open_cli() as (controller, _):
        controller.handle("/new")
        selected = controller.ensure_current()
        with pytest.raises(ValueError, match="编号"):
            controller.handle("/resume 1")
        deletable = directory.create(scope)
        directory.set_pinned(scope, deletable.thread_id, True)
        controller.handle("/sessions")
        with closing(sqlite3.connect(paths.sessions_db)) as conn, conn:
            conn.execute("DELETE FROM conversations WHERE thread_id = ?", (deletable.thread_id,))
        with pytest.raises(LookupError):
            controller.handle("/resume 1")
        with pytest.raises(LookupError):
            controller.handle(f"/resume {foreign_chat.thread_id}")
        with pytest.raises(ValueError, match="编号"):
            controller.handle("/resume 4")
        assert controller.ensure_current() == selected


def test_session_number_stays_bound_to_the_displayed_row(cli_conversations):
    scope, _, directory, open_cli = cli_conversations
    first = directory.create(scope)
    second = directory.create(scope)
    directory.set_pinned(scope, first.thread_id, True)

    with open_cli() as (controller, _):
        controller.handle("/sessions")
        directory.set_pinned(scope, first.thread_id, False)
        directory.set_pinned(scope, second.thread_id, True)
        controller.handle("/resume 1")
        assert controller.ensure_current() == first.thread_id
        controller.handle("/sessions")
        controller.handle("/resume 1")
        assert controller.ensure_current() == second.thread_id


def test_title_is_preserved_after_manual_rename(cli_conversations, monkeypatch):
    from perception.inputs import CliPayload, IncomingRequest

    scope, _, directory, open_cli = cli_conversations

    def save_turn(store, thread_id, request_id):
        text = "提交自动标题"
        request = IncomingRequest("cli", scope.principal_id, request_id, NOW, CliPayload(text), AGENT,
                                  thread_id=thread_id)
        store.complete(store.claim(scope, request), text=text, response=OutgoingResponse(request_id, reply="收到"))

    with open_cli() as (controller, store):
        thread_id = controller.ensure_current()
        save_turn(store, thread_id, "r1")
        assert directory.get(scope, thread_id).title == "提交自动标题"
        assert "团队周报" in controller.handle("/rename 团队周报")
        controller.handle("/pin")

    monkeypatch.setattr(directory, "_clock", lambda: NOW + timedelta(hours=1))
    with open_cli() as (controller, store):
        assert "已切换到「团队周报」" in controller.handle(f"/resume {thread_id}")
        before = directory.get(scope, thread_id)
        assert before.title == "团队周报"
        assert before.last_activity_at == NOW
        assert before.pinned
        save_turn(store, thread_id, "r2")
        controller.handle("/unpin")

    with open_cli() as (controller, _):
        controller.handle(f"/resume {thread_id}")
        after = directory.get(scope, thread_id)
        assert after.title == "团队周报"
        assert after.title_source == "user"
        assert not after.pinned


def test_empty_chat_survives_process_restart(cli_conversations):
    scope, paths, _, open_cli = cli_conversations
    with open_cli() as (controller, _):
        controller.handle("/new")
        thread_id = controller.ensure_current()

    result = subprocess.run(
        [sys.executable, "-c", """
from datetime import UTC, datetime
from pathlib import Path
import sys
from memory.checkpoints import open_memory_checkpoints
from memory.scope import MemoryScope
from memory.sessions import SessionDirectory
from memory.turns import ConversationStore
from perception.cli.conversations import ConversationController
db = Path(sys.argv[1])
scope = MemoryScope(sys.argv[2], sys.argv[3])
directory = SessionDirectory(db, clock=lambda: datetime.now(UTC))
with open_memory_checkpoints(db) as saver:
    store = ConversationStore(directory)
    controller = ConversationController(scope, directory, store, resolve_agent_id=lambda: 'assistant')
    print(controller.handle('/sessions'))
    print(controller.handle('/resume 1'))
    print(controller.ensure_current())
""", str(paths.sessions_db), scope.principal_id, scope.project_id],
        check=True, capture_output=True, text=True, timeout=15,
    )
    assert "已切换到「新会话」" in result.stdout
    assert result.stdout.splitlines()[-1] == thread_id


def test_resume_checks_agent_and_shows_saved_waiting_reply(cli_conversations):
    from perception.inputs import CliPayload, IncomingRequest

    scope, _, directory, open_cli = cli_conversations
    chat = directory.create(scope)
    req = IncomingRequest("cli", scope.principal_id, "waiting", NOW, CliPayload("发周报"), AGENT,
                          thread_id=chat.thread_id)
    response = OutgoingResponse("waiting", planning=PlanRef("task-1", 1), execution_status="waiting",
                                execution_reason="需要审批", run_id="run-1")
    with open_cli() as (controller, store):
        store.complete(store.claim(scope, req), text=req.payload.text, response=response)
        before = directory.get(scope, chat.thread_id)
        output = controller.handle(f"/resume {chat.thread_id}")
        assert "等待处理" in output
        assert "需要审批" in output
        assert directory.get(scope, chat.thread_id) == before

    with open_cli(agent_id="another-agent") as (controller, _):
        current = controller.ensure_current()
        with pytest.raises(ConversationNotAccessibleError):
            controller.handle(f"/resume {chat.thread_id}")
        assert controller.ensure_current() == current


def test_clear_opens_another_chat_and_non_commands_keep_original_input(cli_conversations):
    scope, _, directory, open_cli = cli_conversations
    with open_cli() as (controller, _):
        assert controller.handle("/path/to/file") is None
        assert controller.handle("什么时候用 /new 命令？") is None
        assert directory.list(scope) == ()
        first = controller.ensure_current()
        controller.handle("/clear")
        assert controller.ensure_current() != first
        assert len(directory.list(scope)) == 2


def test_resume_preserves_a_saved_turn_without_displayable_reply(cli_conversations):
    from perception.inputs import CliPayload, IncomingRequest

    scope, _, directory, open_cli = cli_conversations
    chat = directory.create(scope)
    request = IncomingRequest("cli", scope.principal_id, "empty", NOW, CliPayload("继续"), AGENT,
                              thread_id=chat.thread_id)
    with open_cli() as (controller, store):
        store.complete(store.claim(scope, request), text=request.payload.text,
                       response=OutgoingResponse(request.request_id))
        assert "已切换到「继续」" in controller.handle(f"/resume {chat.thread_id}")
        assert controller.ensure_current() == chat.thread_id

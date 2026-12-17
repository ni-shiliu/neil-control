import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import TypedDict

import pytest

from common.contracts import AgentRef, NeedsInput, OutgoingResponse, PlanRef
from memory.scope import MemoryPaths, resolve_scope
from memory.sessions import SessionDirectory
from perception.inputs import CliPayload, IncomingRequest
from task_plan.contracts import PlanNode, StepOutput, TaskPlan


NOW = datetime(2026, 12, 15, 2, tzinfo=UTC)
AGENT = AgentRef("assistant", "v1")
LEASE = timedelta(seconds=30)


@pytest.fixture
def conversation(tmp_path):
    from memory.checkpoints import open_memory_checkpoints
    from memory.turns import ConversationStore

    paths = MemoryPaths(tmp_path / "app")
    scope = resolve_scope("local:42", workspace=tmp_path / "workspace")
    times = [NOW]
    directory = SessionDirectory(paths.sessions_db, clock=lambda: times[0])
    chat = directory.create(scope)

    @contextmanager
    def open_store():
        with open_memory_checkpoints(paths.sessions_db):
            yield ConversationStore(directory, lease_duration=LEASE)

    def request(request_id="request-1", text="继续写周报"):
        return IncomingRequest("cli", scope.principal_id, request_id, times[0], CliPayload(text), AGENT,
                               thread_id=chat.thread_id)

    return paths, scope, directory, chat, times, open_store, request


def _unexpected_lookup(_claim):
    pytest.fail("已有会话回执时不应查询下游。")


def test_each_turn_is_stored_once_as_queryable_text(conversation):
    paths, scope, _, chat, _, open_store, request = conversation
    text = "第一行\n第二行"
    with open_store() as store:
        claim = store.claim(scope, request(text=text))
        store.complete(claim, text=text, response=OutgoingResponse(claim.request_id, reply="明文回复"))
    with closing(sqlite3.connect(paths.sessions_db)) as conn:
        assert conn.execute("SELECT thread_id, user_text, reply_text FROM turns").fetchall() == [
            (chat.thread_id, text, "明文回复"),
        ]
        assert conn.execute(
            "SELECT COUNT(*) FROM checkpoints WHERE thread_id LIKE 'conversation:%'"
        ).fetchone() == (0,)


def test_reopens_conversation_with_exact_response_types(conversation):
    paths, scope, directory, chat, times, open_store, request = conversation
    ref = PlanRef("weekly-report", 2)
    plan = TaskPlan(ref=ref, nodes=(PlanNode(node_id="draft", objective="起草周报",
                                           output=StepOutput(kind="report", description="周报"),
                                           acceptance_criteria=("列出交付",)),),
                    acceptance_criteria=("列出交付",), created_at=NOW)
    responses = (
        OutgoingResponse("r1", reply="你好"),
        OutgoingResponse("r2", planning=NeedsInput("哪一周？")),
        OutgoingResponse("r3", planning=ref, task_plan=plan, execution_status="waiting", run_id="run-7"),
    )

    with open_store() as store:
        for response in responses:
            incoming = request(response.request_id)
            claim = store.claim(scope, incoming)
            assert claim.status == "new"
            store.complete(claim, text=incoming.payload.text, response=response)
            times[0] += timedelta(seconds=1)

    with open_store() as store:
        history = store.read(scope, chat.thread_id)
        assert tuple(turn.response for turn in history.turns) == responses
        assert history.revision == 3
        assert history.summary is None
        assert history.turns[2].response.task_plan == plan
        assert directory.get(scope, chat.thread_id).revision == history.revision
        assert directory.get(scope, chat.thread_id).last_activity_at == NOW + timedelta(seconds=2)
        assert directory.get(scope, chat.thread_id).title == "继续写周报"

    with closing(sqlite3.connect(paths.sessions_db)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("SELECT user_text FROM turns ORDER BY turn_id").fetchall() == [
            ("继续写周报",), ("继续写周报",), ("继续写周报",),
        ]


def test_restart_in_new_process_reads_the_same_thread(conversation):
    paths, scope, _, chat, _, open_store, request = conversation
    incoming = request(text="这是跨进程的会话")
    with open_store() as store:
        store.complete(store.claim(scope, incoming), text=incoming.payload.text,
                       response=OutgoingResponse(incoming.request_id, reply="保存成功"))

    result = subprocess.run(
        [sys.executable, "-c", """
from datetime import UTC, datetime
from pathlib import Path
import sys
from memory.checkpoints import open_memory_checkpoints
from memory.scope import MemoryScope
from memory.sessions import SessionDirectory
from memory.turns import ConversationStore
db = Path(sys.argv[1])
scope = MemoryScope(sys.argv[2], sys.argv[3])
with open_memory_checkpoints(db):
    store = ConversationStore(SessionDirectory(db, clock=lambda: datetime.now(UTC)))
    turn, = store.read(scope, sys.argv[4]).turns
    print(turn.text)
    print(turn.response.reply)
""", str(paths.sessions_db), scope.principal_id, scope.project_id, chat.thread_id],
        check=True, capture_output=True, text=True, timeout=15,
    )
    assert result.stdout.splitlines() == ["这是跨进程的会话", "保存成功"]


def test_reused_request_id_cannot_cross_threads_or_projects(conversation, tmp_path):
    from memory.turns import TurnConflictError

    _, scope, directory, _, _, open_store, request = conversation
    other_project = resolve_scope(scope.principal_id, workspace=tmp_path / "other")
    project_chat = directory.create(other_project)
    other_chat = directory.create(scope)
    original = request()
    with open_store() as store:
        store.claim(scope, original)
        for pick, incoming in (
            (scope, replace(original, payload=CliPayload("另一句话"))),
            (scope, replace(original, agent_ref=AgentRef("assistant", "v2"))),
            (scope, replace(original, thread_id=other_chat.thread_id)),
            (other_project, replace(original, thread_id=project_chat.thread_id)),
        ):
            with pytest.raises(TurnConflictError):
                store.claim(pick, incoming)

        assert directory.get(scope, other_chat.thread_id).agent_id is None
        assert directory.get(other_project, project_chat.thread_id).agent_id is None


def test_duplicate_claim_has_one_owner(conversation):
    from memory.turns import ConversationBusyError

    _, scope, _, _, _, open_store, request = conversation
    barrier = Barrier(2, timeout=5)
    incoming = request()

    def claim():
        with open_store() as store:
            barrier.wait()
            return store.claim(scope, incoming)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = [pool.submit(claim) for _ in range(2)]
        first, second = [item.result(timeout=10) for item in claims]

    assert {first.status, second.status} == {"new", "pending"}
    owner = first if first.status == "new" else second
    pending = second if owner is first else first
    assert owner.owner_token
    assert pending.owner_token is None
    with open_store() as store:
        with pytest.raises(ConversationBusyError):
            store.claim(scope, request("r2"))


def test_replayed_result_never_writes_a_second_turn_or_checkpoint(conversation):
    from memory.turns import TurnConflictError

    paths, scope, directory, chat, times, open_store, request = conversation
    incoming = request()
    response = OutgoingResponse(incoming.request_id, reply="完成")
    with open_store() as store:
        store.complete(store.claim(scope, incoming), text=incoming.payload.text, response=response)
        before = directory.get(scope, chat.thread_id)

    times[0] += timedelta(hours=1)
    with open_store() as store:
        replay = store.claim(scope, incoming)
        assert replay.status == "replay"
        assert store.reconcile(replay, get_receipt=_unexpected_lookup) == response
        store.complete(replay, text=incoming.payload.text, response=response)
        with pytest.raises(TurnConflictError):
            store.complete(replay, text=incoming.payload.text, response=replace(response, reply="另一份"))
        assert store.read(scope, chat.thread_id).revision == 1

    with closing(sqlite3.connect(paths.sessions_db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM turns").fetchone() == (1,)
        assert conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone() == (0,)
    assert directory.get(scope, chat.thread_id) == before


def test_failed_settlement_rolls_back_turn_and_index_together(conversation):
    paths, scope, directory, chat, _, open_store, request = conversation
    incoming = request()
    response = OutgoingResponse(incoming.request_id, reply="已保存的下游回执")
    # 在保存回执之后阻止目录更新，验证两次写入属于同一个事务。
    with open_store() as store:
        claim = store.claim(scope, incoming)
        with closing(sqlite3.connect(paths.sessions_db)) as conn, conn:
            conn.execute("""CREATE TRIGGER simulate_index_failure
                BEFORE UPDATE OF revision ON conversations
                BEGIN SELECT RAISE(ABORT, 'interrupted index write'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="interrupted index write"):
            store.complete(claim, text=incoming.payload.text, response=response)
        assert directory.get(scope, chat.thread_id).revision == 0
        assert store.read(scope, chat.thread_id).turns == ()

    with closing(sqlite3.connect(paths.sessions_db)) as conn, conn:
        conn.execute("DROP TRIGGER simulate_index_failure")

    with open_store() as store:
        claim = store.claim(scope, incoming)
        assert claim.status == "pending"
        assert store.reconcile(claim, get_receipt=lambda _: response) == response
        turn, = store.read(scope, chat.thread_id).turns
        assert turn.response == response
        assert directory.get(scope, chat.thread_id).revision == 1
        assert store.claim(scope, request("next")).status == "new"


def test_pre_dispatch_failure_reason_survives_failed_directory_update(conversation):
    paths, scope, directory, chat, _, open_store, request = conversation
    incoming = request(text="  原始消息  ")
    reason = "意图判断失败。未配置模型密钥。"
    with open_store() as store:
        claim = store.claim(scope, incoming)
        with closing(sqlite3.connect(paths.sessions_db)) as conn, conn:
            conn.execute("""CREATE TRIGGER simulate_index_failure
                BEFORE UPDATE OF revision ON conversations
                BEGIN SELECT RAISE(ABORT, 'interrupted index write'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="interrupted index write"):
            store.fail_before_dispatch(claim, text=incoming.payload.text, reason=reason)
        assert store.read(scope, chat.thread_id).turns == ()
        assert directory.get(scope, chat.thread_id).revision == 0

    with closing(sqlite3.connect(paths.sessions_db)) as conn, conn:
        assert conn.execute(
            "SELECT state, execution_status, execution_reason, user_text, owner_token, lease_until FROM turns",
        ).fetchone() == ("unknown", "failed", reason, incoming.payload.text, None, None)
        conn.execute("DROP TRIGGER simulate_index_failure")

    with open_store() as store:
        pending = store.claim(scope, incoming)
        assert pending.status == "pending"
        response = OutgoingResponse(incoming.request_id, execution_status="failed", execution_reason=reason)
        assert store.reconcile(pending, get_receipt=_unexpected_lookup) == response
        assert store.reconcile(store.claim(scope, incoming), get_receipt=_unexpected_lookup) == response
        turn, = store.read(scope, chat.thread_id).turns
        assert (turn.text, turn.response) == (incoming.payload.text, response)
        assert directory.get(scope, chat.thread_id).revision == 1


def test_recovers_downstream_receipt_with_durable_original_text(conversation):
    _, scope, _, chat, _, open_store, request = conversation
    incoming = request(text="原始表述")
    response = OutgoingResponse(incoming.request_id, planning=PlanRef("task-existing", 1),
                                execution_status="completed", run_id="run-existing", reply="已有结果")
    with open_store() as store:
        store.claim(scope, incoming)

    observed = []

    def lookup(claim):
        observed.append(claim)
        return response

    with open_store() as store:
        assert store.reconcile(store.claim(scope, incoming), get_receipt=lookup) == response
        turn, = store.read(scope, chat.thread_id).turns
        assert (turn.text, turn.response) == ("原始表述", response)
        assert store.claim(scope, incoming).status == "replay"
    seen, = observed
    assert seen.agent_ref == AGENT
    assert seen.scope == scope
    assert seen.request_id == incoming.request_id
    assert seen.thread_id == chat.thread_id


def test_expired_claim_with_no_receipt_allows_next_input(conversation):
    _, scope, _, chat, times, open_store, request = conversation
    original = request()
    with open_store() as store:
        old_owner = store.claim(scope, original)

    times[0] += LEASE + timedelta(seconds=1)
    calls = []
    with open_store() as store:
        pending = store.claim(scope, original)
        assert pending.status == "pending"
        assert store.reconcile(pending, get_receipt=lambda claim: calls.append(claim.request_id)) is None
        assert calls == [original.request_id]
        assert store.claim(scope, original).status == "pending"
        new = request("next")
        new_owner = store.claim(scope, new)
        assert new_owner.status == "new"
        old_result = OutgoingResponse(original.request_id, reply="迟到的原结果")
        store.complete(old_owner, text=original.payload.text, response=old_result)
        # 原执行方的迟到回执只能结算原请求，当前轮的处理权仍有效。
        assert store.claim(scope, new).status == "pending"
        new_result = OutgoingResponse(new.request_id, reply="新一轮结果")
        store.complete(new_owner, text=new.payload.text, response=new_result)
        assert [turn.response for turn in store.read(scope, chat.thread_id).turns] == [old_result, new_result]


def test_renewal_retains_ownership_and_release_allows_new_turn(conversation):
    from memory.turns import ConversationBusyError

    _, scope, _, _, times, open_store, request = conversation
    with open_store() as store:
        incoming = request()
        owner = store.claim(scope, incoming)
        times[0] += LEASE - timedelta(seconds=1)
        assert store.renew(owner)
        times[0] += timedelta(seconds=2)
        with pytest.raises(ConversationBusyError):
            store.claim(scope, request("next"))
        assert store.release(owner)
        assert not store.renew(owner)
        assert store.claim(scope, incoming).status == "pending"
        assert store.claim(scope, request("next")).status == "new"


def test_unsettled_requests_can_be_found_by_thread_after_restart(conversation):
    _, scope, _, chat, times, open_store, request = conversation
    original = request()
    with open_store() as store:
        store.claim(scope, original)

    response = OutgoingResponse(original.request_id, reply="下游已有结果")
    times[0] += LEASE + timedelta(seconds=1)
    with open_store() as store:
        claim, = store.unsettled(scope, chat.thread_id)
        assert claim.request_id == original.request_id
        assert claim.owner_token is None
        assert store.reconcile(claim, get_receipt=lambda _: response) == response
        assert store.unsettled(scope, chat.thread_id) == ()
        assert store.claim(scope, request("next")).status == "new"


def test_checkpoint_keys_separate_conversation_and_run_and_save_note_intents(conversation):
    from langgraph.graph import END, START, StateGraph

    from memory.checkpoints import execution_checkpoint_key, open_memory_checkpoints
    from memory.turns import PendingNote

    class RunState(TypedDict):
        marker: str

    paths, scope, _, chat, _, open_store, request = conversation
    incoming = request()
    note = PendingNote("candidate-1", "note-1", "project", "feedback", "周报要求", "列出交付", "消息原文")
    with open_store() as store:
        store.complete(store.claim(scope, incoming), text=incoming.payload.text,
                       response=OutgoingResponse(incoming.request_id, reply="已记录"), pending_notes=(note,))

    with open_memory_checkpoints(paths.sessions_db) as saver:
        graph = StateGraph(RunState)
        graph.add_node("observe", lambda state: state)
        graph.add_edge(START, "observe")
        graph.add_edge("observe", END)
        # 即便 Run ID 与某个会话 ID 字符串相同，检查点也不会覆盖会话。
        config = {"configurable": {"thread_id": execution_checkpoint_key(chat.thread_id)}}
        graph.compile(checkpointer=saver).invoke({"marker": "run only"}, config, durability="sync")

    with open_store() as store:
        turn, = store.read(scope, chat.thread_id).turns
        assert turn.pending_notes == (note,)
        assert turn.response.reply == "已记录"

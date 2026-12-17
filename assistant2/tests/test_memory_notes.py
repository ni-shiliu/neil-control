from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256

import pytest

from common.contracts import AgentRef, OutgoingResponse
from memory.checkpoints import open_memory_checkpoints
from memory.reading import MemoryReader
from memory.scope import MemoryPaths, resolve_scope
from memory.sessions import SessionDirectory
from memory.turns import ConversationStore
from perception.inputs import CliPayload, IncomingRequest


NOW = datetime(2026, 12, 15, 3, tzinfo=UTC)
SOURCE = "项目决定：周报长期采用风险优先格式。"


@pytest.fixture
def notes_location(tmp_path):
    paths = MemoryPaths(tmp_path / "data")
    scope = resolve_scope("local:42", workspace=tmp_path / "repo")
    return paths, scope


def _candidate(**fields):
    from memory.notes import NoteCandidate

    values = dict(note_id="report", kind="project", summary="周报格式", body="周报将风险项放在前面。",
                  evidence=SOURCE, durable=True)
    values.update(fields)
    return NoteCandidate(**values)


def _store(reader):
    from memory.notes import NoteStore

    return NoteStore(reader, clock=lambda: NOW)


def test_explicit_remember_is_idempotent_and_scoped(notes_location, tmp_path):
    from memory.notes import InvalidNoteCandidateError

    paths, scope = notes_location
    reader = MemoryReader(paths=paths)
    writer = _store(reader)
    another = resolve_scope(scope.principal_id, workspace=tmp_path / "another")
    foreign = resolve_scope("local:99", workspace=tmp_path / "repo")
    user = writer.remember(scope, level="user", text="周报一律使用列表")
    project = writer.remember(scope, level="project", text="周报本项目记录验收编号")
    assert writer.remember(scope, level="project", text="周报本项目记录验收编号") == project
    assert {note.entry.note_id for note in reader.recall(scope, text="周报", limit=3)} == {user, project}
    assert [note.entry.note_id for note in reader.recall(another, text="周报", limit=3)] == [user]
    assert reader.recall(foreign, text="周报", limit=3) == ()
    with pytest.raises(InvalidNoteCandidateError, match="凭据"):
        writer.remember(scope, level="project", text="密码: synthetic-test-secret")
def test_committed_candidate_writes_topic_and_rebuildable_index(notes_location):
    paths, scope = notes_location
    reader = MemoryReader(paths=paths)
    writer = _store(reader)
    pending = writer.validate(scope, candidate=_candidate(), source_text=SOURCE)
    assert not paths.root.exists()

    first = writer.apply(scope, pending)
    assert (first.status, first.revision) == ("applied", 1)
    index = paths.index_file(scope, level="project")
    initial_index = index.read_bytes()
    topic = paths.topic_file(scope, level="project", note_id="report")
    initial_topic = topic.read_bytes()
    assert b"topics/report.md" in initial_index
    assert SOURCE.encode() not in initial_topic
    assert _store(reader).apply(scope, pending) == first
    assert initial_index == index.read_bytes()
    assert initial_topic == topic.read_bytes()
    index.unlink()
    writer.rebuild_index(scope)
    assert index.read_bytes() == initial_index

    note, = reader.recall(scope, text="周报格式", limit=3)
    assert note.body == "周报将风险项放在前面。"
    assert note.entry.kind == "project"
    assert note.revision == 1
    assert note.source == f"user-input:sha256:{sha256(SOURCE.encode()).hexdigest()}"


def test_default_project_scope_and_explicit_user_preference(notes_location, tmp_path):
    from memory.notes import InvalidNoteCandidateError

    paths, scope = notes_location
    reader = MemoryReader(paths=paths)
    writer = _store(reader)
    project_note = writer.validate(scope, candidate=_candidate(), source_text=SOURCE)
    assert project_note.level == "project"
    assert writer.apply(scope, project_note).status == "applied"
    other_project = resolve_scope(scope.principal_id, workspace=tmp_path / "other")
    other_user = resolve_scope("local:99", workspace=tmp_path / "repo")
    for foreign_scope in (other_project, other_user):
        with pytest.raises(InvalidNoteCandidateError):
            writer.apply(foreign_scope, project_note)
        assert reader.read_index(foreign_scope) == ()

    text = "请记住：所有项目的周报都用中文。"
    global_preference = _candidate(note_id="language", kind="user", level="user", summary="周报语言",
                                   body="周报默认用中文。", evidence=text)
    assert writer.apply(scope, writer.validate(scope, candidate=global_preference, source_text=text)).status == "applied"
    note, = reader.recall(other_project, text="周报语言", limit=3)
    assert note.entry.level == "user"
    assert note.body == "周报默认用中文。"
    assert reader.read_index(other_user) == ()
    with pytest.raises(InvalidNoteCandidateError):
        writer.validate(scope, candidate=replace(global_preference, evidence="这个项目的周报用中文"),
                        source_text="这个项目的周报用中文")


def test_recovers_interrupted_index_replace(notes_location, tmp_path, monkeypatch):
    from memory import notes

    paths, scope = notes_location
    reader = MemoryReader(paths=paths)
    writer = _store(reader)
    pending = writer.validate(scope, candidate=_candidate(), source_text=SOURCE)
    other = resolve_scope(scope.principal_id, workspace=tmp_path / "other")
    writer.apply(other, writer.validate(other, candidate=_candidate(), source_text=SOURCE))
    other_index = paths.index_file(other, level="project")
    other_index.write_bytes(other_index.read_bytes() + b"# unchanged\n")
    original_other = other_index.read_bytes()
    original_replace = notes._replace_file

    def interrupt_index(directory_fd, name, content):
        if name == "MEMORY.md":
            raise OSError("索引替换中断")
        return original_replace(directory_fd, name, content)

    with monkeypatch.context() as patch:
        patch.setattr(notes, "_replace_file", interrupt_index)
        with pytest.raises(OSError, match="索引替换中断"):
            writer.apply(scope, pending)

    topic = paths.topic_file(scope, level="project", note_id="report")
    assert topic.is_file()
    assert reader.read_index(scope) == ()
    recovered = _store(MemoryReader(paths=paths)).apply(scope, pending)
    assert (recovered.status, recovered.revision) == ("applied", 1)
    assert len(reader.read_index(scope)) == 1
    assert other_index.read_bytes() == original_other


def test_deleted_note_rejects_stale_candidate(notes_location):
    paths, scope = notes_location
    reader = MemoryReader(paths=paths)
    writer = _store(reader)
    old = writer.validate(scope, candidate=_candidate(), source_text=SOURCE)
    assert writer.apply(scope, old).revision == 1
    update = writer.validate(scope, candidate=_candidate(body="风险项用表格列出。", expected_revision=1), source_text=SOURCE)
    writer.forget(scope, "report", expected_revision=1)

    reopened = _store(MemoryReader(paths=paths))
    assert reopened.apply(scope, old).status == "conflict"
    assert reopened.apply(scope, update).status == "conflict"
    assert reader.recall(scope, text="周报格式", limit=3) == ()
    assert not paths.topic_file(scope, level="project", note_id="report").exists()


def test_interrupted_delete_keeps_recovery_pending_until_topic_is_removed(notes_location, monkeypatch):
    from memory import notes

    paths, scope = notes_location
    reader = MemoryReader(paths=paths)
    writer = _store(reader)
    old = writer.validate(scope, candidate=_candidate(), source_text=SOURCE)
    writer.apply(scope, old)
    remove = notes._remove_file

    def fail_removal(directory_fd, name):
        if name == "report.md":
            raise OSError("主题删除中断")
        return remove(directory_fd, name)

    with monkeypatch.context() as patch:
        patch.setattr(notes, "_remove_file", fail_removal)
        with pytest.raises(OSError, match="主题删除中断"):
            writer.forget(scope, "report", expected_revision=1)
        assert reader.read_index(scope) == ()
        with pytest.raises(OSError, match="主题删除中断"):
            _store(reader).rebuild_index(scope)

    recovered = _store(reader)
    recovered.rebuild_index(scope)
    assert not paths.topic_file(scope, level="project", note_id="report").exists()
    assert recovered.apply(scope, old).status == "conflict"
    assert reader.read_index(scope) == ()


def test_index_rebuild_skips_invalid_topic_metadata(notes_location):
    paths, scope = notes_location
    reader = MemoryReader(paths=paths)
    writer = _store(reader)
    pending = writer.validate(scope, candidate=_candidate(), source_text=SOURCE)
    writer.apply(scope, pending)
    invalid = paths.topic_file(scope, level="project", note_id="broken")
    invalid.write_text("---\ntype: [not, scalar]\nsource: 用户输入\nrevision: 1\n---\n损坏的主题", encoding="utf-8")

    writer.rebuild_index(scope)
    assert [entry.note_id for entry in reader.read_index(scope)] == ["report"]


def test_concurrent_updates_compare_revision_and_preserve_winner(notes_location):
    paths, scope = notes_location
    reader = MemoryReader(paths=paths)
    writer = _store(reader)
    writer.apply(scope, writer.validate(scope, candidate=_candidate(), source_text=SOURCE))
    updates = [writer.validate(scope, candidate=_candidate(body=body, expected_revision=1), source_text=SOURCE)
               for body in ("风险按严重程度排序。", "风险需要列出负责人。")]

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = workers.map(lambda note: _store(reader).apply(scope, note), updates)

    assert {first.status, second.status} == {"applied", "conflict"}
    note, = reader.recall(scope, text="周报格式", limit=3)
    assert note.revision == 2
    assert note.body == updates[0 if first.status == "applied" else 1].body


def test_disabled_memory_skips_reads_and_writes(notes_location):
    paths, scope = notes_location
    reader = MemoryReader(paths=paths)
    writer = _store(reader)
    pending = writer.validate(scope, candidate=_candidate(), source_text=SOURCE)
    writer.apply(scope, pending)
    topic = paths.topic_file(scope, level="project", note_id="report")
    before = topic.read_bytes()
    disabled = MemoryReader(paths=paths, auto_memory_enabled=False)
    update = writer.validate(scope, candidate=_candidate(body="另一个偏好", expected_revision=1), source_text=SOURCE)

    assert disabled.read_index(scope) == ()
    assert disabled.recall(scope, text="周报", limit=3) == ()
    assert _store(disabled).apply(scope, update).status == "disabled"
    assert topic.read_bytes() == before
    assert len(reader.recall(scope, text="周报", limit=3)) == 1


@pytest.mark.parametrize(("changes", "source_text"), [
    ({"durable": False}, SOURCE),
    ({"evidence": "仅本次用这份格式"}, "仅本次用这份格式"),
    ({"body": "API_KEY=sk-fake-test-key-1234"}, SOURCE),
    ({"evidence": "项目决定"}, "这里没有可核对出处"),
    ({"source_kind": "tool"}, SOURCE),
    ({"body": SOURCE}, SOURCE),
    ({"note_id": "../unsafe"}, SOURCE),
])
def test_rejects_unverified_sensitive_or_temporary_candidates(notes_location, changes, source_text):
    from memory.notes import InvalidNoteCandidateError

    paths, scope = notes_location
    writer = _store(MemoryReader(paths=paths))
    with pytest.raises(InvalidNoteCandidateError):
        writer.validate(scope, candidate=_candidate(**changes), source_text=source_text)
    assert not paths.root.exists()


def test_pending_intent_survives_reopen_and_only_settles_once(notes_location):
    paths, scope = notes_location
    reader = MemoryReader(paths=paths)
    writer = _store(reader)
    pending = writer.validate(scope, candidate=_candidate(), source_text=SOURCE)
    directory = SessionDirectory(paths.sessions_db, clock=lambda: NOW)
    chat = directory.create(scope)
    request = IncomingRequest("cli", scope.principal_id, "r1", NOW, CliPayload(SOURCE), AgentRef("a", "v1"),
                              thread_id=chat.thread_id)

    @contextmanager
    def open_store():
        with open_memory_checkpoints(paths.sessions_db):
            yield ConversationStore(directory)

    with open_store() as store:
        claim = store.claim(scope, request)
        assert store.pending_notes(claim) == ()
        response = OutgoingResponse(request.request_id, reply="已收到")
        store.complete(claim, text=SOURCE, response=response, pending_notes=(pending,))

    with open_store() as store:
        replay = store.claim(scope, request)
        assert replay.status == "replay"
        recovered, = store.pending_notes(replay)
        assert recovered == pending
        assert writer.apply(scope, recovered).status == "applied"

    with open_store() as store:
        replay = store.claim(scope, request)
        recovered, = store.pending_notes(replay)
        assert writer.apply(scope, recovered).revision == 1
        store.finish_note(replay, recovered.note_id, outcome="applied")
        store.finish_note(replay, recovered.note_id, outcome="applied")

    with open_store() as store:
        assert store.pending_notes(store.claim(scope, request)) == ()
        assert len(store.read(scope, chat.thread_id).turns) == 1

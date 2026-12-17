import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest


NOW = datetime(2026, 12, 15, 2, tzinfo=UTC)


def test_resolves_all_memory_paths_from_one_root(tmp_path):
    from memory.scope import MemoryPaths, resolve_scope

    data_root = tmp_path / "app"
    workspace = tmp_path / "repo"
    paths = MemoryPaths(data_root)
    first = resolve_scope("local:1", workspace=workspace)
    second = resolve_scope("local:2", workspace=workspace)
    other_project = resolve_scope("local:1", workspace=tmp_path / "other")
    user_only = resolve_scope("local:1", workspace=None)

    assert paths.root == data_root.resolve() / "memory"
    assert paths.sessions_db == paths.root / "sessions-text.sqlite3"
    user_rule = paths.rule_file(first, level="user")
    project_rule = paths.rule_file(first, level="project")
    user_notes = paths.note_dir(first, level="user")
    project_notes = paths.note_dir(first, level="project")

    assert user_rule.parent.parent == paths.root / "rules" / "users"
    assert project_rule.parent.parent == paths.root / "rules" / "projects"
    assert user_rule.name == project_rule.name == "INSTRUCTIONS.md"
    assert user_notes.parent == paths.root / "notes" / "users"
    assert project_notes.parent == user_notes / "projects"
    assert paths.rule_file(second, level="project") == project_rule
    assert paths.rule_file(second, level="user") != user_rule
    assert paths.note_dir(second, level="project") != project_notes
    assert paths.note_dir(other_project, level="project") != project_notes
    assert paths.rule_file(user_only, level="user") == user_rule
    assert paths.note_dir(user_only, level="user") == user_notes
    assert paths.rule_file(user_only, level="project") is None
    assert paths.note_dir(user_only, level="project") is None
    assert not data_root.exists()


def test_same_canonical_workspace_resolves_to_the_same_project(tmp_path):
    from memory.scope import resolve_scope

    workspace = tmp_path / "repo"
    workspace.mkdir()
    alias = tmp_path / "repo-alias"
    alias.symlink_to(workspace, target_is_directory=True)

    assert resolve_scope("local:1", workspace=alias) == resolve_scope("local:1", workspace=workspace)
    with pytest.raises(ValueError):
        resolve_scope("   ", workspace=workspace)


def test_memory_paths_reject_redirects_and_keep_identity_out_of_path_segments(tmp_path):
    from memory.scope import MemoryPaths, MemoryScope

    paths = MemoryPaths(tmp_path / "app")
    scope = MemoryScope("../../another-user", "../another-project")
    rule = paths.rule_file(scope, level="project")
    assert rule.parent.parent == paths.root / "rules" / "projects"

    database = paths.sessions_db
    database.parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    database.symlink_to(outside / "sessions-text.sqlite3")
    with pytest.raises(ValueError):
        _ = paths.sessions_db

    rule.parent.parent.mkdir(parents=True)
    rule.parent.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        paths.rule_file(scope, level="project")


def test_unknown_scope_level_cannot_select_project_data(tmp_path):
    from memory.scope import MemoryPaths, resolve_scope

    paths = MemoryPaths(tmp_path / "app")
    scope = resolve_scope("local:1", workspace=tmp_path / "repo")

    with pytest.raises(ValueError):
        paths.rule_file(scope, level="unknown")
    with pytest.raises(ValueError):
        paths.note_dir(scope, level="unknown")


def test_creates_and_reopens_empty_chat(tmp_path):
    from memory.scope import MemoryPaths, resolve_scope
    from memory.sessions import SessionDirectory

    db_path = MemoryPaths(tmp_path / "app").sessions_db
    scope = resolve_scope("local:1", workspace=None)
    directory = SessionDirectory(db_path, clock=lambda: NOW)

    assert directory.list(scope) == ()
    assert not db_path.exists()
    first = directory.create(scope)
    second = directory.create(scope)

    assert first.thread_id != second.thread_id
    assert first.scope == scope
    assert first.title == "新会话"
    assert first.title_source == "default"
    assert first.created_at == NOW
    assert first.last_activity_at is None
    assert first.agent_id is None
    assert first.revision == 0
    assert first.pinned is False
    assert db_path.is_file()
    assert db_path.stat().st_mode & 0o077 == 0
    reopened = SessionDirectory(db_path, clock=lambda: NOW)
    assert reopened.get(scope, first.thread_id) == first
    assert reopened.get(scope, second.thread_id) == second


def test_directory_rejects_other_scope_and_agent(tmp_path):
    from memory.scope import resolve_scope
    from memory.sessions import SessionDirectory

    workspace = tmp_path / "repo"
    scope = resolve_scope("local:1", workspace=workspace)
    directory = SessionDirectory(tmp_path / "sessions-text.sqlite3", clock=lambda: NOW)
    chat = directory.create(scope)
    for foreign_scope in (
        resolve_scope("local:2", workspace=workspace),
        resolve_scope("local:1", workspace=tmp_path / "other"),
        resolve_scope("local:1", workspace=None),
    ):
        assert directory.list(foreign_scope) == ()
        with pytest.raises(LookupError):
            directory.get(foreign_scope, chat.thread_id)
        with pytest.raises(LookupError):
            directory.rename(foreign_scope, chat.thread_id, "改名")
        with pytest.raises(LookupError):
            directory.set_pinned(foreign_scope, chat.thread_id, True)
        with pytest.raises(LookupError):
            directory.bind_agent(foreign_scope, chat.thread_id, "other-agent")

    with pytest.raises(LookupError):
        directory.bind_agent(scope, "nonexistent", "assistant")
    assert directory.get(scope, chat.thread_id) == chat
    bound = directory.bind_agent(scope, chat.thread_id, "assistant")
    assert directory.bind_agent(scope, chat.thread_id, "assistant") == bound
    with pytest.raises(LookupError):
        directory.bind_agent(scope, chat.thread_id, "other-agent")
    assert directory.list(scope) == (bound,)


def test_pins_before_recent_and_uses_stable_order(tmp_path):
    from memory.scope import resolve_scope
    from memory.sessions import SessionDirectory

    scope = resolve_scope("local:1", workspace=None)
    db_path = tmp_path / "sessions-text.sqlite3"
    later = NOW + timedelta(minutes=1)
    times = iter([NOW, later, later])
    directory = SessionDirectory(db_path, clock=lambda: next(times))
    old = directory.create(scope)
    recent = directory.create(scope)
    tied = directory.create(scope)

    pinned = directory.set_pinned(scope, old.thread_id, True)
    renamed = directory.rename(scope, old.thread_id, "  周报  ")
    assert renamed.title == "周报"
    assert renamed.title_source == "user"
    assert pinned.last_activity_at == renamed.last_activity_at == old.last_activity_at
    assert renamed.created_at == NOW

    reopened = SessionDirectory(db_path, clock=lambda: NOW)
    recent_ids = sorted([recent.thread_id, tied.thread_id])
    assert [chat.thread_id for chat in reopened.list(scope)] == [old.thread_id, *recent_ids]
    assert reopened.get(scope, old.thread_id) == renamed
    reopened.set_pinned(scope, old.thread_id, False)
    assert [chat.thread_id for chat in reopened.list(scope)] == [*recent_ids, old.thread_id]


def test_chat_list_prefers_latest_dialogue_over_creation_time(tmp_path):
    from memory.scope import resolve_scope
    from memory.sessions import SessionDirectory

    scope = resolve_scope("local:1", workspace=None)
    db_path = tmp_path / "sessions-text.sqlite3"
    later = NOW + timedelta(minutes=1)
    times = iter([NOW, later])
    directory = SessionDirectory(db_path, clock=lambda: next(times))
    older = directory.create(scope)
    newer = directory.create(scope)

    # 模拟后续提供的会话结算记录，验证目录排序优先使用最后对话时间。
    latest = later + timedelta(minutes=1)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE conversations SET last_activity_at = ? WHERE thread_id = ?",
            (latest.isoformat(timespec="microseconds"), older.thread_id),
        )

    assert [chat.thread_id for chat in directory.list(scope)] == [older.thread_id, newer.thread_id]
    assert directory.get(scope, older.thread_id).last_activity_at == latest


def test_manual_title_rejects_terminal_control_characters(tmp_path):
    from memory.scope import resolve_scope
    from memory.sessions import SessionDirectory

    scope = resolve_scope("local:1", workspace=None)
    directory = SessionDirectory(tmp_path / "sessions-text.sqlite3", clock=lambda: NOW)
    chat = directory.create(scope)

    with pytest.raises(ValueError):
        directory.rename(scope, chat.thread_id, "周报\x9b31m")
    assert directory.get(scope, chat.thread_id) == chat


def test_concurrent_agent_binding_keeps_one_owner(tmp_path):
    from memory.scope import resolve_scope
    from memory.sessions import SessionDirectory

    scope = resolve_scope("local:1", workspace=None)
    db_path = tmp_path / "sessions-text.sqlite3"
    directory = SessionDirectory(db_path, clock=lambda: NOW)
    chat = directory.create(scope)
    barrier = Barrier(2, timeout=5)

    def bind(agent_id):
        contender = SessionDirectory(db_path, clock=lambda: NOW)
        barrier.wait()
        try:
            return contender.bind_agent(scope, chat.thread_id, agent_id).agent_id
        except LookupError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(bind, ("first-agent", "second-agent"))

    assert (first is None) != (second is None)
    assert directory.get(scope, chat.thread_id).agent_id == (first or second)

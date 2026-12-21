"""诊断、维护和按作用域清理已持久化的记忆。"""

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from typing import Literal

from langgraph.checkpoint.sqlite import SqliteSaver

from common.contracts import TERMINAL_EXECUTION_STATUSES

from .checkpoints import _checkpoint_write_lock, execution_checkpoint_key
from .context import BudgetDiagnostics, CompactResult
from .notes import _PROJECT_GENERATION, _deleted_revision, _project_generation, _read_topic, _replace_file, NoteStore
from .reading import _TEXT_BUDGET_BYTES, _read_at, MemoryIndexEntry, MemoryReader
from .runtime import MemoryRuntime
from .scope import _NOTE_ID, _open_directory, MemoryLevel, MemoryPaths, MemoryScope
from .sessions import Conversation, ConversationNotAccessibleError, SessionDirectory
from .turns import _has_table, _timestamp, read_history
from .usage import UsageStore, UsageSummary


@dataclass(frozen=True)
class ContextDiagnostics:
    budget: BudgetDiagnostics
    usage: UsageSummary
    sources: tuple[str, ...]
    summary_revision: int | None


@dataclass(frozen=True)
class NoteVersion:
    note_id: str
    revision: int
    digest: str


@dataclass(frozen=True)
class DeletionPlan:
    scope: MemoryScope
    kind: Literal["conversation", "project_notes", "note"]
    target: str
    items: tuple[str, ...]
    revision: str = ""
    reason: str | None = None
    notes: tuple[NoteVersion, ...] = ()
    generation: int = 0
    level: MemoryLevel = "project"
    title: str | None = None


@dataclass(frozen=True)
class DeletionResult:
    completed: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    reason: str | None = None


class DeletionConflictError(ValueError):
    def __init__(self) -> None:
        super().__init__("删除目标或版本已变化，请重新预览。")


class MemoryMaintenance:
    def __init__(self, paths: MemoryPaths, directory: SessionDirectory, saver: SqliteSaver, reader: MemoryReader,
                 notes: NoteStore, usage: UsageStore, runtime: MemoryRuntime, *,
                 system_prompt: Callable[[Conversation], str], retention_days: int | None = 30) -> None:
        self._paths = paths
        self._directory = directory
        self._saver = saver
        self._reader = reader
        self._notes = notes
        self._usage = usage
        self._runtime = runtime
        self._system_prompt = system_prompt
        self._retention_days = retention_days

    def _db_path(self) -> Path:
        path = self._paths.sessions_db
        if self._directory.db_path != path or Path(self._saver.conn.execute("PRAGMA database_list").fetchone()[2]) != path:
            raise ValueError("无法确认会话库与检查点的统一存储路径。")
        return path

    def inspect(self, scope: MemoryScope, thread_id: str) -> ContextDiagnostics:
        self._db_path()
        with self._directory._existing("ro") as conn:
            if conn is None:
                raise ConversationNotAccessibleError()
            conn.execute("BEGIN")
            chat = self._directory._get(conn, scope, thread_id)
            history = read_history(conn, chat.thread_id)
        prepared = self._runtime.inspect_context(scope, history, system_prompt=self._system_prompt(chat))
        sources = ["Agent 系统指令"] if prepared.rules.system else []
        sources.extend(str(rule.path) for rule in (prepared.rules.project, prepared.rules.user) if rule is not None)
        sources.extend(f"{note.path}（出处 {note.source}）" for note in prepared.notes)
        if prepared.summary is not None:
            sources.append(f"会话摘要至第 {prepared.summary.through_sequence} 轮")
        if prepared.recent_turns:
            sources.append(f"会话原文 {len(prepared.recent_turns)} 轮")
        revision = prepared.summary.revision if prepared.summary is not None else None
        return ContextDiagnostics(prepared.diagnostics, self._usage.summarize(scope, thread_id), tuple(sources), revision)

    def compact(self, scope: MemoryScope, thread_id: str, *, operation_id: str) -> CompactResult:
        self._db_path()
        return self._runtime.compact(scope, thread_id, operation_id=operation_id)

    def _conversation_plan(self, conn: sqlite3.Connection, chat: Conversation) -> DeletionPlan:
        thread_id = chat.thread_id
        turns = conn.execute("SELECT state, run_id, execution_status FROM turns WHERE thread_id = ?", (thread_id,)
                             ).fetchall() if _has_table(conn, "turns") else ()
        unresolved = any(
            row["state"] != "complete" or row["execution_status"] == "waiting"
            or (row["run_id"] and row["execution_status"] not in TERMINAL_EXECUTION_STATUSES)
            for row in turns
        )
        compaction = conn.execute(
            "SELECT 1 FROM conversations WHERE thread_id = ? AND compaction_until > ?",
            (thread_id, _timestamp(self._directory.now())),
        ).fetchone()
        keys = []
        for run_id in sorted({row["run_id"] for row in turns if row["run_id"]}):
            shared = conn.execute("SELECT 1 FROM turns WHERE run_id = ? AND thread_id != ? LIMIT 1",
                                  (run_id, thread_id)).fetchone()
            if shared is None:
                keys.append(execution_checkpoint_key(run_id))
        reason = "会话存在处理中、待审批或待核对的请求。" if unresolved or compaction else None
        revision = sha256(repr((chat, tuple(keys))).encode("utf-8")).hexdigest()
        return DeletionPlan(chat.scope, "conversation", thread_id, tuple(keys), revision, reason, title=chat.title)

    def preview_delete(self, scope: MemoryScope, thread_id: str) -> DeletionPlan:
        self._db_path()
        with self._directory._existing("ro") as conn:
            if conn is None:
                raise ConversationNotAccessibleError()
            conn.execute("BEGIN")
            return self._conversation_plan(conn, self._directory._get(conn, scope, thread_id))

    def delete_conversation(self, scope: MemoryScope, plan: DeletionPlan) -> DeletionResult:
        if plan.kind != "conversation" or plan.scope != scope:
            raise DeletionConflictError()
        path = self._db_path()
        thread_id = plan.target
        try:
            with _checkpoint_write_lock(path), closing(self._directory._connect("rw")) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                current = self._conversation_plan(conn, self._directory._get(conn, scope, thread_id))
                if current.reason is not None:
                    return DeletionResult(skipped=(thread_id,), reason=current.reason)
                if current != plan:
                    raise DeletionConflictError()
                # 轮次、用量与 Run 快照位于同一库。统一提交，失败时可完整重试。
                for table in ("checkpoints", "writes"):
                    if _has_table(conn, table):
                        conn.executemany(f"DELETE FROM {table} WHERE thread_id = ?", [(key,) for key in plan.items])
                conn.execute("DELETE FROM conversations WHERE thread_id = ?", (thread_id,))
        except (sqlite3.Error, OSError):
            return DeletionResult(pending=(thread_id, *plan.items), reason="会话清理失败，可重新确认后重试。")
        return DeletionResult(completed=(thread_id, *plan.items))

    def prune_due(self, scope: MemoryScope) -> DeletionResult:
        if self._retention_days is None:
            return DeletionResult()
        try:
            if type(self._retention_days) is not int or self._retention_days <= 0:
                raise ValueError()
            before = self._directory.now() - timedelta(days=self._retention_days)
        except (OverflowError, ValueError):
            return DeletionResult(reason="会话保留期配置无效，已暂停清理。")
        return self.prune_expired(scope, before=before)

    def prune_expired(self, scope: MemoryScope, *, before: datetime) -> DeletionResult:
        if (type(self._retention_days) is not int or self._retention_days <= 0
                or not isinstance(before, datetime) or before.utcoffset() is None):
            return DeletionResult(reason="会话保留期配置或边界时间无效，已暂停清理。")
        try:
            self._db_path()
            targets = [chat.thread_id for chat in self._directory.list(scope)
                       if (chat.last_activity_at or chat.created_at) < before]
        except (OSError, sqlite3.Error, ValueError):
            return DeletionResult(reason="无法确认会话存储路径或内容，已暂停清理。")
        completed, pending, skipped = [], [], []
        for target in targets:
            try:
                plan = self.preview_delete(scope, target)
                result = self._delete_expired_plan(scope, plan, before)
            except (OSError, ValueError, LookupError, sqlite3.Error):
                pending.append(target)
                continue
            completed.extend(result.completed)
            pending.extend(result.pending)
            skipped.extend(result.skipped)
        return DeletionResult(tuple(completed), tuple(pending), tuple(skipped),
                              "部分过期会话未完成清理。" if pending else None)

    def _delete_expired_plan(self, scope: MemoryScope, plan: DeletionPlan, before: datetime) -> DeletionResult:
        chat = self._directory.get(scope, plan.target)
        if (chat.last_activity_at or chat.created_at) >= before:
            return DeletionResult(skipped=(plan.target,))
        return self.delete_conversation(scope, plan)

    def list_notes(self, scope: MemoryScope) -> tuple[MemoryIndexEntry, ...]:
        return self._reader.read_index(scope)

    def remember(self, scope: MemoryScope, *, level: MemoryLevel, text: str) -> str:
        return self._notes.remember(scope, level=level, text=text)

    def read_note(self, scope: MemoryScope, level: MemoryLevel, note_id: str) -> tuple[NoteVersion, str]:
        path = self._paths.topic_file(scope, level=level, note_id=note_id)
        if path is None:
            raise LookupError("笔记不存在或不可访问。")
        try:
            with _open_directory(self._paths.root, path.parent) as topics:
                return _note_version(topics, note_id)
        except FileNotFoundError:
            raise LookupError("笔记不存在或不可访问。") from None

    def preview_note(self, scope: MemoryScope, level: MemoryLevel, note_id: str) -> DeletionPlan:
        version, _ = self.read_note(scope, level, note_id)
        return DeletionPlan(scope, "note", note_id, (note_id,), notes=(version,), level=level)

    def delete_note(self, scope: MemoryScope, plan: DeletionPlan) -> DeletionResult:
        if (plan.kind != "note" or plan.scope != scope or plan.level not in ("project", "user")
                or tuple(note.note_id for note in plan.notes) != (plan.target,) or not _NOTE_ID.fullmatch(plan.target)):
            raise DeletionConflictError()
        return self._delete_notes(scope, plan)

    def preview_project_notes(self, scope: MemoryScope) -> DeletionPlan:
        path = self._paths.note_dir(scope, level="project")
        if path is None:
            raise ValueError("项目笔记清理需要已授权的项目。")
        generation, versions = 0, ()
        try:
            with _open_directory(self._paths.root, path) as directory:
                generation = _project_generation(directory)
                with _open_directory(self._paths.root, path / "topics") as topics:
                    versions = _inventory(topics)
        except FileNotFoundError:
            pass
        return DeletionPlan(scope, "project_notes", str(path), tuple(note.note_id for note in versions),
                            notes=versions, generation=generation)

    def delete_project_notes(self, scope: MemoryScope, plan: DeletionPlan) -> DeletionResult:
        path = self._paths.note_dir(scope, level="project")
        if (path is None or plan.kind != "project_notes" or plan.scope != scope
                or plan.level != "project" or plan.target != str(path)):
            raise DeletionConflictError()
        return self._delete_notes(scope, plan)

    def _delete_notes(self, scope: MemoryScope, plan: DeletionPlan) -> DeletionResult:
        with self._notes._locked(scope, plan.level) as (directory, topics, deleted):
            try:
                self._notes._repair_index(directory, topics, deleted)
            except OSError:
                return DeletionResult(pending=plan.items or ("MEMORY.md",), reason="笔记索引暂时无法恢复，可重试。")
            versions = {note.note_id: note for note in plan.notes}
            if plan.kind == "project_notes":
                selected = {note.note_id: note for note in _inventory(topics)}
            else:
                try:
                    selected = {plan.target: _note_version(topics, plan.target)[0]}
                except FileNotFoundError:
                    selected = {}
            if any(versions.get(key) != value for key, value in selected.items()):
                raise DeletionConflictError()
            missing = versions.keys() - selected.keys()
            if any(_deleted_revision(deleted, key) != versions[key].revision + 1 for key in missing):
                raise DeletionConflictError()
            completed = sorted(missing)
            try:
                if plan.kind == "project_notes":
                    generation = _project_generation(directory)
                    if generation not in (plan.generation, plan.generation + 1):
                        raise DeletionConflictError()
                    if generation == plan.generation:
                        _replace_file(directory, _PROJECT_GENERATION, str(generation + 1).encode("ascii"))
                for key, version in selected.items():
                    self._notes._forget_locked(directory, topics, deleted, key, version.revision)
                    completed.append(key)
                self._notes._rebuild_index(directory, topics, deleted)
            except OSError:
                pending = tuple(key for key in versions if key not in completed) or ("MEMORY.md",)
                return DeletionResult(tuple(completed), pending, reason="部分笔记清理失败，可重新确认清理。")
            return DeletionResult(tuple(completed))


def _note_version(topics: int, note_id: str) -> tuple[NoteVersion, str]:
    topic = _read_topic(topics, note_id)
    if topic is None:
        raise FileNotFoundError()
    metadata, body = topic
    digest = sha256(_read_at(topics, f"{note_id}.md", _TEXT_BUDGET_BYTES + 1)).hexdigest()
    return NoteVersion(note_id, metadata["revision"], digest), body


def _inventory(topics: int) -> tuple[NoteVersion, ...]:
    ids = sorted(name[:-3] for name in os.listdir(topics) if name.endswith(".md") and _NOTE_ID.fullmatch(name[:-3]))
    return tuple(_note_version(topics, note_id)[0] for note_id in ids)

"""验证并持久化自动记忆，维护可重建的 Markdown 索引。"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from fcntl import LOCK_EX, flock
from hashlib import sha256
from stat import S_ISREG
from typing import TYPE_CHECKING, Literal, cast
from unicodedata import category
from uuid import uuid4

import yaml

from .reading import (
    _INDEX_BYTES, _INDEX_DIRTY, _INDEX_LINES, _TEXT_BUDGET_BYTES, _exists_at, _read_at, _split_topic,
    MemoryKind, MemoryReader,
)
from .scope import _NOTE_ID, MemoryLevel, MemoryScope, _open_directory
if TYPE_CHECKING:
    from .turns import PendingNote


_KINDS = {"user", "feedback", "project", "reference"}
_SUMMARY_BYTES = 240
_PROJECT_GENERATION = ".project-generation"
_CREDENTIAL = re.compile(
    r"(?:api[ _-]?key|access[ _-]?token|secret(?:[ _-]?key)?|password|密码)\s*[:=：]\s*\S+"
    r"|\bbearer\s+[A-Za-z0-9._-]{8,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|AKIA[A-Z0-9]{16})\b",
    re.IGNORECASE,
)
_TEMPORARY = re.compile(r"仅(?:限)?本次|只(?:用于|在|限于)?这次|\bone-off\b|\bthis time only\b", re.IGNORECASE)
_CROSS_PROJECT = re.compile(r"所有项目|任何项目|每个项目|跨项目|\b(?:all|every|across) projects\b", re.IGNORECASE)
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class NoteCandidate:
    note_id: str
    kind: MemoryKind
    summary: str
    body: str
    evidence: str
    durable: bool
    level: MemoryLevel | None = None
    source_kind: Literal["user", "tool", "unknown"] = "user"
    expected_revision: int | None = None


@dataclass(frozen=True)
class NoteWriteResult:
    status: Literal["applied", "conflict", "disabled"]
    revision: int | None = None


class InvalidNoteCandidateError(ValueError):
    pass


class NoteConflictError(ValueError):
    pass


class NoteStore:
    def __init__(self, reader: MemoryReader, *, clock: Callable[[], datetime]) -> None:
        self._reader = reader
        self._clock = clock

    @property
    def auto_memory_enabled(self) -> bool:
        return self._reader.auto_memory_enabled

    def validate(self, scope: MemoryScope, *, candidate: NoteCandidate, source_text: str) -> PendingNote:
        # 决策的结构化候选只依赖数据契约。生成待写意图时才需要会话存储。
        from .turns import PendingNote

        evidence = candidate.evidence.strip()
        summary, body = candidate.summary.strip(), candidate.body.strip()
        if candidate.source_kind != "user" or not evidence or evidence not in source_text:
            raise InvalidNoteCandidateError("记忆候选需要来自本轮用户输入的可核对出处。")
        if not candidate.durable or _TEMPORARY.search(evidence):
            raise InvalidNoteCandidateError("临时要求留在当前会话。")
        if source_text.strip() in body or _CREDENTIAL.search("\n".join((evidence, summary, body))):
            raise InvalidNoteCandidateError("记忆候选包含原始输入或疑似凭据。")
        level = candidate.level if candidate.level is not None else "project"
        if level == "user" and (candidate.kind not in {"user", "feedback"} or not _CROSS_PROJECT.search(evidence)):
            raise InvalidNoteCandidateError("用户级笔记需要明确适用于多个项目的个人偏好或纠正。")
        _validate_fields(scope, level, candidate.note_id, candidate.kind, summary, body, candidate.expected_revision)
        # 出处只保存用户输入的指纹。待写意图同时由原会话的请求记录关联。
        source = "user-input:sha256:" + sha256(source_text.encode("utf-8")).hexdigest()
        generation = 0
        if level == "project":
            paths = self._reader.paths
            try:
                with _open_directory(paths.root, paths.note_dir(scope, level="project")) as directory:
                    generation = _project_generation(directory)
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                raise InvalidNoteCandidateError("无法确认项目笔记的当前版本。") from None
        return PendingNote(uuid4().hex, candidate.note_id, level, candidate.kind, summary, body, source,
                           candidate.expected_revision, scope, generation)

    def apply(self, scope: MemoryScope, note: PendingNote) -> NoteWriteResult:
        if not self._reader.auto_memory_enabled:
            return NoteWriteResult("disabled")
        if note.scope != scope:
            raise InvalidNoteCandidateError("记忆候选与当前主体或项目不一致。")
        _validate_fields(scope, note.level, note.note_id, note.kind, note.summary, note.body, note.expected_revision)
        if (not _NOTE_ID.fullmatch(note.candidate_id) or not re.fullmatch(r"user-input:sha256:[0-9a-f]{64}", note.source)
                or _CREDENTIAL.search(f"{note.summary}\n{note.body}")):
            raise InvalidNoteCandidateError("记忆候选的标识、出处或内容无效。")

        with self._locked(scope, note.level) as (directory, topics, deleted):
            self._repair_index(directory, topics, deleted)
            if note.level == "project" and note.generation != _project_generation(directory):
                return NoteWriteResult("conflict")
            current = _read_topic(topics, note.note_id)
            revision = _revision_of(current, deleted, note.note_id)
            if current is not None and current[0].get("candidate_id") == note.candidate_id:
                metadata, body = current
                if (metadata["revision"], metadata.get("type"), metadata.get("source"), metadata.get("summary"), body) == (
                    revision, note.kind, note.source, note.summary, note.body,
                ):
                    return NoteWriteResult("applied", revision)
                return NoteWriteResult("conflict", revision)
            if revision != note.expected_revision:
                return NoteWriteResult("conflict", revision)

            next_revision = (revision or 0) + 1
            now = self._clock()
            if now.utcoffset() is None:
                raise ValueError("记忆更新时间需要包含时区。")
            metadata = yaml.safe_dump({
                "type": note.kind, "title": _index_title(note.summary), "summary": note.summary,
                "source": note.source, "revision": next_revision, "candidate_id": note.candidate_id,
                "modified": now.astimezone(UTC).isoformat(timespec="microseconds"),
            }, allow_unicode=True, sort_keys=False)
            payload = f"---\n{metadata}---\n{note.body}\n".encode("utf-8")
            if len(payload) > _TEXT_BUDGET_BYTES:
                raise InvalidNoteCandidateError("记忆主题超出文件字节预算。")
            # 标记先落盘，再替换正文。索引替换中断后可从各主题的元数据恢复。
            _replace_file(directory, _INDEX_DIRTY, b"pending\n")
            _replace_file(topics, f"{note.note_id}.md", payload)
            self._rebuild_index(directory, topics, deleted)
            return NoteWriteResult("applied", next_revision)

    def remember(self, scope: MemoryScope, *, level: MemoryLevel, text: str) -> str:
        """显式命令的正文和作用域由用户直接给出。"""
        from .turns import PendingNote

        if not self.auto_memory_enabled:
            raise ValueError("当前记忆写入已停用。")
        body = text.strip()
        if _CREDENTIAL.search(body):
            raise InvalidNoteCandidateError("记忆内容包含疑似凭据。")
        digest = sha256(body.encode("utf-8")).hexdigest()
        note_id = f"manual-{digest[:24]}"
        kind = "user" if level == "user" else "project"
        title = "".join(char for char in (body.splitlines()[0] if body else "") if category(char) != "Cc")[:60]
        _validate_fields(scope, level, note_id, kind, title, body, None)
        with self._locked(scope, level) as (directory, topics, deleted):
            current = _read_topic(topics, note_id)
            revision = _revision_of(current, deleted, note_id)
            generation = _project_generation(directory) if level == "project" else 0
        note = PendingNote(digest[:32], note_id, level, kind, title, body, "user-input:sha256:" + digest,
                           revision, scope, generation)
        if self.apply(scope, note).status != "applied":
            raise NoteConflictError("记忆未保存，笔记版本已变化。")
        return note_id

    def forget(self, scope: MemoryScope, note_id: str, *, expected_revision: int) -> None:
        if not _NOTE_ID.fullmatch(note_id) or type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("删除记忆需要可用的笔记标识和修订号。")
        level = "user" if scope.project_id is None else "project"
        with self._locked(scope, level) as (directory, topics, deleted):
            self._repair_index(directory, topics, deleted)
            if self._forget_locked(directory, topics, deleted, note_id, expected_revision):
                self._rebuild_index(directory, topics, deleted)

    @staticmethod
    def _forget_locked(directory: int, topics: int, deleted: int, note_id: str, expected_revision: int) -> bool:
        topic = _read_topic(topics, note_id)
        if topic is None and _deleted_revision(deleted, note_id) == expected_revision + 1:
            return False
        if topic is None or _revision_of(topic, deleted, note_id) != expected_revision:
            raise NoteConflictError("笔记内容已变化，请重新核对修订号。")
        _replace_file(directory, _INDEX_DIRTY, b"pending\n")
        _replace_file(deleted, note_id, str(expected_revision + 1).encode("ascii"))
        _remove_file(topics, f"{note_id}.md")
        return True

    def rebuild_index(self, scope: MemoryScope) -> None:
        level = "user" if scope.project_id is None else "project"
        with self._locked(scope, level) as (directory, topics, deleted):
            self._rebuild_index(directory, topics, deleted)

    @contextmanager
    def _locked(self, scope: MemoryScope, level: MemoryLevel) -> Iterator[tuple[int, int, int]]:
        paths = self._reader.paths
        path = paths.note_dir(scope, level=level)
        if path is None:
            raise InvalidNoteCandidateError("项目笔记需要已授权的项目作用域。")
        with _open_directory(paths.root, path, create=True) as directory:
            flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            lock = os.open(".notes.lock", flags, 0o600, dir_fd=directory)
            try:
                if not S_ISREG(os.fstat(lock).st_mode):
                    raise ValueError("笔记锁需要是普通文件。")
                flock(lock, LOCK_EX)
                with (_open_directory(paths.root, path / "topics", create=True) as topics,
                      _open_directory(paths.root, path / ".deleted", create=True) as deleted):
                    yield directory, topics, deleted
            finally:
                os.close(lock)

    def _repair_index(self, directory: int, topics: int, deleted: int) -> None:
        if _exists_at(directory, _INDEX_DIRTY):
            self._rebuild_index(directory, topics, deleted)

    @staticmethod
    def _rebuild_index(directory: int, topics: int, deleted: int) -> None:
        entries: list[tuple[str, str, bytes]] = []
        for filename in os.listdir(topics):
            note_id, suffix = os.path.splitext(filename)
            if suffix != ".md" or not _NOTE_ID.fullmatch(note_id):
                continue
            try:
                topic = _read_topic(topics, note_id)
            except (OSError, ValueError):
                _LOG.warning("索引重建跳过无法读取或格式无效的主题 %s。", note_id)
                continue
            if topic is None:
                continue
            metadata, body = topic
            deleted_revision = _deleted_revision(deleted, note_id)
            if deleted_revision is not None and deleted_revision >= metadata["revision"]:
                # 已确认的删除如果尚未完成，保留异常与待重建标记以便之后继续。
                _remove_file(topics, filename)
                continue
            summary = metadata.get("summary") or body.splitlines()[0]
            title = metadata.get("title") or summary
            if not _valid_summary(summary) or not _valid_summary(title):
                _LOG.warning("索引重建跳过标题或简述无效的主题 %s。", note_id)
                continue
            line = f"- [{_index_title(title)}](topics/{filename}) [{metadata['type']}] {summary}\n"
            entries.append((str(metadata.get("modified", "")), note_id, line.encode("utf-8")))

        # 保留最新主题的短索引，预算外的主题文件继续留在磁盘。
        entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        result = bytearray()
        for _, _, entry in entries[:_INDEX_LINES]:
            if len(result) + len(entry) > _INDEX_BYTES:
                break
            result.extend(entry)
        _replace_file(directory, "MEMORY.md", result)
        if _exists_at(directory, _INDEX_DIRTY):
            _remove_file(directory, _INDEX_DIRTY)


def _project_generation(directory: int) -> int:
    try:
        generation = int(_read_at(directory, _PROJECT_GENERATION, 64))
    except FileNotFoundError:
        return 0
    if generation < 0:
        raise ValueError("项目笔记的版本无效。")
    return generation


def _valid_summary(summary: object) -> bool:
    return (isinstance(summary, str) and bool(summary.strip()) and len(summary.splitlines()) == 1
            and all(category(char) != "Cc" for char in summary) and len(summary.encode("utf-8")) <= _SUMMARY_BYTES)


def _validate_fields(
    scope: MemoryScope, level: MemoryLevel, note_id: str, kind: MemoryKind, summary: str, body: str,
    expected_revision: int | None,
) -> None:
    if level not in {"user", "project"} or (level == "project" and scope.project_id is None):
        raise InvalidNoteCandidateError("记忆候选需要可写的用户或项目作用域。")
    if not _NOTE_ID.fullmatch(note_id) or kind not in _KINDS or (level == "user" and kind not in {"user", "feedback"}):
        raise InvalidNoteCandidateError("记忆候选的笔记标识或类型无效。")
    if not _valid_summary(summary) or not body or len(body.encode("utf-8")) > _TEXT_BUDGET_BYTES:
        raise InvalidNoteCandidateError("记忆候选需要在预算内提供单行简述和正文。")
    if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 1):
        raise InvalidNoteCandidateError("记忆修订号须为正整数。")


def _index_title(title: str) -> str:
    return title.replace("[", "（").replace("]", "）")


def _read_topic(topics: int, note_id: str) -> tuple[dict, str] | None:
    try:
        content = _read_at(topics, f"{note_id}.md", _TEXT_BUDGET_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(content) > _TEXT_BUDGET_BYTES:
        raise ValueError("记忆主题超出读取预算。")
    metadata, body = _split_topic(content.decode("utf-8-sig"))
    revision, source, kind = metadata.get("revision"), metadata.get("source"), metadata.get("type")
    if (not isinstance(kind, str) or kind not in _KINDS or type(revision) is not int or revision < 1
            or not isinstance(source, str) or not source.strip() or not body):
        raise ValueError("记忆主题需要类型、来源、正整数修订号和正文。")
    return metadata, body


def _deleted_revision(deleted: int, note_id: str) -> int | None:
    try:
        content = _read_at(deleted, note_id, 64)
    except FileNotFoundError:
        return None
    revision = int(content)
    if revision < 1:
        raise ValueError("记忆删除标记需要有效的修订号。")
    return revision


def _revision_of(current: tuple[dict, str] | None, deleted: int, note_id: str) -> int | None:
    previous = cast(int, current[0]["revision"]) if current is not None else 0
    return max(previous, _deleted_revision(deleted, note_id) or 0) or None


def _replace_file(directory: int, name: str, content: bytes | bytearray) -> None:
    temporary = f".tmp-{uuid4().hex}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        if _exists_at(directory, temporary):
            os.unlink(temporary, dir_fd=directory)


def _remove_file(directory: int, name: str) -> None:
    os.unlink(name, dir_fd=directory)
    os.fsync(directory)

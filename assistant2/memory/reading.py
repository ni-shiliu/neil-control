"""从统一记忆目录读取固定规则和相关的 Markdown 笔记。"""

import logging
import os
import re
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG
from typing import Literal, cast
from unicodedata import normalize

import yaml

from .scope import MemoryLevel, MemoryPaths, MemoryScope, _open_directory


MemoryKind = Literal["user", "feedback", "project", "reference"]
_LEVELS: tuple[MemoryLevel, ...] = ("project", "user")
_INDEX_LINES = 200
_INDEX_BYTES = 25_000
_TEXT_BUDGET_BYTES = 32_000
_INDEX_DIRTY = ".index-dirty"
_INDEX_ENTRY = re.compile(
    r"- \[(?P<title>[^\[\]]+)\]\(topics/(?P<id>[A-Za-z0-9_][A-Za-z0-9_-]{0,127})\.md\)"
    r"\s+\[(?P<kind>user|feedback|project|reference)\]\s+(?P<summary>.+)"
)
_HAN = "\u3400-\u9fff"
_WORDS = re.compile(rf"[{_HAN}]+|[^\W_{_HAN}]+")
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class RuleFile:
    path: Path
    text: str


@dataclass(frozen=True)
class Rules:
    system: str
    project: RuleFile | None = None
    user: RuleFile | None = None


@dataclass(frozen=True)
class MemoryIndexEntry:
    scope: MemoryScope
    note_id: str
    kind: MemoryKind
    title: str
    summary: str

    @property
    def level(self) -> MemoryLevel:
        return "user" if self.scope.project_id is None else "project"


@dataclass(frozen=True)
class MemoryNote:
    entry: MemoryIndexEntry
    body: str
    source: str
    revision: int
    path: Path


class RequiredRuleError(ValueError):
    def __init__(self, level: MemoryLevel) -> None:
        self.level = level
        rule = "项目规则" if level == "project" else "用户规则"
        super().__init__(f"必需的{rule}无法读取。")


class MemoryReader:
    def __init__(
        self, *, paths: MemoryPaths, required_rules: Collection[MemoryLevel] = (),
        rule_budget_bytes: int = _TEXT_BUDGET_BYTES, note_budget_bytes: int = _TEXT_BUDGET_BYTES,
        auto_memory_enabled: bool = True,
    ) -> None:
        if not set(required_rules).issubset(_LEVELS):
            raise ValueError("必需规则只能指定用户级或项目级。")
        if rule_budget_bytes <= 0 or note_budget_bytes <= 0:
            raise ValueError("记忆读取的字节预算须为正数。")
        self.paths = paths
        self.auto_memory_enabled = auto_memory_enabled
        self._required_rules = frozenset(required_rules)
        self._rule_budget_bytes = rule_budget_bytes
        self._note_budget_bytes = note_budget_bytes

    def read_rules(self, scope: MemoryScope, *, system_prompt: str) -> Rules:
        files: dict[MemoryLevel, RuleFile] = {}
        remaining = self._rule_budget_bytes
        # 为必需规则先留预算。结果仍按系统、项目和用户各自的来源交给调用方。
        for level in sorted(_LEVELS, key=lambda item: item not in self._required_rules):
            try:
                path = self.paths.rule_file(scope, level=level)
                if path is None:
                    continue
                content = _read_prefix(self.paths.root, path, remaining + 1)
                if len(content) > remaining:
                    raise ValueError("规则超出读取预算。")
                files[level] = RuleFile(path, content.decode("utf-8-sig"))
                remaining -= len(content)
            except FileNotFoundError as error:
                if level in self._required_rules:
                    raise RequiredRuleError(level) from error
            except (OSError, ValueError) as error:
                if level in self._required_rules:
                    raise RequiredRuleError(level) from error
                _LOG.warning("跳过无法读取或超出预算的 %s 规则。", level)
        return Rules(system_prompt, files.get("project"), files.get("user"))

    def read_index(self, scope: MemoryScope) -> tuple[MemoryIndexEntry, ...]:
        if not self.auto_memory_enabled:
            return ()
        entries: list[MemoryIndexEntry] = []
        for level in _LEVELS:
            try:
                path = self.paths.index_file(scope, level=level)
                if path is None:
                    continue
                content = _read_prefix(self.paths.root, path, _INDEX_BYTES + 1)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                _LOG.warning("跳过无法读取的 %s 记忆索引。", level)
                continue
            index_scope = scope if level == "project" else MemoryScope(scope.principal_id, None)
            entries.extend(_parse_index(content, index_scope, level))
        return tuple(entries)

    def recall(self, scope: MemoryScope, *, text: str, limit: int) -> tuple[MemoryNote, ...]:
        if limit < 0:
            raise ValueError("召回条数不能为负数。")
        query = _terms(text)
        if not self.auto_memory_enabled or limit == 0 or not query:
            return ()

        ranked = [(_relevance(entry, query), entry) for entry in self.read_index(scope)]
        ranked = sorted(
            ((score, entry) for score, entry in ranked if score),
            key=lambda item: (-item[0], item[1].level != "project", item[1].note_id),
        )
        notes: list[MemoryNote] = []
        remaining = self._note_budget_bytes
        # 筛选阶段只读索引。仅打开命中的前 limit 个正文，并对返回内容使用同一份字节预算。
        for _, entry in ranked[:limit]:
            if remaining == 0:
                break
            try:
                path = self.paths.topic_file(entry.scope, level=entry.level, note_id=entry.note_id)
                if path is None:
                    continue
                content = _read_prefix(self.paths.root, path, remaining + 1)
                if len(content) > remaining:
                    _LOG.warning("跳过超出召回预算的记忆主题 %s。", entry.note_id)
                    continue
                notes.append(_parse_topic(content.decode("utf-8-sig"), path, entry))
                remaining -= len(content)
            except (OSError, ValueError):
                _LOG.warning("跳过无法读取或格式无效的记忆主题 %s。", entry.note_id)
        return tuple(notes)


def _read_prefix(root: Path, path: Path, size: int) -> bytes:
    with _open_directory(root, path.parent) as directory:
        if path.name == "MEMORY.md" and _exists_at(directory, _INDEX_DIRTY):
            raise ValueError("记忆索引等待重建。")
        return _read_at(directory, path.name, size)


def _exists_at(directory: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _read_at(directory: int, name: str, size: int) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb", buffering=0) as file:
        if not S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("只读取普通的记忆文件。")
        return file.read(size)


def _parse_index(content: bytes, scope: MemoryScope, level: MemoryLevel) -> list[MemoryIndexEntry]:
    truncated = len(content) > _INDEX_BYTES
    if truncated:
        # 先按字节截断并丢弃尾部半行，再按 UTF-8 解码，避免中文被切断时产生虚假的索引条目。
        prefix = content[:_INDEX_BYTES]
        content = prefix if content[_INDEX_BYTES:] == b"\n" else prefix[:prefix.rfind(b"\n") + 1]
    lines = content.splitlines()
    if truncated or len(lines) > _INDEX_LINES:
        _LOG.warning("%s 记忆索引超出 200 行或 25 KB，只读取预算内的完整行。", level)

    entries: dict[str, MemoryIndexEntry] = {}
    for number, line in enumerate(lines[:_INDEX_LINES], start=1):
        try:
            text = line.decode("utf-8-sig").strip()
        except UnicodeDecodeError:
            _LOG.warning("%s 记忆索引条目无效，行号 %d。", level, number)
            continue
        if not text or text.startswith("#"):
            continue
        match = _INDEX_ENTRY.fullmatch(text)
        if not match or not match["title"].strip():
            _LOG.warning("%s 记忆索引条目无效，行号 %d。", level, number)
            continue
        note_id = match["id"]
        if note_id not in entries:
            entries[note_id] = MemoryIndexEntry(
                scope, note_id, cast(MemoryKind, match["kind"]), match["title"].strip(), match["summary"].strip(),
            )
    return list(entries.values())


def _terms(text: str) -> set[str]:
    terms: set[str] = set()
    for word in _WORDS.findall(normalize("NFKC", text).casefold()):
        if "\u3400" <= word[0] <= "\u9fff" and len(word) > 1:
            terms.update(word[i:i + 2] for i in range(len(word) - 1))
        else:
            terms.add(word)
    return terms


def _relevance(entry: MemoryIndexEntry, query: set[str]) -> int:
    return 3 * len(_terms(entry.title) & query) + len(_terms(entry.summary) & query) + int(entry.kind in query)


def _parse_topic(text: str, path: Path, entry: MemoryIndexEntry) -> MemoryNote:
    metadata, body = _split_topic(text)
    return _topic_from_parts(metadata, body, path, entry)


def _split_topic(text: str) -> tuple[dict, str]:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        raise ValueError("记忆主题缺少元数据。")
    end = next((i for i, line in enumerate(lines[1:], 1) if line.rstrip("\r\n") == "---"), None)
    if end is None:
        raise ValueError("记忆主题缺少元数据结束标记。")
    try:
        metadata = yaml.safe_load("".join(lines[1:end]))
    except (yaml.YAMLError, RecursionError) as error:
        raise ValueError("记忆主题的元数据无法解析。") from error
    if not isinstance(metadata, dict):
        raise ValueError("记忆主题需要有效的元数据对象。")
    return metadata, "".join(lines[end + 1:]).strip()


def _topic_from_parts(metadata: dict, body: str, path: Path, entry: MemoryIndexEntry) -> MemoryNote:
    if metadata.get("type") != entry.kind:
        raise ValueError("记忆主题类型与索引不一致。")
    source, revision = metadata.get("source"), metadata.get("revision")
    if not isinstance(source, str) or not source.strip() or type(revision) is not int or revision < 1 or not body:
        raise ValueError("记忆主题需要有效的来源、修订号和正文。")
    return MemoryNote(entry, body, source.strip(), revision, path)

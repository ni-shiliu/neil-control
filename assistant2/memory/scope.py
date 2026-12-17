"""从可信主体和工作区定位统一记忆目录。"""

import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from os import fsencode
from pathlib import Path
from re import compile as compile_pattern
from typing import Literal


SESSIONS_DB_NAME = "sessions-text.sqlite3"
MemoryLevel = Literal["user", "project"]
_NOTE_ID = compile_pattern(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,127}")


@dataclass(frozen=True)
class MemoryScope:
    principal_id: str
    project_id: str | None

    def __post_init__(self) -> None:
        if not isinstance(self.principal_id, str) or not self.principal_id.strip():
            raise ValueError("记忆作用域需要有效的主体标识。")
        if self.project_id is not None and (not isinstance(self.project_id, str) or not self.project_id.strip()):
            raise ValueError("记忆作用域需要有效的项目标识。")


def resolve_scope(principal_id: str, *, workspace: Path | None) -> MemoryScope:
    # 工作区的实际路径相同时，从符号链接或其他等价路径进入也使用同一项目。
    project_id = sha256(fsencode(workspace.resolve())).hexdigest() if workspace is not None else None
    return MemoryScope(principal_id, project_id)


class MemoryPaths:
    def __init__(self, data_root: Path) -> None:
        self.root = data_root.resolve() / "memory"

    @property
    def sessions_db(self) -> Path:
        return self._within_root(SESSIONS_DB_NAME)

    def rule_file(self, scope: MemoryScope, *, level: MemoryLevel) -> Path | None:
        if level == "user":
            return self._within_root("rules", "users", _directory_key(scope.principal_id), "INSTRUCTIONS.md")
        if level != "project":
            raise ValueError("记忆路径需要用户级或项目级作用域。")
        if scope.project_id is None:
            return None
        return self._within_root("rules", "projects", _directory_key(scope.project_id), "INSTRUCTIONS.md")

    def note_dir(self, scope: MemoryScope, *, level: MemoryLevel) -> Path | None:
        principal_key = _directory_key(scope.principal_id)
        if level == "user":
            return self._within_root("notes", "users", principal_key)
        if level != "project":
            raise ValueError("记忆路径需要用户级或项目级作用域。")
        if scope.project_id is None:
            return None
        return self._within_root("notes", "users", principal_key, "projects", _directory_key(scope.project_id))

    def index_file(self, scope: MemoryScope, *, level: MemoryLevel) -> Path | None:
        directory = self.note_dir(scope, level=level)
        return self._within_root(*directory.relative_to(self.root).parts, "MEMORY.md") if directory else None

    def topic_file(self, scope: MemoryScope, *, level: MemoryLevel, note_id: str) -> Path | None:
        if _NOTE_ID.fullmatch(note_id) is None:
            raise ValueError("笔记标识必须是安全的单个文件名。")
        directory = self.note_dir(scope, level=level)
        if directory is None:
            return None
        return self._within_root(*directory.relative_to(self.root).parts, "topics", f"{note_id}.md")

    def _within_root(self, *parts: str) -> Path:
        path = self.root.joinpath(*parts)
        # 根目录已规范化。拒绝重定向，避免链接指向其他主体的目录。
        if path.resolve() != path:
            raise ValueError("记忆路径不能通过符号链接重定向。")
        return path


def _directory_key(identifier: str) -> str:
    return sha256(identifier.encode("utf-8")).hexdigest()


@contextmanager
def _open_directory(root: Path, path: Path, *, create: bool = False) -> Iterator[int]:
    parts = path.relative_to(root).parts
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # 打开并固定每一级目录，后续操作用文件描述符定位，避免重新跟随路径中的链接。
    with ExitStack() as resources:
        directory = os.open(root, flags)
        resources.callback(os.close, directory)
        for part in parts:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=directory)
                except FileExistsError:
                    pass
            directory = os.open(part, flags, dir_fd=directory)
            resources.callback(os.close, directory)
        yield directory

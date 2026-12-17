"""按主体和项目读写 SQLite 会话目录。"""

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from unicodedata import category
from uuid import uuid4

from .schema import initialize_session_tables
from .scope import MemoryScope


TitleSource = Literal["default", "auto", "user"]


@dataclass(frozen=True)
class Conversation:
    thread_id: str
    scope: MemoryScope
    created_at: datetime
    agent_id: str | None = None
    title: str = "新会话"
    title_source: TitleSource = "default"
    pinned: bool = False
    last_activity_at: datetime | None = None
    revision: int = 0


class ConversationNotAccessibleError(LookupError):
    def __init__(self) -> None:
        super().__init__("会话不存在或不可访问。")


_BY_SCOPE = "principal_id = ? AND project_id IS ?"
_BY_THREAD = f"{_BY_SCOPE} AND thread_id = ?"


class SessionDirectory:
    def __init__(self, db_path: Path, *, clock: Callable[[], datetime]) -> None:
        self.db_path = db_path.absolute()
        self._clock = clock

    def now(self) -> datetime:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError("会话存储时间需要包含时区。")
        return now.astimezone(UTC)

    def create(self, scope: MemoryScope) -> Conversation:
        conversation = Conversation(uuid4().hex, scope, self.now())
        _ensure_database_file(self.db_path)
        with closing(self._connect("rw")) as conn, conn:
            initialize_session_tables(conn)
            conn.execute(
                "INSERT INTO conversations "
                "(thread_id, principal_id, project_id, created_at, title, title_source) VALUES (?, ?, ?, ?, ?, ?)",
                (conversation.thread_id, scope.principal_id, scope.project_id,
                 conversation.created_at.isoformat(timespec="microseconds"), conversation.title,
                 conversation.title_source),
            )
        return conversation

    def get(self, scope: MemoryScope, thread_id: str) -> Conversation:
        with self._existing("ro") as conn:
            if conn is None:
                raise ConversationNotAccessibleError()
            return self._get(conn, scope, thread_id)

    def list(self, scope: MemoryScope) -> tuple[Conversation, ...]:
        with self._existing("ro") as conn:
            if conn is None:
                return ()
            rows = conn.execute(
                f"SELECT * FROM conversations WHERE {_BY_SCOPE} "
                "ORDER BY pinned DESC, COALESCE(last_activity_at, created_at) DESC, thread_id",
                (scope.principal_id, scope.project_id),
            )
            return tuple(_to_conversation(row, scope) for row in rows)

    def bind_agent(self, scope: MemoryScope, thread_id: str, agent_id: str) -> Conversation:
        with self._existing("rw") as conn:
            if conn is None:
                raise ConversationNotAccessibleError()
            with conn:
                self._bind_agent(conn, scope, thread_id, agent_id)
                return self._get(conn, scope, thread_id)

    def _bind_agent(self, conn: sqlite3.Connection, scope: MemoryScope, thread_id: str, agent_id: str) -> None:
        if not agent_id.strip():
            raise ValueError("会话需要有效的 Agent 标识。")
        # 同一次写入核对归属和已有绑定，两个进程同时绑定时也只有一个身份能成功。
        result = conn.execute(
            f"UPDATE conversations SET agent_id = ? WHERE {_BY_THREAD} AND (agent_id IS NULL OR agent_id = ?)",
            (agent_id, scope.principal_id, scope.project_id, thread_id, agent_id),
        )
        if result.rowcount != 1:
            raise ConversationNotAccessibleError()

    def _record_completed_turn(
        self, conn: sqlite3.Connection, scope: MemoryScope, thread_id: str, *,
        completed_at: datetime, title: str,
    ) -> None:
        activity = completed_at.isoformat(timespec="microseconds")
        # 同事务更新会话目录和请求索引，迟到的回执不能覆盖用户标题或把活动时间倒退。
        result = conn.execute(
            "UPDATE conversations SET revision = revision + 1, "
            "last_activity_at = MAX(COALESCE(last_activity_at, ?), ?), "
            "title = CASE WHEN title_source = 'default' THEN ? ELSE title END, "
            "title_source = CASE WHEN title_source = 'default' THEN 'auto' ELSE title_source END "
            f"WHERE {_BY_THREAD}",
            (activity, activity, title, scope.principal_id, scope.project_id, thread_id),
        )
        if result.rowcount != 1:
            raise ConversationNotAccessibleError()

    def rename(self, scope: MemoryScope, thread_id: str, title: str) -> Conversation:
        title = title.strip()
        if len(title.splitlines()) != 1 or any(category(char) == "Cc" for char in title):
            raise ValueError("会话标题需要是非空的单行文本。")
        return self._update(scope, thread_id, "title = ?, title_source = 'user'", (title,))

    def set_pinned(self, scope: MemoryScope, thread_id: str, pinned: bool) -> Conversation:
        return self._update(scope, thread_id, "pinned = ?", (int(pinned),))

    def _connect(self, mode: Literal["ro", "rw"]) -> sqlite3.Connection:
        conn = sqlite3.connect(f"{self.db_path.as_uri()}?mode={mode}", uri=True)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _existing(self, mode: Literal["ro", "rw"]) -> Iterator[sqlite3.Connection | None]:
        try:
            self.db_path.stat()
        except FileNotFoundError:
            yield None
            return
        with closing(self._connect(mode)) as conn:
            # 首次建库时，另一个进程可能先看到文件，之后才看到会话表。
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'conversations'",
            ).fetchone()
            yield conn if table else None

    def _get(self, conn: sqlite3.Connection, scope: MemoryScope, thread_id: str) -> Conversation:
        row = conn.execute(
            f"SELECT * FROM conversations WHERE {_BY_THREAD}",
            (scope.principal_id, scope.project_id, thread_id),
        ).fetchone()
        if row is None:
            raise ConversationNotAccessibleError()
        return _to_conversation(row, scope)

    def _update(
        self, scope: MemoryScope, thread_id: str, assignment: str, values: tuple[str | int, ...],
    ) -> Conversation:
        with self._existing("rw") as conn:
            if conn is None:
                raise ConversationNotAccessibleError()
            with conn:
                result = conn.execute(
                    f"UPDATE conversations SET {assignment} WHERE {_BY_THREAD}",
                    (*values, scope.principal_id, scope.project_id, thread_id),
                )
                if result.rowcount != 1:
                    raise ConversationNotAccessibleError()
                return self._get(conn, scope, thread_id)


def _ensure_database_file(path: Path) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # 数据库可能位于已存在的目录，首次创建时明确限制文件读取权限。
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)


def _to_conversation(row: sqlite3.Row, scope: MemoryScope) -> Conversation:
    last_activity_at = row["last_activity_at"]
    return Conversation(
        thread_id=row["thread_id"],
        scope=scope,
        created_at=datetime.fromisoformat(row["created_at"]),
        agent_id=row["agent_id"],
        title=row["title"],
        title_source=row["title_source"],
        pinned=bool(row["pinned"]),
        last_activity_at=datetime.fromisoformat(last_activity_at) if last_activity_at else None,
        revision=row["revision"],
    )

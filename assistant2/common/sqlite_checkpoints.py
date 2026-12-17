"""将 LangGraph 的 SQLite 快照与中间写入保存为 TEXT。"""

import json
import sqlite3
from collections.abc import Sequence

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import WRITES_IDX_MAP, ChannelVersions, Checkpoint, CheckpointMetadata, get_checkpoint_metadata
from langgraph.checkpoint.sqlite import SqliteSaver

from .checkpoint_json import CheckpointJsonSerializer


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS checkpoints (
        thread_id TEXT NOT NULL,
        checkpoint_ns TEXT NOT NULL DEFAULT '',
        checkpoint_id TEXT NOT NULL,
        parent_checkpoint_id TEXT,
        type TEXT NOT NULL,
        checkpoint TEXT NOT NULL CHECK(typeof(checkpoint) = 'text' AND json_valid(checkpoint)),
        metadata TEXT NOT NULL CHECK(typeof(metadata) = 'text' AND json_valid(metadata)),
        PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
    )""",
    """CREATE TABLE IF NOT EXISTS writes (
        thread_id TEXT NOT NULL,
        checkpoint_ns TEXT NOT NULL DEFAULT '',
        checkpoint_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        task_path TEXT NOT NULL DEFAULT '',
        idx INTEGER NOT NULL,
        channel TEXT NOT NULL,
        type TEXT NOT NULL,
        value TEXT NOT NULL CHECK(typeof(value) = 'text' AND json_valid(value)),
        PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
    )""",
)


class TextSqliteSaver(SqliteSaver):
    def __init__(self, conn: sqlite3.Connection, *, read_only: bool = False, state_types: tuple[type, ...] = ()) -> None:
        super().__init__(conn, serde=CheckpointJsonSerializer(state_types))
        self._read_only = read_only

    def setup(self) -> None:
        if self.is_setup:
            return
        for table, columns in (("checkpoints", ("checkpoint", "metadata")), ("writes", ("value",))):
            types = {row[1]: row[2].upper() for row in self.conn.execute(f"PRAGMA table_info({table})")}
            if not types and not self._read_only:
                continue
            if any(types.get(name) != "TEXT" for name in columns):
                raise sqlite3.DatabaseError("此检查点库的格式不是文本，请使用新的数据库文件。")
        if not self._read_only:
            with self.conn:
                for statement in _SCHEMA:
                    self.conn.execute(statement)
        self.is_setup = True

    def put(self, config: RunnableConfig, checkpoint: Checkpoint, metadata: CheckpointMetadata,
            new_versions: ChannelVersions) -> RunnableConfig:
        thread = config["configurable"]
        kind, data = self.serde.dumps_typed(checkpoint)
        details = json.dumps(get_checkpoint_metadata(config, metadata), ensure_ascii=False, allow_nan=False)
        with self.cursor(transaction=False) as cursor, self.conn:
            cursor.execute(
                "INSERT OR REPLACE INTO checkpoints "
                "(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (str(thread["thread_id"]), thread["checkpoint_ns"], checkpoint["id"],
                 thread.get("checkpoint_id"), kind, data.decode("utf-8"), details),
            )
        return {"configurable": {"thread_id": thread["thread_id"], "checkpoint_ns": thread["checkpoint_ns"],
                                 "checkpoint_id": checkpoint["id"]}}

    def put_writes(self, config: RunnableConfig, writes: Sequence[tuple[str, object]], task_id: str,
                   task_path: str = "") -> None:
        thread = config["configurable"]
        conflict = "REPLACE" if all(channel in WRITES_IDX_MAP for channel, _ in writes) else "IGNORE"
        entries = []
        for index, (channel, value) in enumerate(writes):
            kind, data = self.serde.dumps_typed(value)
            entries.append((str(thread["thread_id"]), str(thread["checkpoint_ns"]), str(thread["checkpoint_id"]),
                            task_id, task_path, WRITES_IDX_MAP.get(channel, index), channel, kind, data.decode("utf-8")))
        with self.cursor(transaction=False) as cursor, self.conn:
            # 普通节点输出需要去重，运行时控制通道沿用框架的更新规则。
            cursor.executemany(
                f"INSERT OR {conflict} INTO writes "
                "(thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, idx, channel, type, value) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", entries,
            )

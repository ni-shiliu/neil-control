"""编排执行记录与 LangGraph 的 SQLite 检查点。"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic, sleep

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver

from common.contracts import AgentRef, PlanRef
from perception.inputs import CliPayload, IncomingRequest
from task_plan.contracts import Task, TaskPlan

from .contracts import RunResult


_CREATE_EXECUTIONS = """CREATE TABLE IF NOT EXISTS orchestration_executions (
    thread_id TEXT PRIMARY KEY,
    input_digest TEXT NOT NULL
)"""
_CHECKPOINT_TYPES = (IncomingRequest, CliPayload, AgentRef, PlanRef, Task, TaskPlan, RunResult)
_SQLITE_TIMEOUT = 5.0


def execution_thread_id(principal_id: str, request_id: str, plan_ref: PlanRef) -> str:
    identity = json.dumps((principal_id, request_id, plan_ref.task_id, plan_ref.version))
    return sha256(identity.encode("utf-8")).hexdigest()


def _enable_wal(connection: sqlite3.Connection) -> None:
    # 首次切换日志模式可能与另一个入口争用数据库。只在启动派发前重试。
    deadline = monotonic() + _SQLITE_TIMEOUT
    while True:
        try:
            connection.execute("PRAGMA journal_mode=WAL").fetchone()
            return
        except sqlite3.OperationalError as error:
            busy = (error.sqlite_errorcode & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
            if not busy or monotonic() >= deadline:
                raise
            sleep(0.01)


@contextmanager
def open_checkpoints(path: Path) -> Iterator[SqliteSaver]:
    path = path.absolute()
    path.parent.mkdir(parents=True, exist_ok=True)
    # 同步图会从后台线程保存检查点，由 SqliteSaver 管理连接的并发访问。
    with closing(sqlite3.connect(path, timeout=_SQLITE_TIMEOUT, check_same_thread=False)) as connection:
        _enable_wal(connection)
        serde = JsonPlusSerializer(allowed_msgpack_modules=[
            (record.__module__, record.__name__) for record in _CHECKPOINT_TYPES
        ])
        yield SqliteSaver(connection, serde=serde)


def claim_execution(connection: sqlite3.Connection, thread_id: str, text: str) -> bool:
    """提交唯一执行记录，只有成功插入的调用可以启动图。"""
    digest = sha256(text.encode("utf-8")).hexdigest()
    with connection:
        connection.execute(_CREATE_EXECUTIONS)
        inserted = connection.execute(
            "INSERT INTO orchestration_executions (thread_id, input_digest) VALUES (?, ?) "
            "ON CONFLICT(thread_id) DO NOTHING",
            (thread_id, digest),
        ).rowcount == 1
        if not inserted:
            previous = connection.execute(
                "SELECT input_digest FROM orchestration_executions WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            if previous != (digest,):
                raise ValueError("请求标识与原执行内容冲突。")
    return inserted

"""编排执行记录与 LangGraph 的 SQLite 检查点。"""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic, sleep

from langgraph.checkpoint.base import CheckpointTuple
from common.contracts import PlanRef
from common.sqlite_checkpoints import TextSqliteSaver
from perception.inputs import CliPayload, IncomingRequest
from task_plan.contracts import Task, TaskPlan

from .contracts import RunResult


_CREATE_EXECUTIONS = """CREATE TABLE IF NOT EXISTS orchestration_executions (
    thread_id TEXT PRIMARY KEY,
    input_digest TEXT NOT NULL
)"""
_SQLITE_TIMEOUT = 5.0
_STATE_TYPES = (IncomingRequest, CliPayload, Task, TaskPlan, RunResult)


@dataclass(frozen=True)
class ApprovalRecord:
    approval_id: str
    result: RunResult | None


def read_approval(path: Path, thread_id: str) -> ApprovalRecord | None:
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=_SQLITE_TIMEOUT)) as conn:
        if not any(row[1] == "approval_id" for row in conn.execute("PRAGMA table_info(orchestration_executions)")):
            return None
        row = conn.execute("SELECT approval_id, approval_result FROM orchestration_executions WHERE thread_id = ?",
                           (thread_id,)).fetchone()
        if row is None or row[0] is None:
            return None
        approval_id, result = row
        return ApprovalRecord(approval_id, RunResult(**json.loads(result)) if result is not None else None)


def claim_approval(path: Path, thread_id: str, approval_id: str, *, previous_id: str | None,
                   result: RunResult | None = None) -> bool:
    with closing(sqlite3.connect(path, timeout=_SQLITE_TIMEOUT)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(orchestration_executions)")}
        if "approval_id" not in columns:
            conn.execute("ALTER TABLE orchestration_executions ADD COLUMN approval_id TEXT")
            conn.execute("ALTER TABLE orchestration_executions ADD COLUMN approval_result TEXT")
        return conn.execute(
            "UPDATE orchestration_executions SET approval_id = ?, approval_result = ? "
            "WHERE thread_id = ? AND approval_id IS ? AND approval_id IS NOT ? "
            "AND (approval_id IS NULL OR json_extract(approval_result, '$.status') = 'waiting')",
            (approval_id, _approval_json(result), thread_id, previous_id, approval_id),
        ).rowcount == 1


def finish_approval(path: Path, thread_id: str, approval_id: str, result: RunResult) -> None:
    with closing(sqlite3.connect(path, timeout=_SQLITE_TIMEOUT)) as conn, conn:
        conn.execute(
            "UPDATE orchestration_executions SET approval_result = ? "
            "WHERE thread_id = ? AND approval_id = ? AND approval_result IS NULL",
            (_approval_json(result), thread_id, approval_id),
        )


def _approval_json(result: RunResult | None) -> str | None:
    return json.dumps(asdict(result), ensure_ascii=False) if result is not None else None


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
def open_checkpoints(path: Path) -> Iterator[TextSqliteSaver]:
    path = path.absolute()
    path.parent.mkdir(parents=True, exist_ok=True)
    # 同步图会从后台线程保存检查点，由 SqliteSaver 管理连接的并发访问。
    with closing(sqlite3.connect(path, timeout=_SQLITE_TIMEOUT, check_same_thread=False)) as connection:
        saver = TextSqliteSaver(connection, state_types=_STATE_TYPES)
        saver.setup()
        _enable_wal(connection)
        yield saver


def read_execution_checkpoint(path: Path, thread_id: str) -> tuple[bool, CheckpointTuple | None]:
    try:
        path.stat()
    except FileNotFoundError:
        return False, None
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=_SQLITE_TIMEOUT)) as conn:
        conn.execute("BEGIN")
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "orchestration_executions" not in tables or not conn.execute(
            "SELECT 1 FROM orchestration_executions WHERE thread_id = ?", (thread_id,),
        ).fetchone():
            return False, None
        # 派发权先落库，创建第一个图检查点前也可能发生中断。
        if not {"checkpoints", "writes"} <= tables:
            return True, None
        saver = TextSqliteSaver(conn, read_only=True, state_types=_STATE_TYPES)
        return True, saver.get_tuple({"configurable": {"thread_id": thread_id}})


def claim_execution(connection: sqlite3.Connection, thread_id: str, text: str, *,
                    prepare: Callable[[], None] | None = None) -> bool:
    """提交唯一执行记录，只有成功插入的调用可以启动图。"""
    digest = sha256(text.encode("utf-8")).hexdigest()
    with connection:
        if prepare is not None:
            # 串行化新派发检查和派发记录写入。准备阶段只装配本地对象，模型调用发生在提交之后。
            connection.execute("BEGIN IMMEDIATE")
        connection.execute(_CREATE_EXECUTIONS)
        if prepare is not None and not connection.execute(
            "SELECT 1 FROM orchestration_executions WHERE thread_id = ?", (thread_id,),
        ).fetchone():
            prepare()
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

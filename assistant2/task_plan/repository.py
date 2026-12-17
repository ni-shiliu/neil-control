"""按主体和提交回执访问 SQLite 中的不可变计划版本。"""

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, TypeVar

from pydantic import ValidationError

from common.contracts import AgentRef, PlanRef
from task_plan.contracts import PatchSubmission, PlanningScope, Task, TaskPlan
from task_plan.validation import apply_patch


@dataclass(frozen=True)
class SubmissionKey:
    principal_id: str
    request_id: str
    kind: Literal["create", "patch"]
    fingerprint: str


@dataclass(frozen=True)
class PublishedPlan:
    task: Task
    plan: TaskPlan


class TaskNotAccessibleError(ValueError):
    def __init__(self):
        super().__init__("任务或计划版本不可访问。")


class RequestConflictError(ValueError):
    def __init__(self):
        super().__init__("请求标识与提交内容冲突。")


class StalePlanError(ValueError):
    def __init__(self, current_version: int):
        self.current_version = current_version
        super().__init__(f"补丁基准已过期，当前版本为 {current_version}。")


class TaskPlanStorageError(RuntimeError):
    def __init__(self, phase: Literal["read", "publish"]):
        self.phase = phase
        super().__init__("读取任务计划失败。" if phase == "read" else "发布任务计划失败。")


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS tasks (
        task_id TEXT PRIMARY KEY, principal_id TEXT NOT NULL, source TEXT NOT NULL,
        request_id TEXT NOT NULL, received_at TEXT NOT NULL, agent_id TEXT NOT NULL,
        agent_version TEXT NOT NULL, objective TEXT NOT NULL, constraints_json TEXT NOT NULL,
        current_plan_version INTEGER NOT NULL CHECK(current_plan_version > 0),
        FOREIGN KEY(task_id, current_plan_version) REFERENCES task_plans(task_id, version)
        DEFERRABLE INITIALLY DEFERRED
    )""",
    """CREATE TABLE IF NOT EXISTS task_plans (
        task_id TEXT NOT NULL REFERENCES tasks(task_id), version INTEGER NOT NULL CHECK(version > 0),
        nodes_json TEXT NOT NULL, acceptance_json TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(task_id, version)
    )""",
    """CREATE TABLE IF NOT EXISTS submissions (
        principal_id TEXT NOT NULL, request_id TEXT NOT NULL, kind TEXT NOT NULL
        CHECK(kind IN ('create','patch')), fingerprint TEXT NOT NULL, task_id TEXT NOT NULL,
        version INTEGER NOT NULL, PRIMARY KEY(principal_id, request_id),
        FOREIGN KEY(task_id, version) REFERENCES task_plans(task_id, version)
    )""",
    """CREATE TABLE IF NOT EXISTS plan_changes (
        task_id TEXT NOT NULL, version INTEGER NOT NULL, base_version INTEGER NOT NULL,
        principal_id TEXT NOT NULL, request_id TEXT NOT NULL, proposer_id TEXT,
        proposer_version TEXT, created_at TEXT NOT NULL, PRIMARY KEY(task_id, version),
        FOREIGN KEY(task_id, version) REFERENCES task_plans(task_id, version),
        FOREIGN KEY(task_id, base_version) REFERENCES task_plans(task_id, version),
        FOREIGN KEY(principal_id, request_id) REFERENCES submissions(principal_id, request_id)
    )""",
)


def _task(conn: sqlite3.Connection, principal: str, task_id: str) -> Task:
    row = conn.execute("SELECT * FROM tasks WHERE principal_id=? AND task_id=?",
                       (principal, task_id)).fetchone()
    if row is None:
        raise TaskNotAccessibleError()
    fields = dict(row)
    fields["agent_ref"] = {"agent_id": fields.pop("agent_id"), "version": fields.pop("agent_version")}
    fields["constraints"] = json.loads(fields.pop("constraints_json"))
    return Task.model_validate(fields)


def _plan(conn: sqlite3.Connection, principal: str, ref: PlanRef) -> TaskPlan:
    row = conn.execute(
        "SELECT p.* FROM task_plans p JOIN tasks t ON t.task_id=p.task_id "
        "WHERE t.principal_id=? AND p.task_id=? AND p.version=?",
        (principal, ref.task_id, ref.version),
    ).fetchone()
    if row is None:
        raise TaskNotAccessibleError()
    return TaskPlan(ref=ref, nodes=json.loads(row["nodes_json"]),
                    acceptance_criteria=json.loads(row["acceptance_json"]), created_at=row["created_at"])


def _receipt(conn: sqlite3.Connection, key: SubmissionKey) -> PublishedPlan | None:
    row = conn.execute(
        "SELECT * FROM submissions WHERE principal_id=? AND request_id=?",
        (key.principal_id, key.request_id),
    ).fetchone()
    if row is None:
        return None
    if (row["kind"], row["fingerprint"]) != (key.kind, key.fingerprint):
        raise RequestConflictError()
    ref = PlanRef(task_id=row["task_id"], version=row["version"])
    return PublishedPlan(_task(conn, key.principal_id, ref.task_id), _plan(conn, key.principal_id, ref))


def _save_plan(conn: sqlite3.Connection, plan: TaskPlan) -> None:
    fields = plan.model_dump(mode="json")
    conn.execute("INSERT INTO task_plans(task_id,version,nodes_json,acceptance_json,created_at) "
                 "VALUES(?,?,?,?,?)",
                 (plan.ref.task_id, plan.ref.version, json.dumps(fields["nodes"], ensure_ascii=False),
                  json.dumps(fields["acceptance_criteria"], ensure_ascii=False),
                  plan.created_at.astimezone(timezone.utc).isoformat()))


def _save_receipt(conn: sqlite3.Connection, key: SubmissionKey, ref: PlanRef) -> None:
    conn.execute("INSERT INTO submissions(principal_id,request_id,kind,fingerprint,task_id,version) "
                 "VALUES(?,?,?,?,?,?)",
                 (key.principal_id, key.request_id, key.kind, key.fingerprint, ref.task_id, ref.version))


def _locked(error: BaseException) -> bool:
    code = getattr(error, "sqlite_errorcode", 0) or 0
    return (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


class _CommitUncertain(Exception):
    pass


_Result = TypeVar("_Result")
_STORAGE_FAILURES = (sqlite3.Error, OSError, ValidationError, json.JSONDecodeError)


class SqliteTaskPlanRepository:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _exists(self) -> bool:
        try:
            self.path.stat()
        except FileNotFoundError:
            return False
        return True

    def _connect(self, mode: str) -> sqlite3.Connection:
        uri = self.path.absolute().as_uri() + "?mode=" + mode
        conn = sqlite3.connect(uri, uri=True, timeout=1.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _read(self, read: Callable[[sqlite3.Connection], _Result]) -> _Result | None:
        for attempt in range(2):
            try:
                if not self._exists():
                    return None
                with closing(self._connect("ro")) as conn:
                    # 回执、当前指针和历史版本从同一个读快照取得。
                    conn.execute("BEGIN")
                    return read(conn)
            except _STORAGE_FAILURES as error:
                if attempt == 1 or not _locked(error):
                    raise TaskPlanStorageError("read") from error

    def find_submission(self, key: SubmissionKey) -> PublishedPlan | None:
        def lookup(conn: sqlite3.Connection) -> PublishedPlan | None:
            # 首次创建的文件可能已可见，而表仍在另一条连接的未提交事务中。
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                return None
            return _receipt(conn, key)

        return self._read(lookup)

    def find_published_ref(self, principal_id: str, request_id: str, agent_ref: AgentRef) -> PlanRef | None:
        """按原提交回执找已发布版本，供已核对会话归属的请求恢复。"""
        def lookup(conn: sqlite3.Connection) -> PlanRef | None:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='submissions'").fetchone():
                return None
            row = conn.execute(
                "SELECT s.task_id, s.version FROM submissions s JOIN tasks t ON t.task_id = s.task_id "
                "WHERE s.principal_id = ? AND s.request_id = ? AND s.kind = 'create' "
                "AND t.principal_id = s.principal_id AND t.request_id = s.request_id "
                "AND t.agent_id = ? AND t.agent_version = ?",
                (principal_id, request_id, agent_ref.agent_id, agent_ref.version),
            ).fetchone()
            return None if row is None else PlanRef(row["task_id"], row["version"])

        return self._read(lookup)

    def get_task(self, principal_id: str, task_id: str) -> Task:
        task = self._read(lambda conn: _task(conn, principal_id, task_id))
        if task is None:
            raise TaskNotAccessibleError()
        return task

    def get_plan(self, principal_id: str, ref: PlanRef) -> TaskPlan:
        plan = self._read(lambda conn: _plan(conn, principal_id, ref))
        if plan is None:
            raise TaskNotAccessibleError()
        return plan

    def publish_initial(self, key: SubmissionKey, task: Task, plan: TaskPlan) -> PublishedPlan:
        if (key.kind, key.principal_id, key.request_id) != ("create", task.principal_id, task.request_id):
            raise RequestConflictError()
        if task.current_plan_version != 1 or plan.ref != PlanRef(task_id=task.task_id, version=1):
            raise RequestConflictError()

        def create(conn: sqlite3.Connection) -> PublishedPlan:
            fields = task.model_dump(mode="json")
            conn.execute(
                "INSERT INTO tasks(task_id,principal_id,source,request_id,received_at,agent_id,"
                "agent_version,objective,constraints_json,current_plan_version) VALUES(?,?,?,?,?,?,?,?,?,1)",
                (task.task_id, task.principal_id, fields["source"], task.request_id,
                 task.received_at.astimezone(timezone.utc).isoformat(), task.agent_ref.agent_id,
                 task.agent_ref.version, task.objective, json.dumps(fields["constraints"], ensure_ascii=False)),
            )
            _save_plan(conn, plan)
            _save_receipt(conn, key, plan.ref)
            return PublishedPlan(task, plan)

        return self._publish(key, create)

    def publish_patch(self, key: SubmissionKey, submission: PatchSubmission, *, scope: PlanningScope) -> PublishedPlan:
        if (key.kind, key.principal_id, key.request_id) != ("patch", submission.principal_id, submission.request_id):
            raise RequestConflictError()
        patch = submission.patch

        def revise(conn: sqlite3.Connection) -> PublishedPlan:
            task = _task(conn, key.principal_id, patch.task_id)
            if task.current_plan_version != patch.base_version:
                raise StalePlanError(task.current_plan_version)
            ref = PlanRef(task_id=patch.task_id, version=patch.base_version)
            base = _plan(conn, key.principal_id, ref)
            plan = apply_patch(base, patch, scope=scope, created_at=datetime.now(timezone.utc))
            _save_plan(conn, plan)
            conn.execute("UPDATE tasks SET current_plan_version=? WHERE task_id=?", (plan.ref.version, ref.task_id))
            _save_receipt(conn, key, plan.ref)
            proposer = submission.proposer_agent_ref
            conn.execute(
                "INSERT INTO plan_changes(task_id,version,base_version,principal_id,request_id,"
                "proposer_id,proposer_version,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (ref.task_id, plan.ref.version, ref.version, key.principal_id, key.request_id,
                 proposer.agent_id if proposer else None, proposer.version if proposer else None,
                 plan.created_at.isoformat()),
            )
            return PublishedPlan(task.model_copy(update={"current_plan_version": plan.ref.version}), plan)

        return self._publish(key, revise)

    def _publish(self, key: SubmissionKey, write: Callable[[sqlite3.Connection], PublishedPlan]) -> PublishedPlan:
        for attempt in range(2):
            try:
                if key.kind == "create":
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                elif not self._exists():
                    raise TaskNotAccessibleError()
                with closing(self._connect("rwc" if key.kind == "create" else "rw")) as conn:
                    return self._transaction(conn, key, write)
            except _CommitUncertain as error:
                # 提交响应丢失时不能重放写操作，从独立连接确认原版本。
                try:
                    published = self.find_submission(key)
                except (TaskPlanStorageError, TaskNotAccessibleError, RequestConflictError) as probe_error:
                    raise TaskPlanStorageError("publish") from probe_error
                if published is None:
                    raise TaskPlanStorageError("publish") from error
                return published
            except _STORAGE_FAILURES as error:
                if attempt == 1 or not _locked(error):
                    raise TaskPlanStorageError("publish") from error

    @staticmethod
    def _transaction(conn: sqlite3.Connection, key: SubmissionKey,
                     write: Callable[[sqlite3.Connection], PublishedPlan]) -> PublishedPlan:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            if key.kind == "create":
                for statement in _SCHEMA:
                    conn.execute(statement)
            existing = _receipt(conn, key)
            if existing is not None:
                conn.rollback()
                return existing
            result = write(conn)
            try:
                conn.commit()
            except (sqlite3.Error, OSError) as error:
                if not conn.in_transaction:
                    raise _CommitUncertain() from error
                raise
            return result
        finally:
            if conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error as error:
                    # 无法确认回滚时禁止以同一提交重试。
                    raise TaskPlanStorageError("publish") from error

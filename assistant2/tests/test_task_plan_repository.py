import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest

from task_plan.repository import (
    RequestConflictError, SqliteTaskPlanRepository, StalePlanError,
    SubmissionKey, TaskNotAccessibleError, TaskPlanStorageError,
)
from task_plan.contracts import PatchSubmission, PlanningScope, Task, TaskPlan
from common.contracts import AgentRef, PlanRef


KEY = SubmissionKey("alice", "create-1", "create", "digest-1")
SCOPE = PlanningScope(sources=(), capabilities=())


def initial(task_id="task-1", key=KEY):
    now = datetime(2026, 12, 11, 11, tzinfo=timezone(timedelta(hours=8)))
    task = Task(task_id=task_id, principal_id=key.principal_id, source="cli",
                request_id=key.request_id, received_at=now,
                agent_ref=AgentRef("writer", "1"), objective="总结", constraints=(),
                current_plan_version=1)
    plan = TaskPlan(ref=PlanRef(task_id=task_id, version=1), created_at=now,
                    nodes=({"node_id": "draft", "objective": "整理", "depends_on": (),
                            "inputs": ({"kind": "request", "ref": "text"},),
                            "output": {"kind": "text", "description": "草稿"},
                            "capabilities": (), "acceptance_criteria": ("完整",)},),
                    acceptance_criteria=("完整",))
    return task, plan


def patch(request_id="patch-1", principal="alice"):
    key = SubmissionKey(principal, request_id, "patch", request_id)
    submission = PatchSubmission(principal_id=principal, request_id=request_id,
                                 proposer_agent_ref=None, patch={
                                     "task_id": "task-1", "base_version": 1,
                                     "operations": ({"kind": "set_acceptance_criteria",
                                                     "criteria": (request_id,)},),
                                 })
    return key, submission


def test_historical_receipts_and_access(tmp_path):
    path = tmp_path / "task.db"
    repo = SqliteTaskPlanRepository(path)
    task, plan = initial()
    assert repo.publish_initial(KEY, task, plan).plan == plan
    repo = SqliteTaskPlanRepository(path)
    key, submission = patch()
    second = repo.publish_patch(key, submission, scope=SCOPE)
    assert second.plan.ref.version == 2
    assert repo.get_plan("alice", second.plan.ref) == second.plan
    assert repo.get_plan("alice", plan.ref) == plan
    assert repo.get_task("alice", task.task_id).received_at.utcoffset() == timedelta()
    assert repo.publish_patch(key, submission, scope=SCOPE) == second
    first = repo.publish_initial(KEY, task, plan)
    assert first.plan.ref.version == 1 and first.task.current_plan_version == 2
    assert repo.find_submission(KEY) == first
    with pytest.raises(TaskNotAccessibleError):
        repo.get_task("bob", task.task_id)
    with pytest.raises(TaskNotAccessibleError):
        repo.get_plan("bob", plan.ref)
    with pytest.raises(TaskNotAccessibleError):
        repo.publish_patch(*patch(principal="bob"), scope=SCOPE)
    for kind, digest in (("patch", KEY.fingerprint), ("create", "other")):
        with pytest.raises(RequestConflictError):
            repo.find_submission(SubmissionKey("alice", KEY.request_id, kind, digest))


def test_reads_and_patches_do_not_create_missing_database(tmp_path):
    path = tmp_path / "missing" / "plans.db"
    repo = SqliteTaskPlanRepository(path)
    assert repo.find_submission(KEY) is None
    with pytest.raises(TaskNotAccessibleError):
        repo.publish_patch(*patch(), scope=SCOPE)
    with pytest.raises(TaskNotAccessibleError):
        repo.get_task("alice", "task-1")
    assert not path.parent.exists()
    path.parent.mkdir()
    path.write_bytes(b"invalid format")
    with pytest.raises(TaskPlanStorageError) as error:
        repo.find_submission(KEY)
    assert error.value.phase == "read"


def test_concurrent_initial_and_competing_patches(tmp_path):
    path = tmp_path / "plans.db"
    gate = Barrier(2)

    def create(i):
        repo = SqliteTaskPlanRepository(path)
        gate.wait(timeout=5)
        return repo.publish_initial(KEY, *initial("task-" + str(i)))

    with ThreadPoolExecutor(2) as pool:
        created = list(pool.map(create, (1, 2)))
    assert created[0] == created[1]

    def revise(i):
        repo = SqliteTaskPlanRepository(path)
        key, submission = patch("patch-" + str(i))
        submission = submission.model_copy(update={"patch": submission.patch.model_copy(
            update={"task_id": created[0].task.task_id})})
        gate.wait(timeout=5)
        try:
            return repo.publish_patch(key, submission, scope=SCOPE)
        except StalePlanError as error:
            return error

    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(revise, (1, 2)))
    assert [item.current_version for item in outcomes if isinstance(item, StalePlanError)] == [2]
    with closing(sqlite3.connect(path)) as conn:
        for table, count in (("tasks", 1), ("task_plans", 2), ("submissions", 2), ("plan_changes", 1)):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (count,)


def test_receipt_write_failure_rolls_back_create_and_patch(tmp_path):
    path = tmp_path / "tasks.db"
    repo = SqliteTaskPlanRepository(path)
    repo.publish_initial(KEY, *initial())
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TRIGGER reject BEFORE INSERT ON submissions "
                     "BEGIN SELECT RAISE(ABORT, 'private diagnostic'); END")
    key = SubmissionKey("alice", "create-2", "create", "digest-2")
    with pytest.raises(TaskPlanStorageError) as err:
        repo.publish_initial(key, *initial("task-2", key))
    assert err.value.phase == "publish" and "private diagnostic" not in str(err.value)
    with pytest.raises(TaskPlanStorageError):
        repo.publish_patch(*patch(), scope=SCOPE)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT current_plan_version FROM tasks").fetchall() == [(1,)]
        for table, count in (("task_plans", 1), ("submissions", 1), ("plan_changes", 0)):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (count,)


@pytest.mark.parametrize("phase", ["read", "publish"])
@pytest.mark.parametrize(("code", "nfail", "expected"), [
    (sqlite3.SQLITE_BUSY, 1, 2), (sqlite3.SQLITE_BUSY, 2, 2), (sqlite3.SQLITE_PERM, 1, 1),
])
def test_retry_only_temporary_locks(tmp_path, monkeypatch, phase, code, nfail, expected):
    repo = SqliteTaskPlanRepository(tmp_path / "tasks.db")
    if phase == "read":
        repo.publish_initial(KEY, *initial())
    original = sqlite3.connect
    attempts = []

    def connect(*args, **kwargs):
        attempts.append(args)
        if len(attempts) <= nfail:
            error = sqlite3.OperationalError("private diagnostic")
            error.sqlite_errorcode = code
            raise error
        return original(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    def run():
        return repo.find_submission(KEY) if phase == "read" else repo.publish_initial(KEY, *initial())

    if nfail < expected:
        assert run().plan.ref.version == 1
    else:
        with pytest.raises(TaskPlanStorageError) as err:
            run()
        assert err.value.phase == phase and "private diagnostic" not in str(err.value)
    assert len(attempts) == expected


def test_commit_reply_lost_recovers_by_reading_receipt(tmp_path, monkeypatch):
    repo = SqliteTaskPlanRepository(tmp_path / "test?#.db")
    original = sqlite3.connect
    connections = []

    class LostReply(sqlite3.Connection):
        def commit(self):
            super().commit()
            raise sqlite3.OperationalError("lost reply")

    def connect(*args, **kwargs):
        connections.append(args[0])
        if len(connections) == 1:
            kwargs["factory"] = LostReply
        return original(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    assert repo.publish_initial(KEY, *initial()).plan.ref.version == 1
    assert len(connections) == 2 and "mode=ro" in str(connections[-1])


def test_busy_during_initial_write_rolls_back_schema_and_reuses_input(tmp_path, monkeypatch):
    path = tmp_path / "plans.db"
    repo = SqliteTaskPlanRepository(path)
    original = sqlite3.connect
    attempts = []

    class BusyOnce(sqlite3.Connection):
        def execute(self, statement, *args):
            if statement.startswith("INSERT INTO submissions"):
                error = sqlite3.OperationalError("busy")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise error
            return super().execute(statement, *args)

    def connect(*args, **kwargs):
        if not attempts:
            kwargs["factory"] = BusyOnce
        else:
            with closing(original(path)) as observer:
                assert observer.execute("SELECT name FROM sqlite_master").fetchall() == []
        attempts.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    task, plan = initial()
    published = repo.publish_initial(KEY, task, plan)
    assert published.task == task and published.plan == plan
    assert len(attempts) == 2
    with closing(original(path)) as conn:
        assert conn.execute("SELECT request_id,fingerprint FROM submissions").fetchall() == [
            (KEY.request_id, KEY.fingerprint)
        ]


def test_unconfirmed_commit_does_not_republish(tmp_path, monkeypatch):
    repo = SqliteTaskPlanRepository(tmp_path / "plans.db")
    original = sqlite3.connect
    connections = []

    class UnknownResult(sqlite3.Connection):
        def commit(self):
            self.rollback()
            raise sqlite3.OperationalError("private diagnostic")

    def connect(*args, **kwargs):
        connections.append(args[0])
        if len(connections) == 1:
            kwargs["factory"] = UnknownResult
        return original(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    with pytest.raises(TaskPlanStorageError) as error:
        repo.publish_initial(KEY, *initial())
    assert error.value.phase == "publish"
    assert len(connections) == 2 and "mode=ro" in str(connections[-1])

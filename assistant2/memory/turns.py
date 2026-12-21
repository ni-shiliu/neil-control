"""保存会话轮次，并按原请求核对中断的结算。"""

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Literal
from unicodedata import category
from uuid import uuid4

from common.contracts import TERMINAL_EXECUTION_STATUSES, AgentRef, NeedsInput, OutgoingResponse, PlanRef
from perception.inputs import CliPayload, IncomingRequest
from task_plan.contracts import TaskPlan

from .checkpoints import _checkpoint_write_lock
from .scope import MemoryScope
from .sessions import ConversationNotAccessibleError, SessionDirectory


@dataclass(frozen=True)
class PendingNote:
    candidate_id: str
    note_id: str
    level: Literal["user", "project"]
    kind: Literal["user", "feedback", "project", "reference"]
    summary: str
    body: str
    source: str
    expected_revision: int | None = None
    scope: MemoryScope | None = None
    generation: int = 0


@dataclass(frozen=True)
class TurnClaim:
    scope: MemoryScope
    thread_id: str
    request_id: str
    agent_ref: AgentRef
    fingerprint: str
    status: Literal["new", "replay", "pending"]
    owner_token: str | None = None


@dataclass(frozen=True)
class ConversationTurn:
    sequence: int
    text: str
    response: OutgoingResponse
    completed_at: datetime
    pending_notes: tuple[PendingNote, ...] = ()


@dataclass(frozen=True)
class ConversationSummary:
    content: str
    covered_sequences: tuple[int, ...]
    revision: int

    @property
    def through_sequence(self) -> int:
        return self.covered_sequences[-1]


@dataclass(frozen=True)
class ConversationHistory:
    turns: tuple[ConversationTurn, ...] = ()
    summary: ConversationSummary | None = None
    revision: int = 0


@dataclass(frozen=True)
class _CompactionClaim:
    scope: MemoryScope
    thread_id: str
    owner_token: str


ReceiptLookup = Callable[[TurnClaim], OutgoingResponse | None]


class TurnConflictError(ValueError):
    def __init__(self) -> None:
        super().__init__("请求与已登记的会话、执行身份或结果不一致。")


class ConversationBusyError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("该会话已有请求正在处理。")


_TURNS_WITH_OWNER = (
    "SELECT t.*, c.principal_id, c.project_id, c.agent_id "
    "FROM turns t JOIN conversations c ON c.thread_id = t.thread_id"
)


class ConversationStore:
    def __init__(self, directory: SessionDirectory, *, lease_duration: timedelta = timedelta(minutes=5)) -> None:
        if lease_duration <= timedelta(0):
            raise ValueError("会话处理权的时限须为正数。")
        self._directory = directory
        self._lease_duration = lease_duration

    def read(self, scope: MemoryScope, thread_id: str) -> ConversationHistory:
        with self._directory._existing("ro") as conn:
            if conn is None:
                raise ConversationNotAccessibleError()
            conn.execute("BEGIN")
            self._directory._get(conn, scope, thread_id)
            return read_history(conn, thread_id)

    def read_for_claim(self, claim: TurnClaim, *, text: str) -> ConversationHistory:
        with self._write_connection() as conn:
            row = self._require_claim(conn, claim)
            if not self._owns_active_turn(row, claim) or row["user_text"] != text:
                raise TurnConflictError()
            return read_history(conn, claim.thread_id)

    def recent_turns(self, scope: MemoryScope, thread_id: str, *, limit: int) -> tuple[ConversationTurn, ...]:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("轮数须为 1 到 50 之间的整数。")
        with self._directory._existing("ro") as conn:
            if conn is None:
                raise ConversationNotAccessibleError()
            conn.execute("BEGIN")
            self._directory._get(conn, scope, thread_id)
            if not _has_table(conn, "turns"):
                return ()
            rows = conn.execute(
                "SELECT * FROM turns WHERE thread_id = ? AND state = 'complete' ORDER BY turn_id DESC LIMIT ?",
                (thread_id, limit),
            ).fetchall()
            return tuple(_load_turn(row) for row in reversed(rows))

    def save_summary(
        self, scope: MemoryScope, thread_id: str, *, expected_revision: int, summary: ConversationSummary,
        claim: TurnClaim | _CompactionClaim | None = None,
    ) -> bool:
        with self._write_connection() as conn:
            self._directory._get(conn, scope, thread_id)
            if claim is not None and not self._owns_summary_write(conn, scope, thread_id, claim):
                return False
            history = read_history(conn, thread_id)
            if history.revision != expected_revision:
                return False

            covered = set(summary.covered_sequences)
            old_coverage = set(history.summary.covered_sequences) if history.summary is not None else set()
            completed = {turn.sequence for turn in history.turns if turn.response.execution_status != "waiting"}
            if (not summary.content.strip() or summary.revision != expected_revision + 1
                    or tuple(sorted(covered)) != summary.covered_sequences or not old_coverage < covered
                    or not covered <= completed):
                raise ValueError("摘要需要覆盖有效的已结束会话轮次。")

            # 摘要与覆盖标记同事务写入。保留原文，且摘要更新不改变最后活动时间。
            with conn:
                conn.executemany("UPDATE turns SET summarized = 1 WHERE turn_id = ? AND thread_id = ?",
                                 [(turn_id, thread_id) for turn_id in covered - old_coverage])
                conn.execute(
                    "UPDATE conversations SET summary_text = ?, summary_revision = ?, revision = ? WHERE thread_id = ?",
                    (summary.content, summary.revision, summary.revision, thread_id),
                )
            return True

    @contextmanager
    def claim_compaction(self, scope: MemoryScope, thread_id: str) -> Iterator[_CompactionClaim]:
        claim = _CompactionClaim(scope, thread_id, uuid4().hex)
        with self._write_connection() as conn:
            self._directory._get(conn, scope, thread_id)
            now = self._directory.now()
            active = self._processing_turn(conn, thread_id)
            if (active is not None and active["lease_until"] > _timestamp(now)) or self._active_compaction(conn, thread_id):
                raise ConversationBusyError()
            with conn:
                conn.execute(
                    "UPDATE conversations SET compaction_owner = ?, compaction_until = ? WHERE thread_id = ?",
                    (claim.owner_token, _timestamp(now + self._lease_duration), thread_id),
                )
        try:
            yield claim
        finally:
            with self._write_connection() as conn, conn:
                conn.execute("UPDATE conversations SET compaction_owner = NULL, compaction_until = NULL "
                             "WHERE thread_id = ? AND compaction_owner = ?", (thread_id, claim.owner_token))

    def unsettled(self, scope: MemoryScope, thread_id: str, *, include_waiting: bool = False) -> tuple[TurnClaim, ...]:
        with self._directory._existing("ro") as conn:
            if conn is None:
                raise ConversationNotAccessibleError()
            conn.execute("BEGIN")
            self._directory._get(conn, scope, thread_id)
            if not _has_table(conn, "turns"):
                return ()
            rows = conn.execute(
                _TURNS_WITH_OWNER + " WHERE t.thread_id = ? AND (t.state != 'complete' "
                "OR (? AND t.execution_status = 'waiting')) ORDER BY t.turn_id",
                (thread_id, include_waiting),
            )
            return tuple(_claim(row, "pending") for row in rows)

    def claim(self, scope: MemoryScope, request: IncomingRequest[CliPayload]) -> TurnClaim:
        thread_id, agent_ref = request.thread_id, request.agent_ref
        if (scope.principal_id != request.principal_id or not thread_id or not agent_ref or not request.request_id
                or not isinstance(request.payload, CliPayload) or not isinstance(request.payload.text, str)
                or not request.payload.text.strip()):
            raise TurnConflictError()
        text = request.payload.text
        fingerprint = _fingerprint(request.source, text)
        with self._write_connection() as conn, conn:
            self._directory._get(conn, scope, thread_id)
            row = self._request_row(conn, request.request_id)
            if row is not None:
                if (row["thread_id"], _scope(row), _agent(row), row["source"], row["user_text"]) != (
                    thread_id, scope, agent_ref, request.source, text,
                ):
                    raise TurnConflictError()
                status = "replay" if row["state"] == "complete" else "pending"
                return _claim(row, status)

            if self._active_compaction(conn, thread_id):
                raise ConversationBusyError()
            active = self._processing_turn(conn, thread_id)
            now = self._directory.now()
            if active is not None:
                if active["lease_until"] > _timestamp(now):
                    raise ConversationBusyError()
                self._mark_unknown(conn, active)

            owner_token = uuid4().hex
            self._directory._bind_agent(conn, scope, thread_id, agent_ref.agent_id)
            conn.execute(
                "INSERT INTO turns (thread_id, request_id, agent_version, source, user_text, received_at, "
                "state, owner_token, lease_until) VALUES (?, ?, ?, ?, ?, ?, 'processing', ?, ?)",
                (thread_id, request.request_id, agent_ref.version, request.source, text,
                 _timestamp(now), owner_token, _timestamp(now + self._lease_duration)),
            )
            return TurnClaim(scope, thread_id, request.request_id, agent_ref, fingerprint, "new", owner_token)

    def complete(
        self, claim: TurnClaim, *, text: str, response: OutgoingResponse, pending_notes: tuple[PendingNote, ...] = (),
        memory_requested: bool = False,
    ) -> None:
        if len({note.note_id for note in pending_notes}) != len(pending_notes):
            raise TurnConflictError()
        with self._write_connection() as conn, conn:
            row = self._require_claim(conn, claim)
            if response.request_id != claim.request_id or row["user_text"] != text:
                raise TurnConflictError()
            if row["state"] == "complete":
                if replace(_load_turn(row).response, memory_notice=None) != response:
                    raise TurnConflictError()
                return
            if not self._owns_turn(row, claim):
                raise TurnConflictError()
            self._save_turn(conn, row, response, pending_notes, memory_requested=memory_requested)

    def fail_before_dispatch(self, claim: TurnClaim, *, text: str, reason: str) -> None:
        try:
            self.complete(claim, text=text, response=_pre_dispatch_failure(claim.request_id, reason))
        except (sqlite3.Error, OSError):
            # 目录更新失败时，先保留已确认的失败证据，重投再结算原轮次。
            self.release(claim, failure_reason=reason)
            raise

    def pending_notes(self, claim: TurnClaim) -> tuple[PendingNote, ...]:
        with self._write_connection() as conn:
            return _pending_notes(self._require_claim(conn, claim))

    def memory_notice(self, claim: TurnClaim) -> str | None:
        with self._write_connection() as conn:
            return _memory_notice(self._require_claim(conn, claim))

    @contextmanager
    def note_write_guard(self, claim: TurnClaim) -> Iterator[None]:
        # 文件写入与会话删除共用锁。提交笔记前确认原轮次仍在。
        with self._write_connection() as conn:
            self._require_claim(conn, claim)
            yield

    def pending_note_claims(self, scope: MemoryScope, thread_id: str) -> tuple[TurnClaim, ...]:
        with self._write_connection() as conn:
            self._directory._get(conn, scope, thread_id)
            if not _has_table(conn, "turns"):
                return ()
            rows = conn.execute(
                _TURNS_WITH_OWNER + " WHERE t.thread_id = ? AND t.state = 'complete' AND t.notes_json != '{}' "
                "ORDER BY t.turn_id", (thread_id,),
            )
            return tuple(_claim(row, "replay") for row in rows if _pending_notes(row))

    def finish_note(self, claim: TurnClaim, note_id: str, *, outcome: Literal["applied", "conflict"]) -> None:
        with self._write_connection() as conn, conn:
            row = self._require_claim(conn, claim)
            notes = json.loads(row["notes_json"])
            note = notes.get(note_id)
            if note is None:
                raise TurnConflictError()
            if "outcome" in note:
                if note["outcome"] != outcome:
                    raise TurnConflictError()
                return
            notes[note_id] = {"outcome": outcome, "level": note["pending"]["level"]}
            conn.execute("UPDATE turns SET notes_json = ? WHERE turn_id = ?", (_json(notes), row["turn_id"]))

    def reconcile(self, claim: TurnClaim, *, get_receipt: ReceiptLookup) -> OutgoingResponse | None:
        with self._write_connection() as conn:
            row = self._require_claim(conn, claim)
            if row["state"] == "complete" and (row["execution_status"] != "waiting" or row["run_id"] is None):
                return _load_turn(row).response
            original = _claim(row, "pending")
            known_failure = row["execution_status"] == "failed"

        # 核对外部回执前释放锁，回来时先检查是否已经被另一个进程结算。
        response = None if known_failure else get_receipt(original)
        with self._write_connection() as conn, conn:
            row = self._require_claim(conn, claim)
            if row["state"] == "complete":
                if (row["execution_status"] == "waiting" and response is not None
                        and response.execution_status in TERMINAL_EXECUTION_STATUSES):
                    self._update_approved_turn(conn, row, response)
                    return response
                return _load_turn(row).response
            if row["execution_status"] == "failed":
                response = _pre_dispatch_failure(row["request_id"], row["execution_reason"])
            if response is not None:
                if response.request_id != row["request_id"]:
                    raise TurnConflictError()
                self._save_turn(conn, row, response, ())
            elif row["state"] == "processing" and row["lease_until"] <= _timestamp(self._directory.now()):
                self._mark_unknown(conn, row)
            return response

    def settle_approval(self, claim: TurnClaim, response: OutgoingResponse) -> None:
        if response.execution_status not in TERMINAL_EXECUTION_STATUSES or response.request_id != claim.request_id:
            raise TurnConflictError()
        with self._write_connection() as conn, conn:
            row = self._require_claim(conn, claim)
            if row["state"] != "complete":
                self._save_turn(conn, row, response, ())
            elif replace(_load_turn(row).response, memory_notice=None) != response:
                self._update_approved_turn(conn, row, response)

    def _update_approved_turn(self, conn: sqlite3.Connection, row: sqlite3.Row, response: OutgoingResponse) -> None:
        if (row["execution_status"] != "waiting" or response.request_id != row["request_id"]
                or response.run_id != row["run_id"] or not isinstance(response.planning, PlanRef)
                or response.planning != PlanRef(row["plan_task_id"], row["plan_version"])):
            raise TurnConflictError()
        # 回填原轮次，已结算的自动笔记与原请求关联保持有效。
        completed_at = self._directory.now()
        conn.execute(
            "UPDATE turns SET reply_text = ?, execution_status = ?, execution_reason = ?, completed_at = ? "
            "WHERE turn_id = ?",
            (response.reply, response.execution_status, response.execution_reason, _timestamp(completed_at), row["turn_id"]),
        )
        self._directory._record_completed_turn(
            conn, _scope(row), row["thread_id"], completed_at=completed_at, title=row["user_text"].strip(),
        )

    def renew(self, claim: TurnClaim) -> bool:
        with self._write_connection() as conn, conn:
            row = self._require_claim(conn, claim)
            if not self._owns_active_turn(row, claim):
                return False
            expires = _timestamp(self._directory.now() + self._lease_duration)
            conn.execute("UPDATE turns SET lease_until = ? WHERE turn_id = ?", (expires, row["turn_id"]))
            return True

    def release(self, claim: TurnClaim, *, failure_reason: str | None = None) -> bool:
        with self._write_connection() as conn, conn:
            row = self._require_claim(conn, claim)
            if not self._owns_turn(row, claim) or row["state"] != "processing":
                return False
            if failure_reason is None:
                self._mark_unknown(conn, row)
            else:
                conn.execute(
                    "UPDATE turns SET state = 'unknown', execution_status = 'failed', execution_reason = ?, "
                    "owner_token = NULL, lease_until = NULL WHERE turn_id = ?",
                    (failure_reason, row["turn_id"]),
                )
            return True

    @contextmanager
    def _write_connection(self) -> Iterator[sqlite3.Connection]:
        with _checkpoint_write_lock(self._directory.db_path), closing(self._directory._connect("rw")) as conn:
            yield conn

    @staticmethod
    def _request_row(conn: sqlite3.Connection, request_id: str) -> sqlite3.Row | None:
        if not _has_table(conn, "turns"):
            return None
        return conn.execute(_TURNS_WITH_OWNER + " WHERE t.request_id = ?", (request_id,)).fetchone()

    def _require_claim(self, conn: sqlite3.Connection, claim: TurnClaim) -> sqlite3.Row:
        row = self._request_row(conn, claim.request_id)
        if row is None or _claim(row, claim.status) != replace(claim, owner_token=None):
            raise TurnConflictError()
        return row

    @staticmethod
    def _owns_turn(row: sqlite3.Row, claim: TurnClaim) -> bool:
        return bool(claim.owner_token and claim.owner_token == row["owner_token"])

    def _owns_active_turn(self, row: sqlite3.Row, claim: TurnClaim) -> bool:
        return (self._owns_turn(row, claim) and row["state"] == "processing"
                and row["lease_until"] > _timestamp(self._directory.now()))

    def _active_compaction(self, conn: sqlite3.Connection, thread_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT compaction_owner FROM conversations WHERE thread_id = ? AND compaction_until > ?",
                            (thread_id, _timestamp(self._directory.now()))).fetchone()

    @staticmethod
    def _processing_turn(conn: sqlite3.Connection, thread_id: str) -> sqlite3.Row | None:
        if not _has_table(conn, "turns"):
            return None
        return conn.execute("SELECT * FROM turns WHERE thread_id = ? AND state = 'processing'",
                            (thread_id,)).fetchone()

    def _owns_summary_write(
        self, conn: sqlite3.Connection, scope: MemoryScope, thread_id: str, claim: TurnClaim | _CompactionClaim,
    ) -> bool:
        if (scope, thread_id) != (claim.scope, claim.thread_id):
            return False
        if isinstance(claim, TurnClaim):
            return self._owns_active_turn(self._require_claim(conn, claim), claim)
        row = self._active_compaction(conn, thread_id)
        return row is not None and row["compaction_owner"] == claim.owner_token

    @staticmethod
    def _mark_unknown(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        conn.execute("UPDATE turns SET state = 'unknown', lease_until = NULL WHERE turn_id = ?", (row["turn_id"],))

    def _save_turn(
        self, conn: sqlite3.Connection, row: sqlite3.Row, response: OutgoingResponse, notes: tuple[PendingNote, ...],
        *, memory_requested: bool = False,
    ) -> None:
        planning = response.planning
        completed_at = self._directory.now()
        outcomes = {note.note_id: {"pending": asdict(note)} for note in notes}
        if memory_requested and not outcomes:
            outcomes[""] = {"outcome": "not_saved"}
        conn.execute(
            "UPDATE turns SET reply_text = ?, question = ?, plan_task_id = ?, plan_version = ?, task_plan_json = ?, "
            "execution_status = ?, execution_reason = ?, run_id = ?, completed_at = ?, notes_json = ?, "
            "state = 'complete', owner_token = NULL, lease_until = NULL WHERE turn_id = ?",
            (response.reply, planning.question if isinstance(planning, NeedsInput) else None,
             planning.task_id if isinstance(planning, PlanRef) else None,
             planning.version if isinstance(planning, PlanRef) else None,
             response.task_plan.model_dump_json() if response.task_plan is not None else None,
             response.execution_status, response.execution_reason, response.run_id, _timestamp(completed_at),
             _json(outcomes), row["turn_id"]),
        )
        # 只更新当前一行的原文回执，并在同一事务更新会话目录。
        first_line = row["user_text"].strip().splitlines()[0]
        title = "".join(char for char in first_line if category(char) != "Cc").strip()[:60] or "新会话"
        self._directory._record_completed_turn(conn, _scope(row), row["thread_id"], completed_at=completed_at, title=title)


def read_history(conn: sqlite3.Connection, thread_id: str) -> ConversationHistory:
    conversation = conn.execute(
        "SELECT revision, summary_text, summary_revision FROM conversations WHERE thread_id = ?", (thread_id,),
    ).fetchone()
    if conversation is None:
        raise ConversationNotAccessibleError()
    rows = conn.execute(
        "SELECT * FROM turns WHERE thread_id = ? AND state = 'complete' ORDER BY turn_id", (thread_id,),
    ).fetchall() if _has_table(conn, "turns") else ()
    summary = None
    if conversation["summary_text"] is not None:
        summary = ConversationSummary(conversation["summary_text"],
                                      tuple(row["turn_id"] for row in rows if row["summarized"]),
                                      conversation["summary_revision"])
    return ConversationHistory(tuple(_load_turn(row) for row in rows), summary, conversation["revision"])


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds")


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _scope(row: sqlite3.Row) -> MemoryScope:
    return MemoryScope(row["principal_id"], row["project_id"])


def _agent(row: sqlite3.Row) -> AgentRef:
    return AgentRef(row["agent_id"], row["agent_version"])


def _claim(row: sqlite3.Row, status: Literal["new", "replay", "pending"]) -> TurnClaim:
    return TurnClaim(_scope(row), row["thread_id"], row["request_id"], _agent(row),
                     _fingerprint(row["source"], row["user_text"]), status)


def _fingerprint(source: str, text: str) -> str:
    return sha256(f"{len(source)}:{source}{text}".encode("utf-8")).hexdigest()


def _pre_dispatch_failure(request_id: str, reason: str) -> OutgoingResponse:
    return OutgoingResponse(request_id, execution_status="failed", execution_reason=reason)


def _load_turn(row: sqlite3.Row) -> ConversationTurn:
    planning = None
    if row["question"] is not None:
        planning = NeedsInput(row["question"])
    elif row["plan_task_id"] is not None:
        planning = PlanRef(row["plan_task_id"], row["plan_version"])
    task_plan = TaskPlan.model_validate_json(row["task_plan_json"]) if row["task_plan_json"] is not None else None
    response = OutgoingResponse(row["request_id"], planning=planning, task_plan=task_plan, reply=row["reply_text"],
                                execution_status=row["execution_status"], execution_reason=row["execution_reason"],
                                run_id=row["run_id"], memory_notice=_memory_notice(row))
    return ConversationTurn(row["turn_id"], row["user_text"], response,
                            datetime.fromisoformat(row["completed_at"]), _pending_notes(row))


def _pending_notes(row: sqlite3.Row) -> tuple[PendingNote, ...]:
    return tuple(_load_note(note["pending"]) for note in json.loads(row["notes_json"]).values() if "pending" in note)


def _memory_notice(row: sqlite3.Row) -> str | None:
    lines = []
    for note_id, record in json.loads(row["notes_json"]).items():
        if "pending" in record:
            lines.append("记忆待补写。")
        elif record.get("outcome") == "applied" and (level := record.get("level")):
            lines.append(f"记忆已保存。用 /memory show {level} {note_id} 查看。")
        elif record.get("outcome") in {"conflict", "not_saved"}:
            lines.append("记忆未保存。")
    return "\n".join(lines) or None


def _load_note(record: dict) -> PendingNote:
    fields = dict(record)
    if fields.get("scope") is not None:
        fields["scope"] = MemoryScope(**fields["scope"])
    return PendingNote(**fields)

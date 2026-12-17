"""记录可见的模型调用及供应商报告的 token 用量。"""

import asyncio
import json
import logging
import sqlite3
from collections import Counter
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage
from langchain_core.outputs import LLMResult

from .scope import MemoryScope
from .sessions import ConversationNotAccessibleError


UsageStage = Literal["decision", "planning", "execution", "conversation_summary", "run_summary"]
UsageStatus = Literal["completed", "failed", "interrupted"]

_logger = logging.getLogger(__name__)
_TOKEN_FIELDS = ("input_tokens", "output_tokens", "total_tokens")
_DETAIL_FIELDS = ("input_token_details", "output_token_details")
_REPORTED_FIELDS = ("provider", "model", *_TOKEN_FIELDS, *_DETAIL_FIELDS)
_CLAIM_FIELDS = ("turn_id", "thread_id", "operation_id", "stage", "run_id")
@dataclass(frozen=True)
class ModelUsage:
    model_call_id: str
    scope: MemoryScope
    thread_id: str
    request_id: str
    stage: UsageStage
    occurred_at: datetime
    status: UsageStatus = "completed"
    run_id: str | None = None
    provider: str | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    input_token_details: dict[str, int] = field(default_factory=dict)
    output_token_details: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class UsageSummary:
    call_count: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    input_token_details: dict[str, int] = field(default_factory=dict)
    output_token_details: dict[str, int] = field(default_factory=dict)
    missing_usage_calls: int = 0
    partial_usage_calls: int = 0
    storage_incomplete: bool = False

    @property
    def incomplete(self) -> bool:
        return self.storage_incomplete or self.missing_usage_calls > 0 or self.partial_usage_calls > 0


class UsageConflictError(ValueError):
    """同一个模型调用标识已关联到另一个调用范围。"""


class UsageStore:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path.absolute()
        self._lock = Lock()
        self._unwritten: set[tuple[MemoryScope, str, str, str]] = set()

    def record(self, usage: ModelUsage) -> None:
        identity = (usage.scope, usage.thread_id, usage.request_id, usage.model_call_id)
        # 故障标记和补写顺序一致。库不可写时仍能在当前进程报告缺口。
        with self._lock:
            try:
                self._record(usage)
            except (sqlite3.Error, OSError):
                self._unwritten.add(identity)
                _logger.warning("模型用量写入失败，统计可能不完整。")
                raise
            self._unwritten.discard(identity)

    def _record(self, usage: ModelUsage) -> None:
        if usage.occurred_at.utcoffset() is None:
            raise ValueError("模型调用时间需要包含时区。")
        scope_key = (usage.scope.principal_id, usage.scope.project_id, usage.thread_id)
        reported = {name: getattr(usage, name) for name in _REPORTED_FIELDS}
        if any(reported[name] is not None and _token_count(reported[name]) is None for name in _TOKEN_FIELDS):
            raise ValueError("模型用量需要供应商报告的有效 token 数。")
        for name in _DETAIL_FIELDS:
            details = _token_details(reported[name])
            if details != reported[name]:
                raise ValueError("模型用量明细需要有效的 token 数。")
            reported[name] = details

        with closing(self._connect("rw")) as conn, conn:
            # 归属检查、去重和补写在同一个事务内，跨进程重复回调也只有一行。
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM conversations WHERE principal_id = ? AND project_id IS ? "
                                "AND thread_id = ?", scope_key).fetchone():
                raise ConversationNotAccessibleError()
            turn = conn.execute("SELECT turn_id, thread_id FROM turns WHERE request_id = ?", (usage.request_id,)).fetchone()
            if turn is not None and turn["thread_id"] != usage.thread_id:
                raise UsageConflictError("模型调用所属请求与会话不一致。")
            owner = (None, usage.thread_id, usage.request_id) if turn is None else (turn["turn_id"], None, None)
            claim = (*owner, usage.stage, usage.run_id)
            existing = conn.execute("SELECT * FROM model_usage WHERE model_call_id = ?", (usage.model_call_id,)).fetchone()
            if existing is not None:
                if tuple(existing[name] for name in _CLAIM_FIELDS) != claim:
                    raise UsageConflictError("模型调用标识已经归属于其他请求或阶段。")
                for name in ("provider", "model", *_TOKEN_FIELDS):
                    if existing[name] is not None:
                        reported[name] = existing[name]
                for name in _DETAIL_FIELDS:
                    reported[name].update(json.loads(existing[name]))

            for name in _DETAIL_FIELDS:
                reported[name] = json.dumps(reported[name], sort_keys=True)
            if existing is not None:
                assignments = ", ".join(f"{name} = ?" for name in _REPORTED_FIELDS)
                conn.execute(f"UPDATE model_usage SET {assignments} WHERE model_call_id = ?",
                             (*reported.values(), usage.model_call_id))
            else:
                columns = ("model_call_id", *_CLAIM_FIELDS, "occurred_at", "status", *_REPORTED_FIELDS)
                slots = ", ".join("?" for _ in columns)
                conn.execute(f"INSERT INTO model_usage ({', '.join(columns)}) VALUES ({slots})",
                             (usage.model_call_id, *claim, usage.occurred_at.astimezone(UTC).isoformat(),
                              usage.status, *reported.values()))

    def summarize(self, scope: MemoryScope, thread_id: str, *, request_id: str | None = None) -> UsageSummary:
        scope_key = (scope.principal_id, scope.project_id, thread_id)
        with self._lock:
            incomplete = any(
                (scope, thread_id) == (owner, thread) and (request_id is None or request_id == request)
                for owner, thread, request, _ in self._unwritten
            )
            try:
                self._db_path.stat()
            except FileNotFoundError:
                return UsageSummary(storage_incomplete=incomplete)
            with closing(self._connect("ro")) as conn:
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'model_usage'",
                ).fetchone()
                if not has_table:
                    return UsageSummary(storage_incomplete=incomplete)

                where, params = "c.principal_id = ? AND c.project_id IS ? AND c.thread_id = ?", scope_key
                if request_id is not None:
                    where += " AND COALESCE(t.request_id, u.operation_id) = ?"
                    params += (request_id,)
                rows = conn.execute(
                    f"SELECT {', '.join((*_TOKEN_FIELDS, *_DETAIL_FIELDS))} FROM model_usage u "
                    "LEFT JOIN turns t ON t.turn_id = u.turn_id "
                    f"JOIN conversations c ON c.thread_id = COALESCE(t.thread_id, u.thread_id) WHERE {where}",
                    params,
                )
                return _summarize_rows(rows, storage_incomplete=incomplete)

    def _connect(self, mode: Literal["ro", "rw"]) -> sqlite3.Connection:
        conn = sqlite3.connect(f"{self._db_path.as_uri()}?mode={mode}", uri=True)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.row_factory = sqlite3.Row
        return conn


def _summarize_rows(rows: sqlite3.Cursor, *, storage_incomplete: bool) -> UsageSummary:
    totals: dict[str, int] = {}
    details = {field_name: Counter() for field_name in _DETAIL_FIELDS}
    calls = missing = partial = 0
    for row in rows:
        calls += 1
        reported = 0
        for name in _TOKEN_FIELDS:
            if row[name] is not None:
                totals[name] = totals.get(name, 0) + row[name]
                reported += 1
        missing += reported == 0
        partial += 0 < reported < len(_TOKEN_FIELDS)
        for name, detail_counts in details.items():
            detail_counts.update(json.loads(row[name]))
    return UsageSummary(call_count=calls, missing_usage_calls=missing, partial_usage_calls=partial,
                        storage_incomplete=storage_incomplete, **totals,
                        **{name: dict(counts) for name, counts in details.items()})


def _mapping(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _token_count(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 2**63 - 1:
        return value
    return None


def _token_details(value: object) -> dict[str, int]:
    return {
        name: count for name, raw in _mapping(value).items()
        if isinstance(name, str) and (count := _token_count(raw)) is not None
    }


def _reported_usage(result: LLMResult) -> dict:
    messages = [generation.message for group in result.generations for generation in group
                if isinstance(getattr(generation, "message", None), AIMessage)]
    message = next((msg for msg in messages if msg.usage_metadata or msg.response_metadata.get("token_usage")),
                   messages[0] if messages else None)
    metadata = message.response_metadata if message is not None else {}
    normalized = _mapping(message.usage_metadata if message is not None else None)
    output = result.llm_output or {}
    raw = _mapping(metadata.get("token_usage")) or _mapping(output.get("token_usage"))
    counts = {name: _token_count(normalized.get(name)) for name in _TOKEN_FIELDS}
    input_details = _token_details(normalized.get("input_token_details"))
    output_details = _token_details(normalized.get("output_token_details"))
    if raw:
        # 部分适配器会补零或计算总数。原始报告可用时保留供应商实际提供的计数。
        aliases = ("prompt_tokens", "completion_tokens", "total_tokens")
        counts = {name: _token_count(raw.get(name, raw.get(alias))) for name, alias in zip(_TOKEN_FIELDS, aliases)}
        raw_input = _mapping(raw.get("input_tokens_details") or raw.get("prompt_tokens_details"))
        raw_output = _mapping(raw.get("output_tokens_details") or raw.get("completion_tokens_details"))
        input_details.update(_token_details({"cache_read": raw_input.get("cached_tokens"),
                                             "cache_creation": raw_input.get("cache_write_tokens")}))
        output_details.update(_token_details({"reasoning": raw_output.get("reasoning_tokens")}))

    return dict(provider=metadata.get("model_provider") or output.get("model_provider"),
                model=metadata.get("model_name") or metadata.get("model") or output.get("model_name"),
                input_token_details=input_details, output_token_details=output_details, **counts)


@dataclass(frozen=True)
class _StartedCall:
    occurred_at: datetime
    provider: str | None = None
    model: str | None = None


class _UsageCallback(BaseCallbackHandler):
    def __init__(self, store: UsageStore, *, scope: MemoryScope, thread_id: str, request_id: str,
                 run_id: str | None, stage: UsageStage) -> None:
        self._store = store
        self._scope = scope
        self._thread_id = thread_id
        self._request_id = request_id
        self._run_id = run_id
        self._stage = stage
        self._started: dict[UUID, _StartedCall] = {}
        self._lock = Lock()

    def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs) -> None:
        self._start(run_id, **kwargs)

    def on_llm_start(self, serialized, prompts, *, run_id, **kwargs) -> None:
        self._start(run_id, **kwargs)

    def _start(self, run_id: UUID, **kwargs) -> None:
        metadata = _mapping(kwargs.get("metadata"))
        with self._lock:
            self._started.setdefault(run_id, _StartedCall(datetime.now(UTC), metadata.get("ls_provider"),
                                                           metadata.get("ls_model_name")))

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs) -> None:
        # LangChain 流式结束时已聚合各分片。每次只读取结束事件的用量。
        self._finish(run_id, "completed", response)

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs) -> None:
        status: UsageStatus = "failed"
        if isinstance(error, (KeyboardInterrupt, GeneratorExit, asyncio.CancelledError)):
            status = "interrupted"
        self._finish(run_id, status, kwargs.get("response"))

    def _finish(self, call_id: UUID, status: UsageStatus, result: LLMResult | None) -> None:
        with self._lock:
            started = self._started.pop(call_id, None)
        reported = _reported_usage(result) if result is not None else {}
        if started is not None:
            reported["provider"] = reported.get("provider") or started.provider
            reported["model"] = reported.get("model") or started.model
        try:
            self._store.record(ModelUsage(
                model_call_id=str(call_id), scope=self._scope, thread_id=self._thread_id, request_id=self._request_id,
                stage=self._stage, run_id=self._run_id, status=status,
                occurred_at=started.occurred_at if started is not None else datetime.now(UTC), **reported,
            ))
        except (sqlite3.Error, OSError):
            # 存储已记录诊断。回调不能改变原模型结果或原异常。
            return
        except (LookupError, ValueError):
            _logger.warning("模型用量无法关联到当前调用，统计可能不完整。")


def usage_callback(store: UsageStore, *, scope: MemoryScope, thread_id: str, request_id: str,
                   run_id: str | None, stage: UsageStage) -> BaseCallbackHandler:
    return _UsageCallback(store, scope=scope, thread_id=thread_id, request_id=request_id, run_id=run_id, stage=stage)

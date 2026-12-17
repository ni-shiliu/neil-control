import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult, LLMResult
from langchain_openai import ChatOpenAI
from pydantic import PrivateAttr

from memory.scope import MemoryPaths, resolve_scope
from memory.sessions import SessionDirectory


NOW = datetime(2026, 12, 15, 3, tzinfo=UTC)


@pytest.fixture
def usage_location(tmp_path):
    paths = MemoryPaths(tmp_path / "data")
    scope = resolve_scope("local:42", workspace=tmp_path / "repo")
    directory = SessionDirectory(paths.sessions_db, clock=lambda: NOW)
    chat = directory.create(scope)
    return paths, scope, directory, chat.thread_id


def _response(input_tokens=10, output_tokens=4, total_tokens=14, **details):
    message = AIMessage(
        content="回复",
        usage_metadata=dict(input_tokens=input_tokens, output_tokens=output_tokens, total_tokens=total_tokens, **details),
        response_metadata={"model_name": "usage-test", "model_provider": "example"},
    )
    return LLMResult(generations=[[ChatGeneration(message=message)]])


def test_usage_has_one_owner_per_call(usage_location):
    from common.contracts import AgentRef
    from memory.turns import ConversationStore
    from memory.usage import ModelUsage, UsageStore
    from perception.inputs import CliPayload, IncomingRequest

    paths, scope, directory, thread_id = usage_location
    incoming = IncomingRequest("cli", scope.principal_id, "chat-request", NOW, CliPayload("你好"),
                               AgentRef("assistant", "v1"), thread_id=thread_id)
    ConversationStore(directory).claim(scope, incoming)
    usage = UsageStore(paths.sessions_db)
    usage.record(ModelUsage("chat-call", scope, thread_id, incoming.request_id, "decision", NOW, total_tokens=8))
    usage.record(ModelUsage("compact-call", scope, thread_id, "compact:manual", "conversation_summary", NOW,
                            total_tokens=13))
    with closing(sqlite3.connect(paths.sessions_db)) as conn:
        turn_id, = conn.execute("SELECT turn_id FROM turns").fetchone()
        assert conn.execute(
            "SELECT model_call_id, turn_id, thread_id, operation_id FROM model_usage ORDER BY model_call_id",
        ).fetchall() == [
            ("chat-call", turn_id, None, None), ("compact-call", None, thread_id, "compact:manual"),
        ]
    assert usage.summarize(scope, thread_id).total_tokens == 21
    assert usage.summarize(scope, thread_id, request_id=incoming.request_id).total_tokens == 8


class RetryModel(BaseChatModel):
    _attempts: int = PrivateAttr(default=0)

    @property
    def _llm_type(self):
        return "retry-test"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._attempts += 1
        if self._attempts == 1:
            raise TimeoutError("模拟供应商超时")
        return ChatResult(generations=_response().generations[0])


class StreamModel(BaseChatModel):
    @property
    def _llm_type(self):
        return "stream-test"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=_response().generations[0])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs) -> Iterator[ChatGenerationChunk]:
        yield ChatGenerationChunk(message=AIMessageChunk(content="第一段"))
        yield ChatGenerationChunk(message=AIMessageChunk(content="第二段"))
        yield ChatGenerationChunk(message=AIMessageChunk(
            content="", usage_metadata={"input_tokens": 8, "output_tokens": 3, "total_tokens": 11},
        ))


def test_usage_deduplicates_callbacks_and_keeps_real_retries(usage_location):
    from memory.usage import UsageStore, usage_callback

    paths, scope, _, thread_id = usage_location
    store = UsageStore(paths.sessions_db)
    recorder = usage_callback(store, scope=scope, thread_id=thread_id, request_id="r1", run_id="run-1", stage="execution")
    call = uuid4()
    fragment = ChatGenerationChunk(message=AIMessageChunk(
        content="片段", usage_metadata={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
    ))
    recorder.on_llm_new_token("片段", chunk=fragment, run_id=call)
    recorder.on_llm_new_token("片段", chunk=fragment, run_id=call)
    assert store.summarize(scope, thread_id).call_count == 0
    recorder.on_llm_end(_response(input_token_details={"cache_read": 8}), run_id=call)
    recorder.on_llm_end(_response(input_token_details={"cache_read": 8}), run_id=call)

    summary = UsageStore(paths.sessions_db).summarize(scope, thread_id, request_id="r1")
    assert (summary.call_count, summary.input_tokens, summary.output_tokens, summary.total_tokens) == (1, 10, 4, 14)
    assert summary.input_token_details == {"cache_read": 8}
    assert summary.missing_usage_calls == 0
    assert not summary.incomplete

    model = RetryModel()
    response = model.with_retry(retry_if_exception_type=(TimeoutError,), wait_exponential_jitter=False,
                                stop_after_attempt=2).invoke("写周报", config={"callbacks": [recorder]})
    assert response.content == "回复"
    assert model._attempts == 2
    summary = store.summarize(scope, thread_id, request_id="r1")
    assert (summary.call_count, summary.total_tokens, summary.missing_usage_calls) == (3, 28, 1)
    with closing(sqlite3.connect(paths.sessions_db)) as conn:
        rows = conn.execute("SELECT model_call_id, status, stage, run_id, provider, model FROM model_usage").fetchall()
    assert len({row[0] for row in rows}) == 3
    assert sorted(row[1] for row in rows) == ["completed", "completed", "failed"]
    assert {row[2:4] for row in rows} == {("execution", "run-1")}
    assert (str(call), "completed", "execution", "run-1", "example", "usage-test") in rows


def test_langchain_stream_uses_the_final_aggregate_once(usage_location):
    from memory.usage import UsageStore, usage_callback

    paths, scope, _, thread_id = usage_location
    store = UsageStore(paths.sessions_db)
    recorder = usage_callback(store, scope=scope, thread_id=thread_id, request_id="stream", run_id=None, stage="decision")
    chunks = list(StreamModel().stream("写周报", config={"callbacks": [recorder]}))

    assert "".join(chunk.text for chunk in chunks) == "第一段第二段"
    summary = store.summarize(scope, thread_id)
    assert (summary.call_count, summary.input_tokens, summary.output_tokens, summary.total_tokens) == (1, 8, 3, 11)


def test_langchain_stream_close_records_interruption(usage_location):
    from memory.usage import UsageStore, usage_callback

    paths, scope, _, thread_id = usage_location
    store = UsageStore(paths.sessions_db)
    recorder = usage_callback(store, scope=scope, thread_id=thread_id, request_id="stream", run_id=None, stage="execution")
    stream = StreamModel().stream("写周报", config={"callbacks": [recorder]})
    assert next(stream).text == "第一段"
    stream.close()

    summary = store.summarize(scope, thread_id)
    assert (summary.call_count, summary.total_tokens, summary.missing_usage_calls) == (1, None, 1)
    with closing(sqlite3.connect(paths.sessions_db)) as conn:
        assert conn.execute("SELECT status FROM model_usage").fetchone() == ("interrupted",)


def test_usage_uses_raw_provider_counts_when_adapter_fills_missing_fields(usage_location):
    from memory.usage import UsageStore, usage_callback

    paths, scope, _, thread_id = usage_location
    store = UsageStore(paths.sessions_db)
    recorder = usage_callback(store, scope=scope, thread_id=thread_id, request_id="partial", run_id=None, stage="decision")
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": "usage-test",
        "usage": {"prompt_tokens": 8, "prompt_tokens_details": {"cached_tokens": 6}},
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "回复"}, "finish_reason": "stop"}],
    }))
    with httpx.Client(transport=transport) as client:
        model = ChatOpenAI(model="usage-test", api_key="test", base_url="https://usage.example/v1",
                           http_client=client, max_retries=0)
        reply = model.invoke("写周报", config={"callbacks": [recorder]})
    assert reply.usage_metadata["output_tokens"] == 0
    assert reply.usage_metadata["total_tokens"] == 8

    summary = store.summarize(scope, thread_id)
    assert (summary.input_tokens, summary.output_tokens, summary.total_tokens) == (8, None, None)
    assert summary.input_token_details == {"cache_read": 6}
    assert summary.partial_usage_calls == 1


def test_usage_missing_value_is_not_zero_or_estimate(usage_location):
    from memory.usage import UsageStore, usage_callback

    paths, scope, _, thread_id = usage_location
    store = UsageStore(paths.sessions_db)

    def recorder(request_id):
        return usage_callback(store, scope=scope, thread_id=thread_id, request_id=request_id, run_id=None, stage="planning")

    recorder("empty").on_llm_end(LLMResult(generations=[], llm_output={"estimated_input_tokens": 800}), run_id=uuid4())
    unknown = store.summarize(scope, thread_id, request_id="empty")
    assert (unknown.input_tokens, unknown.output_tokens, unknown.total_tokens) == (None, None, None)
    assert unknown.missing_usage_calls == 1
    assert unknown.incomplete

    recorder("zero").on_llm_end(_response(0, 0, 0), run_id=uuid4())
    zero = store.summarize(scope, thread_id, request_id="zero")
    assert (zero.input_tokens, zero.output_tokens, zero.total_tokens, zero.missing_usage_calls) == (0, 0, 0, 0)
    assert not zero.incomplete

    recorder("partial").on_llm_end(LLMResult(generations=[], llm_output={"token_usage": {
        "prompt_tokens": 8, "prompt_tokens_details": {"cached_tokens": 6},
    }}), run_id=uuid4())
    partial = store.summarize(scope, thread_id, request_id="partial")
    assert (partial.input_tokens, partial.output_tokens, partial.total_tokens) == (8, None, None)
    assert partial.input_token_details == {"cache_read": 6}
    assert partial.partial_usage_calls == 1

    recorder("provider-total").on_llm_end(_response(10, 4, 20, output_token_details={"reasoning": 3}), run_id=uuid4())
    summary = store.summarize(scope, thread_id)
    assert (summary.call_count, summary.input_tokens, summary.output_tokens, summary.total_tokens) == (4, 18, 4, 20)
    assert summary.missing_usage_calls == summary.partial_usage_calls == 1
    assert summary.output_token_details == {"reasoning": 3}


def test_query_is_scoped_and_reports_incomplete_storage(usage_location, tmp_path, caplog):
    from memory.usage import UsageStore, usage_callback

    paths, scope, _, thread_id = usage_location
    store = UsageStore(paths.sessions_db)
    recorder = usage_callback(store, scope=scope, thread_id=thread_id, request_id="r1", run_id=None, stage="run_summary")
    recorder.on_llm_end(_response(), run_id=uuid4())

    foreign_scopes = (
        resolve_scope(scope.principal_id, workspace=tmp_path / "other"),
        resolve_scope("local:100", workspace=tmp_path / "repo"),
    )
    for foreign in foreign_scopes:
        assert store.summarize(foreign, thread_id).call_count == 0
        with pytest.raises(LookupError):
            store.record(_usage(foreign, thread_id, str(uuid4())))

    with closing(sqlite3.connect(paths.sessions_db)) as conn, conn:
        conn.execute("""CREATE TRIGGER reject_usage BEFORE INSERT ON model_usage
            BEGIN SELECT RAISE(ABORT, '不应泄漏的数据库原始内容'); END""")
    new_call = uuid4()
    reply = StreamModel().invoke("写周报", config={"callbacks": [recorder], "run_id": new_call})
    assert reply.content == "回复"
    summary = store.summarize(scope, thread_id, request_id="r1")
    assert summary.call_count == 1
    assert summary.storage_incomplete
    assert summary.missing_usage_calls == 0
    assert not store.summarize(scope, thread_id, request_id="r2").storage_incomplete
    assert "统计可能不完整" in caplog.text
    assert "不应泄漏的数据库原始内容" not in caplog.text

    with closing(sqlite3.connect(paths.sessions_db)) as conn, conn:
        conn.execute("DROP TRIGGER reject_usage")
    recorder.on_llm_end(_response(), run_id=new_call)
    summary = store.summarize(scope, thread_id, request_id="r1")
    assert (summary.call_count, summary.total_tokens) == (2, 28)
    assert not summary.incomplete


def _usage(scope, thread_id, call_id):
    from memory.usage import ModelUsage

    return ModelUsage(model_call_id=call_id, scope=scope, thread_id=thread_id, request_id="r1",
                      stage="decision", occurred_at=NOW)


def test_same_call_can_fill_missing_fields_but_cannot_move_to_another_request(usage_location):
    from dataclasses import replace

    from memory.usage import UsageConflictError, UsageStore

    paths, scope, _, thread_id = usage_location
    store = UsageStore(paths.sessions_db)
    call = _usage(scope, thread_id, "model-call")
    store.record(call)
    store.record(replace(call, input_tokens=8, input_token_details={"cache_read": 6}))
    store.record(replace(call, input_tokens=9, output_tokens=2, total_tokens=10,
                         input_token_details={"cache_read": 7, "cache_creation": 1}))
    with pytest.raises(UsageConflictError):
        store.record(replace(call, request_id="different-request"))

    summary = UsageStore(paths.sessions_db).summarize(scope, thread_id)
    assert (summary.call_count, summary.input_tokens, summary.output_tokens, summary.total_tokens) == (1, 8, 2, 10)
    assert summary.input_token_details == {"cache_read": 6, "cache_creation": 1}

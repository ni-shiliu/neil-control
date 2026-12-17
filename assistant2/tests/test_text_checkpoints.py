import sqlite3
from contextlib import closing
from typing import TypedDict

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from memory.checkpoints import open_memory_checkpoints


def test_run_checkpoints_and_pending_writes_are_json_text(tmp_path):
    class State(TypedDict):
        messages: list

    reply = AIMessage(content="第一行\n第二行", tool_calls=[{
        "id": "test", "name": "lookup", "args": {"text": "中文"},
    }])
    result = ToolMessage(content="结果", tool_call_id="test")
    graph = StateGraph(State)
    graph.add_node("save", lambda _state: {"messages": [reply, result]})
    graph.add_edge(START, "save")
    graph.add_edge("save", END)
    config = {"configurable": {"thread_id": "execution:test"}}
    path = tmp_path / "checkpoints.sqlite3"
    with open_memory_checkpoints(path) as saver:
        graph.compile(checkpointer=saver).invoke({"messages": []}, config, durability="sync")

    with open_memory_checkpoints(path) as saver:
        assert saver.get_tuple(config).checkpoint["channel_values"]["messages"] == [reply, result]
        for table, column in (("checkpoints", "checkpoint"), ("checkpoints", "metadata"), ("writes", "value")):
            assert saver.conn.execute(
                f"SELECT DISTINCT typeof({column}), json_valid({column}) FROM {table}",
            ).fetchall() == [("text", 1)]


def test_text_checkpoint_resumes_an_interrupt_after_reopening(tmp_path):
    class State(TypedDict):
        content: str

    graph = StateGraph(State)
    graph.add_node("review", lambda state: {"content": interrupt(state["content"])})
    graph.add_edge(START, "review")
    graph.add_edge("review", END)
    config = {"configurable": {"thread_id": "execution:review"}}
    path = tmp_path / "checkpoints.sqlite3"
    with open_memory_checkpoints(path) as saver:
        paused = graph.compile(checkpointer=saver).invoke({"content": "请确认"}, config, durability="sync")
        assert paused["__interrupt__"][0].value == "请确认"

    with open_memory_checkpoints(path) as saver:
        resumed = graph.compile(checkpointer=saver).invoke(Command(resume="已确认"), config, durability="sync")
        assert resumed["content"] == "已确认"
        assert saver.conn.execute("SELECT DISTINCT typeof(value) FROM writes").fetchall() == [("text",)]


def test_legacy_checkpoint_db_remains_available_in_original_format(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE checkpoints (checkpoint BLOB, metadata BLOB)")
        conn.execute("INSERT INTO checkpoints VALUES (?, ?)", (b"legacy-state", b"{}"))
    before = path.read_bytes()

    with pytest.raises(sqlite3.DatabaseError, match="新的数据库文件"):
        with open_memory_checkpoints(path):
            pytest.fail("本次空库切换不使用旧检查点库")
    assert path.read_bytes() == before

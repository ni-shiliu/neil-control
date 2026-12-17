"""会话、对话轮次和模型用量的 SQLite 表。"""

import sqlite3


_CREATE_CONVERSATIONS = """CREATE TABLE IF NOT EXISTS conversations (
    thread_id TEXT PRIMARY KEY NOT NULL,
    principal_id TEXT NOT NULL,
    project_id TEXT,
    created_at TEXT NOT NULL,
    agent_id TEXT,
    title TEXT NOT NULL,
    title_source TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0, 1)),
    last_activity_at TEXT,
    revision INTEGER NOT NULL DEFAULT 0,
    summary_text TEXT,
    summary_revision INTEGER,
    compaction_owner TEXT,
    compaction_until TEXT
)"""
_CREATE_LIST_INDEX = """CREATE INDEX IF NOT EXISTS conversations_list
    ON conversations (
        principal_id, project_id, pinned DESC, COALESCE(last_activity_at, created_at) DESC, thread_id
    )"""

_CREATE_TURNS = """CREATE TABLE IF NOT EXISTS turns (
    turn_id INTEGER PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES conversations(thread_id) ON DELETE CASCADE,
    request_id TEXT NOT NULL UNIQUE,
    agent_version TEXT NOT NULL,
    source TEXT NOT NULL,
    user_text TEXT NOT NULL,
    reply_text TEXT,
    question TEXT,
    plan_task_id TEXT,
    plan_version INTEGER,
    task_plan_json TEXT,
    execution_status TEXT,
    execution_reason TEXT,
    run_id TEXT,
    received_at TEXT NOT NULL,
    completed_at TEXT,
    state TEXT NOT NULL CHECK(state IN ('processing', 'unknown', 'complete')),
    owner_token TEXT,
    lease_until TEXT,
    summarized INTEGER NOT NULL DEFAULT 0 CHECK(summarized IN (0, 1)),
    notes_json TEXT NOT NULL DEFAULT '{}'
)"""
_CREATE_ACTIVE_INDEX = """CREATE UNIQUE INDEX IF NOT EXISTS turns_active_thread
    ON turns(thread_id) WHERE state = 'processing'"""
_CREATE_THREAD_INDEX = "CREATE INDEX IF NOT EXISTS turns_by_thread ON turns(thread_id, turn_id)"

_CREATE_USAGE = """CREATE TABLE IF NOT EXISTS model_usage (
    model_call_id TEXT PRIMARY KEY NOT NULL,
    turn_id INTEGER REFERENCES turns(turn_id) ON DELETE CASCADE,
    thread_id TEXT REFERENCES conversations(thread_id) ON DELETE CASCADE,
    operation_id TEXT,
    stage TEXT NOT NULL CHECK(stage IN ('decision', 'planning', 'execution', 'conversation_summary', 'run_summary')),
    run_id TEXT,
    occurred_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('completed', 'failed', 'interrupted')),
    provider TEXT,
    model TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    total_tokens INTEGER,
    input_token_details TEXT NOT NULL,
    output_token_details TEXT NOT NULL,
    CHECK ((turn_id IS NOT NULL AND thread_id IS NULL AND operation_id IS NULL)
        OR (turn_id IS NULL AND thread_id IS NOT NULL AND operation_id IS NOT NULL))
)"""
_CREATE_TURN_INDEX = "CREATE INDEX IF NOT EXISTS model_usage_by_turn ON model_usage(turn_id)"
_CREATE_OPERATION_INDEX = "CREATE INDEX IF NOT EXISTS model_usage_by_operation ON model_usage(thread_id, operation_id)"

def initialize_session_tables(conn: sqlite3.Connection) -> None:
    with conn:
        for statement in (_CREATE_CONVERSATIONS, _CREATE_LIST_INDEX, _CREATE_TURNS, _CREATE_ACTIVE_INDEX,
                          _CREATE_THREAD_INDEX, _CREATE_USAGE, _CREATE_TURN_INDEX, _CREATE_OPERATION_INDEX):
            conn.execute(statement)

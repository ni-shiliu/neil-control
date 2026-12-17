"""统一记忆库的 SQLite 检查点与写入协调。"""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from fcntl import LOCK_EX, flock
from pathlib import Path

from common.sqlite_checkpoints import TextSqliteSaver

from .schema import initialize_session_tables
from .sessions import _ensure_database_file


def execution_checkpoint_key(run_id: str) -> str:
    return f"execution:{run_id}"


@contextmanager
def _checkpoint_write_lock(db_path: Path) -> Iterator[None]:
    # 两次提交分别由 LangGraph 和应用完成。文件锁跨连接协调这段短写入，进程退出后由系统释放。
    db_path = db_path.resolve()
    path = db_path.with_name(f".{db_path.name}.lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        flock(fd, LOCK_EX)
        yield
    finally:
        os.close(fd)


@contextmanager
def open_memory_checkpoints(db_path: Path) -> Iterator[TextSqliteSaver]:
    db_path = db_path.absolute()
    _ensure_database_file(db_path)
    with closing(sqlite3.connect(db_path, timeout=5.0, check_same_thread=False)) as conn:
        with _checkpoint_write_lock(db_path):
            saver = TextSqliteSaver(conn)
            saver.setup()
            conn.execute("PRAGMA journal_mode=WAL").fetchone()
            initialize_session_tables(conn)
        yield saver

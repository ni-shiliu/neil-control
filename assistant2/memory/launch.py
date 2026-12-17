"""按默认配置启动具有持久会话的 CLI。"""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from agents.definitions import builder, settings
from agents.environment import SHELL_ACCESS_ENV, load_environment, parse_shell_access
from orchestration import app as orchestration
from task_plan import app as planning

from .runtime import MemoryCli, open_memory_cli
from .scope import SESSIONS_DB_NAME


DATA_ROOT_ENV = "ASSISTANT2_MEMORY_DATA_ROOT"


class MemoryCliStartupError(Exception):
    """启动配置或会话存储不可用。"""


def _utc_now() -> datetime:
    return datetime.now(UTC)


@contextmanager
def open_default_memory_cli() -> Iterator[MemoryCli]:
    """解析一次默认入口配置，交给现有的五层装配管理资源。"""
    from perception.app import show_cli_progress

    sessions_db = None
    with ExitStack() as resources:
        try:
            # 读取项目的 .env。已导出的值由现有环境加载器保留。
            load_environment()
            configured_root = os.environ.get(DATA_ROOT_ENV)
            root = Path(configured_root).expanduser() if configured_root else Path.home() / ".assistant2"
            root = root.absolute()
            sessions_db = root / "memory" / SESSIONS_DB_NAME
            shell_access = parse_shell_access(os.environ.get(SHELL_ACCESS_ENV))
            # 项目身份沿用 Agent 的项目根。提交与恢复共用启动时解析出的两个数据库路径。
            cli = resources.enter_context(open_memory_cli(
                workspace=builder.WORK_DIR, data_root=root, settings_path=settings.SETTINGS_FILE,
                task_db_path=planning.resolve_db_path().absolute(),
                orchestration_db_path=orchestration.resolve_db_path().absolute(),
                clock=_utc_now, shell_access=shell_access, retention_days=30, progress=show_cli_progress,
            ))
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
            location = f"（会话库 {sessions_db}）" if sessions_db is not None else ""
            raise MemoryCliStartupError(f"{error}{location}") from None
        yield cli

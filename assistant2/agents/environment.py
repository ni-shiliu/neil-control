"""读取运行 Agent 所需的环境配置。"""

import os
from enum import Enum
from pathlib import Path


ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
SHELL_ACCESS_ENV = "SHELL_ACCESS"


class ShellAccess(Enum):
    """Agent 执行本机命令的方式。"""

    OFF = "off"
    CONFIRM = "confirm"
    AUTO = "auto"


def parse_shell_access(value: str | None) -> ShellAccess:
    """解析 SHELL_ACCESS，未设置或为空白时视为 off，取值无效时报错。"""
    if value is None or not value.strip():
        return ShellAccess.OFF
    try:
        return ShellAccess(value.strip().lower())
    except ValueError:
        raise ValueError(
            f"环境变量 {SHELL_ACCESS_ENV} 只能取 off、confirm 或 auto，收到的取值是：{value}"
        ) from None


def load_environment(env_file: Path | None = None) -> None:
    """把项目目录下 .env 里的配置读入环境变量，已存在的变量不被覆盖。"""
    # 只在读取运行配置时才需要这个库，所以在这里导入，不放在模块顶部。
    from dotenv import load_dotenv

    # 文件不存在时不做任何事，配置全部由已有的环境变量提供。
    load_dotenv(ENV_FILE if env_file is None else env_file)

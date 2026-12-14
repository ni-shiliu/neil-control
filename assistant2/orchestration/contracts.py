"""编排层的执行结果契约与工作单兼容导出。"""

from dataclasses import dataclass
from typing import Literal

from common.contracts import WorkOrder as WorkOrder


@dataclass(frozen=True)
class RunResult:
    run_id: str
    status: Literal["completed", "waiting", "failed"]
    output: str | None = None
    reason: str | None = None

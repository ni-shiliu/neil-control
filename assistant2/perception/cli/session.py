"""运行 CLI 输入循环并呈现调用结果。"""

import sys
from collections.abc import Callable

from common.contracts import NeedsInput, OutgoingResponse, PlanRef
from langchain_core.runnables import Runnable

from perception.inputs import CliInput


def format_outgoing_response(response: OutgoingResponse) -> str:
    """把上行到感知层的响应转成终端文本。"""
    planning = response.planning
    if isinstance(planning, NeedsInput):
        return planning.question
    if planning is None and response.execution_status is None and response.reply and response.reply.strip():
        return response.reply
    if not isinstance(planning, PlanRef):
        raise ValueError("响应缺少规划结果。")
    plan_label = f"任务 {planning.task_id} 的计划 v{planning.version}"
    match response.execution_status:
        case "completed":
            lines = (f"{plan_label} 执行完成。", response.reply, response.execution_reason)
        case "waiting":
            lines = (f"{plan_label} 等待处理。", response.execution_reason)
        case "failed":
            lines = (f"{plan_label} 执行失败。", response.execution_reason)
        case _:
            lines = (f"{plan_label} 已准备。", response.reply)
    return "\n".join(line for line in lines if line)


def run_cli(
    adapter: Runnable[str, CliInput],
    *,
    dispatch: Callable[[CliInput], object],
) -> None:
    while True:
        try:
            text = input("> ")
        except EOFError:
            return

        try:
            cli_input = adapter.invoke(text)
            # 校验通过后，由感知层提交入口统一构造请求并交给下游。
            result = dispatch(cli_input)
        except Exception as exc:
            print(f"提交失败：{exc}", file=sys.stderr)
        else:
            # 下层返回响应时转成文本，其他结果按原样打印。
            print(format_outgoing_response(result) if isinstance(result, OutgoingResponse) else result)

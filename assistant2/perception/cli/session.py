"""运行 CLI 输入循环并呈现调用结果。"""

import sys
from collections.abc import Callable
from typing import TYPE_CHECKING

from common.contracts import NeedsInput, OutgoingResponse, PlanRef
from langchain_core.runnables import Runnable

from perception.inputs import CliInput

from .commands import TERMINAL_COMMANDS, find_command, format_help, parse_command, unknown_command

if TYPE_CHECKING:
    from .conversations import ConversationController


def show_cli_progress(message: str) -> None:
    if sys.stdin.isatty() and sys.stdout.isatty():
        print(message, flush=True)


def format_outgoing_response(response: OutgoingResponse) -> str:
    """把上行到感知层的响应转成终端文本。"""
    if response.memory_notice:
        if response.planning is None and response.execution_status is None and not response.reply:
            return response.memory_notice
        return f"{_format_response_body(response)}\n{response.memory_notice}"
    return _format_response_body(response)


def _format_response_body(response: OutgoingResponse) -> str:
    planning = response.planning
    if isinstance(planning, NeedsInput):
        return planning.question
    if planning is None and response.execution_status is None and response.reply and response.reply.strip():
        return response.reply
    if planning is None and response.execution_status == "failed" and response.execution_reason and response.run_id is None:
        return f"提交失败：{response.execution_reason}"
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
        case "rejected":
            lines = (f"{plan_label} Shell 审批已拒绝。", response.execution_reason)
        case "not_executed":
            lines = (f"{plan_label} Shell 未执行。", response.execution_reason)
        case _:
            lines = (f"{plan_label} 已准备。", response.reply)
    return "\n".join(line for line in lines if line)


def run_cli(
    adapter: Runnable[str, CliInput],
    *,
    dispatch: Callable[[CliInput], object],
    conversations: "ConversationController | None" = None,
) -> None:
    commands = (*TERMINAL_COMMANDS, *conversations.commands) if conversations is not None else TERMINAL_COMMANDS
    read_line = input
    paste_line = input
    if sys.stdin.isatty() and sys.stdout.isatty():
        # 文件重定向和管道继续使用逐行输入，只有交互终端才加载补全组件。
        from .terminal import create_terminal_prompt

        print("输入 /help 查看命令。")
        read_line = create_terminal_prompt(commands, conversations)
        paste_line = lambda prompt: read_line(prompt, complete=False)

    paste: list[str] | None = None
    while True:
        try:
            text = read_line("> ") if paste is None else paste_line("… ")
        except EOFError:
            return

        if paste is not None:
            if text == "/cancel":
                paste = None
                print("已取消多行输入。")
            elif text == "/send":
                text = "\n".join(paste)
                paste = None
                if text.strip():
                    _submit_text(text, adapter, dispatch)
                else:
                    print("多行输入为空。")
            else:
                paste.append(text)
            continue
        if not text.strip():
            continue
        parsed = parse_command(text) if "\n" not in text else None
        if parsed is not None:
            name, argument = parsed
            try:
                # 本地命令在请求创建前处理，避免初始化会话和 Agent 模型。
                command = find_command(name, commands)
                if command is None:
                    raise ValueError(unknown_command(name, commands))
                if command.name == "/exit":
                    if argument:
                        raise ValueError(f"用法：{command.usage}")
                    return
                if command.name == "/help":
                    print(format_help(argument, commands))
                elif command.name in {"/paste", "/send"}:
                    if argument:
                        raise ValueError(f"用法：{command.usage}")
                    if command.name == "/send":
                        raise ValueError("请先用 /paste 开始多行输入。")
                    paste = []
                    print("多行输入已开启。单独输入 /send 发送，或 /cancel 取消。")
                elif conversations is not None:
                    print(conversations.handle_command(command, argument))
            except Exception as exc:
                print(f"命令处理失败：{exc}", file=sys.stderr)
            continue

        _submit_text(text, adapter, dispatch)


def _submit_text(text: str, adapter: Runnable[str, CliInput], dispatch: Callable[[CliInput], object]) -> None:
    try:
        # 校验通过后，由感知层提交入口统一构造请求并交给下游。
        result = dispatch(adapter.invoke(text))
        print(format_outgoing_response(result) if isinstance(result, OutgoingResponse) else result)
    except Exception as exc:
        print(f"提交失败：{exc}", file=sys.stderr)

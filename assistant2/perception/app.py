"""装配感知层并启动 CLI。"""

from collections.abc import Callable
from datetime import datetime
from os import geteuid
from typing import TYPE_CHECKING

from agents.entry import receive

from perception.inputs import IncomingRequest

from .cli.adapter import build_cli_adapter
from .cli.session import run_cli, show_cli_progress as show_cli_progress
from .input_dispatch import build_input_dispatcher

if TYPE_CHECKING:
    from .cli.conversations import ConversationController


def run(
    *, submit: Callable[[IncomingRequest[object]], object] = receive,
    conversations: "ConversationController | None" = None,
    clock: Callable[[], datetime] | None = None,
) -> None:
    principal_id = f"local:{geteuid()}"
    if conversations is not None and conversations.scope.principal_id != principal_id:
        raise ValueError("会话主体与本地 CLI 身份不一致。")
    print("感知层 CLI 已启动")
    if conversations is not None and (message := conversations.startup()):
        print(message)

    adapter = build_cli_adapter(principal_id=principal_id)
    # 感知层只认识相邻的 Agent 层接收函数；绑定、规划和回执在其后的层内完成。
    get_thread_id = conversations.ensure_current if conversations is not None else None
    dispatch = build_input_dispatcher(submit=submit, get_thread_id=get_thread_id, clock=clock)
    run_cli(adapter, dispatch=dispatch, conversations=conversations)

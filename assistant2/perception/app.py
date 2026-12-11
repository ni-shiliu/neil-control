"""装配感知层并启动 CLI。"""

from collections.abc import Callable
from os import geteuid

from agents.entry import receive

from perception.inputs import IncomingRequest

from .cli.adapter import build_cli_adapter
from .cli.session import run_cli
from .input_dispatch import build_input_dispatcher


def run(*, submit: Callable[[IncomingRequest[object]], object] = receive) -> None:
    print("感知层 CLI 已启动")

    adapter = build_cli_adapter(principal_id=f"local:{geteuid()}")
    # 感知层只认识相邻的 Agent 层接收函数；绑定、规划和回执在其后的层内完成。
    dispatch = build_input_dispatcher(submit=submit)
    run_cli(adapter, dispatch=dispatch)

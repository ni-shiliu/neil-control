"""绑定 Agent 版本并向下游交接统一请求。"""

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TypeVar

from langchain_core.runnables import RunnableLambda

from agents.catalog import AgentCatalog
from common.contracts import AgentRef
from perception.inputs import IncomingRequest


# 处理函数沿用下游 submit 的返回类型。
Result = TypeVar("Result")
# 配置完成后保存 build_agent_entry 返回的 enter 函数。
_configured_entry: Callable[[IncomingRequest[object]], object] | None = None


class AgentSourceNotConfiguredError(LookupError):
    def __init__(self, source: str) -> None:
        super().__init__(f"请求来源未配置 Agent：{source}")


def configure_agent_entry(
    *,
    catalog: AgentCatalog,
    routes: Mapping[str, AgentRef],
    submit: Callable[[IncomingRequest[object]], object],
) -> None:
    """用显式配置装配 Agent 接收入口使用的处理函数。"""
    # global 让赋值更新 receive 读取的模块变量。
    global _configured_entry
    _configured_entry = build_agent_entry(catalog=catalog, routes=routes, submit=submit)


def receive(request: IncomingRequest[object]) -> object:
    """接收感知层交付的统一请求，首次调用时把全部 Agent 载入内存。"""
    entry = _configured_entry
    if entry is None:
        # 局部导入：definitions 要使用本模块的 configure_agent_entry，放在模块顶部会循环导入。
        from agents.definitions import configure_agents_entry

        # 第一条请求到达时载入一次，之后的请求直接按来源查内存中的路由表。
        configure_agents_entry()
        entry = _configured_entry
    return entry(request)


def build_agent_entry(
    *,
    catalog: AgentCatalog,
    routes: Mapping[str, AgentRef],
    submit: Callable[[IncomingRequest[object]], Result],
) -> Callable[[IncomingRequest[object]], Result]:
    # 保存配置时的路由副本，后续请求都从这份映射查找版本。
    configured_routes = dict(routes)

    def select_candidate(source: str) -> AgentRef:
        try:
            # CLI 请求的 source 为 "cli"，这里按来源取候选版本。
            return configured_routes[source]
        except KeyError:
            raise AgentSourceNotConfiguredError(source) from None

    # 左边查到候选版本后，右边检查该版本是否已登记且可选用。
    agent_selector = (
        RunnableLambda(select_candidate) | RunnableLambda(catalog.require_selectable)
    )

    def enter(request: IncomingRequest[object]) -> Result:
        # 组装 Runnable 时只保存处理步骤，invoke 时才实际执行查询与校验。
        selected_ref = agent_selector.invoke(request.source)
        # 统一请求是冻结对象，交给下游的副本只补齐 Agent 引用。
        bound_request = replace(request, agent_ref=selected_ref)
        # 此处的 submit 由 Agent 层配置，接收已填写 agent_ref 的请求。
        return submit(bound_request)

    # 配置阶段把函数交给 configure_agent_entry 保存，收到请求后由 receive 调用。
    return enter

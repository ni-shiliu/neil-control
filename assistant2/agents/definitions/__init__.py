"""按 Agent 版本装配接收入口，并缓存构建后的运行实例。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from graphlib import TopologicalSorter
import os
from pathlib import Path
from typing import TYPE_CHECKING

from agents.catalog import AgentCatalog
from agents.decision import DecisionInput, RequestDecision, build_request_decider
from agents.entry import configure_agent_entry
from agents.environment import SHELL_ACCESS_ENV, load_environment, parse_shell_access
from agents.model_config import ModelClientConfigurationError
from common.contracts import AgentRef, OutgoingResponse, PlanRef
from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import Runnable
from perception.inputs import CliPayload, IncomingRequest

from . import settings
from .builder import build_agent, build_model_client
from .settings import load_agents as load_agents

if TYPE_CHECKING:
    from memory.runtime import MemoryRuntime
    from memory.turns import ReceiptLookup


def build_planning_model(catalog: AgentCatalog, config_path: Path, agent_ref: AgentRef) -> BaseChatModel:
    """按登记的模型配置构建 Planner 的模型客户端，交给相邻的 Task 层使用。"""
    definition = catalog.get(agent_ref)
    try:
        # 重试预算由 Task 层的创建入口统一管理，客户端自身不重试。
        return build_model_client(definition, max_retries=0)
    except ModelClientConfigurationError as error:
        raise ModelClientConfigurationError(f"配置文件 {config_path}.{error}") from None


def _request_text(request: IncomingRequest[object]) -> str:
    payload = request.payload
    if not isinstance(payload, CliPayload) or not payload.text.strip():
        raise ValueError("请求正文没有可执行的文本。")
    return payload.text


def _work_instruction(text: str, task_plan) -> str:
    """把已发布的计划和请求原文拼成交给 Agent 的工作指令，节点按依赖顺序排列。"""
    nodes = {node.node_id: node for node in task_plan.nodes}
    order = TopologicalSorter({node_id: node.depends_on for node_id, node in nodes.items()}).static_order()
    steps = "\n".join(
        f"{index}. {node_id}：{nodes[node_id].objective}。验收：{'；'.join(nodes[node_id].acceptance_criteria)}"
        for index, node_id in enumerate(order, start=1)
    )
    criteria = "\n".join(f"- {criterion}" for criterion in task_plan.acceptance_criteria)
    return (
        "请按下面已发布的计划完成任务，完成后给出结果。\n"
        f"用户原始请求：\n{text}\n\n"
        f"计划步骤：\n{steps}\n\n"
        f"计划整体验收条件：\n{criteria}"
    )


def _reply_text(result: dict) -> str:
    content = result["messages"][-1].content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        # 工具调用后的回复可能是内容块列表，只拼接其中的文本。
        return "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return str(content)


class _AgentRuntime:
    def __init__(
        self,
        catalog: AgentCatalog,
        config_path: Path,
        task_receive: Callable[[IncomingRequest[object]], OutgoingResponse] | None = None,
        *, memory_runtime: MemoryRuntime | None = None, get_receipt: ReceiptLookup | None = None,
    ) -> None:
        self._catalog = catalog
        self._config_path = config_path
        self._task_receive = task_receive
        self._memory_runtime = memory_runtime
        self._get_receipt = get_receipt
        self._built_agents: dict[AgentRef, object] = {}
        self._request_deciders: dict[AgentRef, Runnable[str | DecisionInput, RequestDecision]] = {}

    def _get_request_decider(self, ref: AgentRef) -> Runnable[str | DecisionInput, RequestDecision]:
        if ref not in self._request_deciders:
            definition = self._catalog.get(ref)
            prompt = self._catalog.get_prompt(definition.prompt_ref)
            try:
                model = build_model_client(definition, max_retries=0)
            except ModelClientConfigurationError as error:
                raise ModelClientConfigurationError(f"配置文件 {self._config_path}.{error}") from None
            self._request_deciders[ref] = build_request_decider(model, system_prompt=prompt.text)
        return self._request_deciders[ref]

    def get_agent(self, ref: AgentRef) -> object:
        if ref not in self._built_agents:
            # 构建时使用入口所绑定的注册表，模型和提示词来自同一次配置读取。
            definition = self._catalog.get(ref)
            prompt = self._catalog.get_prompt(definition.prompt_ref)
            load_environment()
            shell_access = parse_shell_access(os.environ.get(SHELL_ACCESS_ENV))
            try:
                agent = build_agent(definition, system_prompt=prompt.text, shell_access=shell_access)
            except ModelClientConfigurationError as error:
                raise ModelClientConfigurationError(f"配置文件 {self._config_path}.{error}") from None
            self._built_agents[ref] = agent
        return self._built_agents[ref]

    def hand_off_request(self, request: IncomingRequest[object]) -> OutgoingResponse:
        """由已绑定的 Agent 直接回复，或交给 Task 层完成规划。"""
        ref = request.agent_ref
        if ref is None:
            raise ValueError("请求尚未绑定 Agent 版本。")
        text = _request_text(request)
        if self._memory_runtime is not None and request.thread_id is not None:
            definition = self._catalog.get(ref)
            prompt = self._catalog.get_prompt(definition.prompt_ref)
            return self._memory_runtime.handle_turn(
                request, decide=lambda value, config: self._get_request_decider(ref).invoke(value, config=config),
                submit=self._receive_task, get_receipt=self._get_receipt or (lambda _: None), system_prompt=prompt.text,
            )
        decision = self._get_request_decider(ref).invoke(text)
        if decision.kind == "reply":
            return OutgoingResponse(request_id=request.request_id, reply=decision.reply)

        # 只有 Agent 选择计划时，才向 Task 层交付已经绑定的请求。
        response = self._receive_task(request)
        if not isinstance(response.planning, PlanRef) or response.task_plan is None:
            # 补资料问题或下游交付的回执沿原调用链上行。
            return response
        instruction = _work_instruction(text, response.task_plan)
        # Agent 按版本构建一次并缓存，之后每个请求都用它执行。
        agent = self.get_agent(ref)
        # Agent 带检查点，调用时须给出会话线程；按请求 ID 区分，请求之间互不串扰。
        config = {"configurable": {"thread_id": request.request_id}}
        reply = _reply_text(agent.invoke({"messages": [{"role": "user", "content": instruction}]}, config))
        return replace(response, reply=reply)

    def _receive_task(self, request: IncomingRequest[object]) -> OutgoingResponse:
        if self._task_receive is None:
            raise ValueError("尚未配置 Task 层的接收函数。")
        return self._task_receive(request)


_runtime: _AgentRuntime | None = None


def hand_off_request(request: IncomingRequest[object]) -> OutgoingResponse:
    """使用当前 Agent 入口直接回复或处理任务。"""
    if _runtime is None:
        configure_agents_entry()
    return _runtime.hand_off_request(request)


def get_agent(ref: AgentRef) -> object:
    """获取已登记版本的 Agent，首次取用时完成构建。"""
    if _runtime is None:
        configure_agents_entry()
    return _runtime.get_agent(ref)


def configure_agents_entry(
    *, path: Path | None = None, submit: Callable[[IncomingRequest[object]], object] | None = None,
    memory_runtime: MemoryRuntime | None = None, get_receipt: ReceiptLookup | None = None,
    task_receive: Callable[[IncomingRequest[object]], OutgoingResponse] | None = None,
) -> None:
    """校验配置成功后发布新的入口和版本缓存。"""
    global _runtime
    if submit is not None and (memory_runtime is not None or task_receive is not None):
        raise ValueError("自定义 Agent 入口时，请在该入口内装配会话记忆和 Task 交接。")
    config_path = settings.SETTINGS_FILE if path is None else path
    catalog, routes = load_agents(config_path)
    if submit is None and task_receive is None:
        # 局部导入：Task 层入口到配置时才需要，避免模块导入阶段各层相互依赖。
        from task_plan.app import configure_task_entry

        # 相邻交界：同一份配置快照和模型客户端的构建函数交给 Task 层；
        # Task 层返回的响应回到本层，由 hand_off_request 执行并补充回复。
        task_receive = configure_task_entry(
            catalog=catalog, make_model=lambda agent_ref: build_planning_model(catalog, config_path, agent_ref)
        )
    runtime = _AgentRuntime(catalog, config_path, task_receive, memory_runtime=memory_runtime, get_receipt=get_receipt)
    if submit is None:
        submit = runtime.hand_off_request
    configure_agent_entry(catalog=catalog, routes=routes, submit=submit)
    _runtime = runtime

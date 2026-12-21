"""Task 层应用入口：接收已绑定请求，规划发布后产出响应。"""

import os
from collections.abc import Callable
from pathlib import Path

from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import Runnable, RunnableConfig, RunnableLambda

from agents.catalog import AgentCatalog
from agents.environment import ShellAccess
from common.contracts import AgentRef, NeedsInput, OutgoingResponse, PlanRef, SHELL_CAPABILITY
from perception.inputs import IncomingRequest

from .contracts import PlanningScope, ScopeItem, ScopeResolver
from .entry import MemoryContext, PrepareMemory, UsageForRequest, build_task_submit
from .planner import PlanningContext, PlanningDecision, build_planner
from .repository import SqliteTaskPlanRepository

# 首版默认数据路径与可覆盖它的环境变量。
DEFAULT_DB_PATH = Path(__file__).resolve().parents[1] / ".data" / "task_plan.sqlite3"
DB_PATH_ENV = "TASK_PLAN_DB_PATH"


def resolve_db_path(db_path: Path | None = None) -> Path:
    if db_path is not None:
        return db_path
    configured = os.environ.get(DB_PATH_ENV)
    if configured:
        return Path(configured)
    return DEFAULT_DB_PATH


def _catalog_scope(catalog: AgentCatalog, shell_access: ShellAccess) -> ScopeResolver:
    def resolve(_: str, agent_ref: AgentRef) -> PlanningScope:
        # 首版未接入资料源，用户材料内联在请求原文；能力取自已登记的 Agent 版本。
        definition = catalog.get(agent_ref)
        capabilities = tuple(
            ScopeItem(id=capability, description=capability)
            for capability in definition.capabilities
            if capability != SHELL_CAPABILITY or shell_access is ShellAccess.AUTO
        )
        if shell_access is ShellAccess.CONFIRM:
            capabilities += (ScopeItem(
                id=SHELL_CAPABILITY,
                description="执行层具备 Shell 工具。发起调用会暂停并等待用户审批，规划可先发布。",
            ),)
        return PlanningScope(sources=(), capabilities=capabilities)

    return resolve


def configure_task_entry(
    *,
    catalog: AgentCatalog,
    make_model: Callable[[AgentRef], BaseChatModel],
    db_path: Path | None = None,
    shell_access: ShellAccess = ShellAccess.OFF,
    resolve_scope: ScopeResolver | None = None,
    memory_context: MemoryContext | None = None,
    usage_for_request: UsageForRequest | None = None,
    prepare_memory: PrepareMemory | None = None,
    make_plan_receiver: Callable[
        [SqliteTaskPlanRepository], Callable[[IncomingRequest[object]], OutgoingResponse]
    ] | None = None,
) -> Callable[[IncomingRequest[object]], OutgoingResponse]:
    """配置 Task 层接收函数。

    相邻上游传入同一份 Agent 配置快照，以及按版本构建模型客户端的函数；
    本层不构建任何模型客户端。
    """
    repository = SqliteTaskPlanRepository(resolve_db_path(db_path))
    # 编排接收函数在装配时获取仓储，实际交接时只接收已规划请求。
    receive_plan = make_plan_receiver(repository) if make_plan_receiver is not None else None
    scope_resolver = resolve_scope if resolve_scope is not None else _catalog_scope(catalog, shell_access)
    # 每个已绑定版本各自缓存规划入口，模型客户端只按版本取用一次。
    entries: dict[AgentRef, Runnable] = {}

    def entry_for(agent_ref: AgentRef) -> Runnable:
        planner: Runnable[PlanningContext, PlanningDecision] | None = None

        def plan(context: PlanningContext, config: RunnableConfig) -> PlanningDecision:
            nonlocal planner
            if planner is None:
                # 查过原回执后才需要模型客户端。DeepSeek 通过函数调用返回结构化草案。
                planner = build_planner(make_model(agent_ref), method="function_calling")
            return planner.invoke(context, config=config)

        return build_task_submit(repository, planner=RunnableLambda(plan), resolve_scope=scope_resolver,
                                 memory_context=memory_context, usage_for_request=usage_for_request,
                                 prepare_memory=prepare_memory)

    def receive(bound_request: IncomingRequest[object]) -> OutgoingResponse:
        # 相邻上游只补齐 agent_ref；这里按版本取规划入口并补齐 planning。
        agent_ref = bound_request.agent_ref
        entry = entries.get(agent_ref)
        if entry is None:
            entry = entry_for(agent_ref)
            entries[agent_ref] = entry
        planned = entry.invoke(bound_request)
        planning = planned.planning
        if isinstance(planning, NeedsInput):
            # 缺少资料时只把问题交给上游，不发布计划。
            return OutgoingResponse(request_id=planned.request_id, planning=planning)
        if not isinstance(planning, PlanRef):
            raise ValueError("任务入口未返回规划结果。")
        if receive_plan is not None:
            # 计划提交后才交接，编排响应原样返回上游。
            return receive_plan(planned)
        # 默认 CLI 接线仍使用原有的计划快照响应。
        task_plan = repository.get_plan(planned.principal_id, planning)
        return OutgoingResponse(request_id=planned.request_id, planning=planning, task_plan=task_plan)

    return receive

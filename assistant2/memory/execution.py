"""为已绑定的 Deep Agent 提供独立 Run 记忆和模型预算。"""

from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
import json
import logging
from pathlib import Path

from deepagents.backends import CompositeBackend, StateBackend
from deepagents.middleware import SummarizationMiddleware, UnsupportedContentMiddleware
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain.agents.structured_output import AutoStrategy, ProviderStrategy, ToolStrategy
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import ensure_config, merge_configs, set_config_context

from common.contracts import WorkOrder
from perception.inputs import CliPayload, IncomingRequest

from .context import ContextBudgetError, ModelBudget, PreparedContext
from .scope import MemoryScope, resolve_scope
from .turns import TurnConflictError
from .usage import UsageStage, UsageStore, usage_callback


RUN_ARTIFACTS_ROOT = "/run-memory"
_ORDER = "run-memory:order"
_RULES = "run-memory:rules"
_REFERENCE = "run-memory:reference"
_NOTES = "run-memory:notes"
_FIXED_IDS = {_ORDER, _RULES, _REFERENCE, _NOTES}
_LOG = logging.getLogger(__name__)
RunSummarizer = Callable[[list[AnyMessage], RunnableConfig], str]


@dataclass(frozen=True)
class RunMemoryContext:
    scope: MemoryScope
    thread_id: str
    request_id: str
    run_id: str
    budget: ModelBudget


def _initial_messages(prepared: PreparedContext, work_order: HumanMessage) -> list[AnyMessage]:
    rules = [rule.text for rule in (prepared.rules.project, prepared.rules.user) if rule is not None]
    messages: list[AnyMessage] = []
    if rules:
        messages.append(SystemMessage(id=_RULES, content="\n\n".join(rules)))
    if prepared.summary is not None:
        messages.append(HumanMessage(id=_REFERENCE, content="会话摘要，仅供事实参考。\n" + prepared.summary.content))
    if prepared.notes:
        notes = [dict(来源=note.source, 内容=note.body) for note in prepared.notes]
        messages.append(HumanMessage(id=_NOTES, content="自动笔记，仅供事实参考。\n" + json.dumps(notes, ensure_ascii=False)))
    messages.append(work_order.model_copy(update={"id": _ORDER}))
    return messages


class ExecutionMemory:
    def __init__(self, usage: UsageStore, *, workspace: Path | None,
                 read_context: Callable[[IncomingRequest[object]], PreparedContext], model_budget: ModelBudget,
                 summarize: RunSummarizer, token_counter: Callable[..., int] = count_tokens_approximately) -> None:
        self._usage = usage
        self._workspace = workspace.resolve() if workspace is not None else None
        self._read_context = read_context
        self._model_budget = model_budget
        self._summarize = summarize
        self._token_counter = token_counter

    def context_for(self, request: IncomingRequest[object], order: WorkOrder) -> RunMemoryContext:
        if not request.thread_id or not isinstance(request.payload, CliPayload) or request.work_order != order:
            raise TurnConflictError()
        scope = resolve_scope(request.principal_id, workspace=self._workspace)
        return RunMemoryContext(scope, request.thread_id, request.request_id, order.run_id, self._model_budget)

    def prepare(self, request: IncomingRequest[object], order: WorkOrder, message: HumanMessage
                ) -> tuple[RunMemoryContext, list[AnyMessage]]:
        context = self.context_for(request, order)
        prepared = self._read_context(request)
        if prepared.text != request.payload.text:
            raise TurnConflictError()
        return context, _initial_messages(prepared, message)

    def middleware(self, model: BaseChatModel) -> tuple[AgentMiddleware, ...]:
        return (_RunSummarization(model, self._usage, self._summarize, self._token_counter),
                _FinalModelBudget(self._usage, self._token_counter))


@dataclass
class _ModelTurn:
    run: RunMemoryContext
    protected: list[AnyMessage]
    maximum: int
    soft_limit: int
    calls: int = 0
    rejected_size: int | None = None


_turn: ContextVar[_ModelTurn | None] = ContextVar("execution_model_turn", default=None)


def _usage_for(usage: UsageStore, run: RunMemoryContext, stage: UsageStage) -> RunnableConfig:
    return {"callbacks": [usage_callback(usage, scope=run.scope, thread_id=run.thread_id, request_id=run.request_id,
                                         run_id=run.run_id, stage=stage)]}


class _RunSummaryUnavailable(Exception):
    pass


class _RunSummarization(SummarizationMiddleware):
    def __init__(self, model: BaseChatModel, usage: UsageStore, summarize: RunSummarizer,
                 token_counter: Callable[..., int]) -> None:
        self._usage = usage
        self._summarize = summarize
        backend = CompositeBackend(default=StateBackend(), routes={f"{RUN_ARTIFACTS_ROOT}/": StateBackend()},
                                   artifacts_root=RUN_ARTIFACTS_ROOT)
        # Run 历史从 AI/Tool 对开始，不能按首条 HumanMessage 修剪。摘要调用方绑定自己的模型预算。
        super().__init__(model, backend=backend, keep=("messages", 2), token_counter=token_counter,
                         trim_tokens_to_summarize=None, summarizer=self._tracked_summary)

    @property
    def name(self) -> str:
        # Deep Agents 以中间件名替换内置摘要器。原生工具配对与审批中间件继续工作。
        return "SummarizationMiddleware"

    def _tracked_summary(self, messages: list[AnyMessage]) -> str:
        turn = _turn.get()
        if turn is None:
            raise _RunSummaryUnavailable()
        try:
            summary = self._summarize(messages, _usage_for(self._usage, turn.run, "run_summary"))
        except Exception:
            raise _RunSummaryUnavailable() from None
        if not isinstance(summary, str) or not summary.strip():
            raise _RunSummaryUnavailable()
        return summary.strip()

    def _input_budget(self, request):
        turn = _turn.get()
        return turn.maximum if turn is not None else super()._input_budget(request)

    def _should_summarize(self, messages, total_tokens):
        turn = _turn.get()
        return total_tokens >= turn.soft_limit if turn is not None else super()._should_summarize(messages, total_tokens)

    def _count_tokens(self, messages, system_message, tools):
        turn = _turn.get()
        if turn is not None:
            messages = [*turn.protected, *messages]
        return super()._count_tokens(messages, system_message, tools)

    def wrap_model_call(self, request, handler):
        run = request.runtime.context
        if not isinstance(run, RunMemoryContext):
            raise ValueError("持久 Run 缺少已授权的运行上下文。")
        protected = [msg for msg in request.messages if msg.id in _FIXED_IDS]
        if not any(msg.id == _ORDER for msg in protected):
            raise ValueError("持久 Run 缺少原工作单。")
        # 摘要和原生切分只处理这次 Run 的往返。固定材料仍留在检查点，出模型前原样接回。
        history = request.override(messages=[msg for msg in request.messages if msg.id not in _FIXED_IDS],
                                   state={**request.state, "messages": [msg for msg in request.state["messages"]
                                                                        if msg.id not in _FIXED_IDS]})
        maximum, soft = run.budget.limits()
        turn = _ModelTurn(run, protected, maximum, soft)
        token = _turn.set(turn)

        def with_fixed(candidate):
            return handler(candidate.override(messages=[*turn.protected, *candidate.messages]))

        try:
            effective = self._get_effective_messages(history)
            if self._count_tokens(effective, history.system_message, history.tools) >= soft:
                turn.protected = [msg for msg in turn.protected if msg.id != _NOTES]
            try:
                return super().wrap_model_call(history, with_fixed)
            except _RunSummaryUnavailable:
                _LOG.warning("Run 摘要生成失败，保留已提交的 Run 历史。")
                if turn.calls:
                    raise ContextBudgetError(turn.rejected_size or maximum, maximum) from None
                return with_fixed(history.override(messages=effective))
        finally:
            _turn.reset(token)

    async def awrap_model_call(self, request, handler):
        raise RuntimeError("持久 Run 由同步 Harness 入口执行。")


class _FinalModelBudget(UnsupportedContentMiddleware):
    def __init__(self, usage: UsageStore, token_counter: Callable[..., int]) -> None:
        self._usage = usage
        self._token_counter = token_counter

    @property
    def name(self) -> str:
        return "UnsupportedContentMiddleware"

    def wrap_model_call(self, request, handler):
        # 沿用 Deep Agents 的内容适配，在技能和工具中间件完成装配后检查实际模型输入。
        def invoke(candidate: ModelRequest) -> ModelResponse:
            turn = _turn.get()
            if turn is None:
                raise ValueError("持久 Run 缺少模型调用范围。")

            def call(final):
                tools = list(final.tools)
                response_format = final.response_format
                if isinstance(response_format, AutoStrategy):
                    response_format = ToolStrategy(response_format.schema)
                if isinstance(response_format, ToolStrategy):
                    tools.extend({"name": item.name, "description": item.description, "parameters": item.json_schema}
                                 for item in response_format.schema_specs)
                elif isinstance(response_format, ProviderStrategy):
                    schema = response_format.schema_spec
                    tools.append({"name": schema.name, "description": schema.description, "parameters": schema.json_schema})
                messages = [final.system_message, *final.messages] if final.system_message is not None else final.messages
                size = self._token_counter(messages, tools=tools)
                if size > turn.maximum:
                    raise ContextOverflowError("执行模型输入超过硬预算。")
                if (turn.rejected_size is not None and size >= turn.rejected_size) or turn.calls >= 2:
                    raise ContextBudgetError(size, turn.maximum)
                config = merge_configs(ensure_config(), _usage_for(self._usage, turn.run, "execution"))
                turn.calls += 1
                try:
                    with set_config_context(config) as context:
                        return context.run(handler, final)
                except ContextOverflowError:
                    turn.rejected_size = size
                    raise

            try:
                return call(candidate)
            except ContextOverflowError:
                if not any(msg.id == _NOTES for msg in candidate.messages):
                    raise
                turn.protected = [msg for msg in turn.protected if msg.id != _NOTES]
                return call(candidate.override(messages=[msg for msg in candidate.messages if msg.id != _NOTES]))

        return super().wrap_model_call(request, invoke)

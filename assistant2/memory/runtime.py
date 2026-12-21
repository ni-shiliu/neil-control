"""处理已绑定 Agent 的会话上下文、当轮结算和自动笔记补写。"""

import logging
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cache
from os import geteuid
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Literal, cast

from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import RunnableConfig

from agents.decision import AgentDecisionError, DecisionInput, RequestDecision
from agents.environment import ShellAccess
from agents.model_config import MissingModelApiKeyError, ModelClientConfigurationError
from common.contracts import AgentRef, OutgoingResponse
from perception.inputs import CliPayload, IncomingRequest
from task_plan.planner import PlanningError
from task_plan.validation import PlanValidationError

from .context import CompactResult, ContextBudgetError, ContextService, ConversationSummarizer, ModelBudget, PreparedContext, TokenEstimator
from .notes import InvalidNoteCandidateError, NoteStore
from .scope import MemoryScope, resolve_scope
from .turns import ConversationBusyError, ConversationHistory, ConversationStore, PendingNote, ReceiptLookup, TurnClaim, TurnConflictError
from .usage import UsageStage, UsageStore, usage_callback

if TYPE_CHECKING:
    from perception.cli.conversations import ConversationController
    from task_plan.planner import PlanningContext
    from task_plan.repository import SqliteTaskPlanRepository


_LOG = logging.getLogger(__name__)
_MEMORY_CLAIM = re.compile(
    r"已(?:经)?(?:为你|替你)?(?:记住|记下|保存|存入记忆)|我(?:会|已经)?记住了?|记住了|"
    r"\b(?:i(?:'ve| have) (?:remembered|saved|stored)|saved (?:it|this) to memory)\b", re.IGNORECASE,
)
DecisionCall = Callable[[DecisionInput, RunnableConfig], RequestDecision]
TaskReceive = Callable[[IncomingRequest[object]], OutgoingResponse]
ModelStage = Literal["decision", "planning", "execution", "summary"]
ModelFactory = Callable[[AgentRef, ModelStage], BaseChatModel]
PreDispatchStage = Literal["意图判断", "任务规划", "派发准备"]


@dataclass(frozen=True)
class MemoryCli:
    _submit: TaskReceive
    _conversations: "ConversationController"
    _clock: Callable[[], datetime]

    def run(self) -> None:
        from perception.app import run

        run(submit=self._submit, conversations=self._conversations, clock=self._clock)


@dataclass
class _ActiveRequest:
    request: IncomingRequest[CliPayload]
    claim: TurnClaim
    context: PreparedContext
    pre_dispatch_stage: PreDispatchStage | None = None


class MemoryRuntime:
    def __init__(self, store: ConversationStore, context: ContextService, notes: NoteStore, usage: UsageStore, *,
                 workspace: Path | None, model_budget: ModelBudget, estimate: TokenEstimator,
                 summarize: ConversationSummarizer, load_decision_budget: Callable[[], ModelBudget] | None = None) -> None:
        self._store = store
        self._context = context
        self._notes = notes
        self._usage = usage
        self._workspace = workspace.resolve() if workspace is not None else None
        self._model_budget = model_budget
        self._load_decision_budget = load_decision_budget
        self._estimate = estimate
        self._summarize = summarize
        self._active: ContextVar[_ActiveRequest | None] = ContextVar("memory_active_request", default=None)

    def inspect_context(self, scope: MemoryScope, history: ConversationHistory, *, system_prompt: str) -> PreparedContext:
        return self._context.inspect(scope, history, system_prompt=system_prompt, budget=self._model_budget,
                                     estimate=self._estimate)

    def compact(self, scope: MemoryScope, thread_id: str, *, operation_id: str) -> CompactResult:
        return self._context.compact(scope, thread_id, operation_id=operation_id, summarize=self._summarize)

    def handle_turn(self, request: IncomingRequest[CliPayload], *, decide: DecisionCall, submit: TaskReceive,
                    get_receipt: ReceiptLookup, system_prompt: str = "") -> OutgoingResponse:
        scope = resolve_scope(request.principal_id, workspace=self._workspace)
        try:
            claim = self._store.claim(scope, request)
        except ConversationBusyError:
            # 下游可能已经完成，而原请求在提交本轮前中断。核对回执后再争取处理权。
            self._reconcile_prior(scope, request.thread_id, request.request_id, get_receipt)
            claim = self._store.claim(scope, request)

        if claim.status != "new":
            receipt = self._store.reconcile(claim, get_receipt=get_receipt)
            if receipt is None:
                return OutgoingResponse(request.request_id, reply="该请求的结果仍待核对。")
            self._finish_notes(claim)
            return self._with_memory_notice(claim, receipt)

        text = request.payload.text
        stage: PreDispatchStage | None = None
        try:
            self._reconcile_prior(scope, claim.thread_id, claim.request_id, get_receipt)
            self._retry_prior_notes(scope, claim.thread_id)
            stage = "意图判断"
            decision, context = self._decide(claim, text, system_prompt, decide)
            stage = None
            if decision.kind == "reply":
                response = OutgoingResponse(request.request_id, reply=decision.reply)
            else:
                if not self._store.renew(claim):
                    raise ConversationBusyError()
                active = _ActiveRequest(request, claim, context)
                token = self._active.set(active)
                try:
                    # 下游只收到原请求。关联的片段仅在这次调用期间由查询接口提供。
                    response = submit(request)
                except BaseException:
                    stage = active.pre_dispatch_stage
                    raise
                finally:
                    self._active.reset(token)

            pending = self._validated_notes(scope, decision, text)
            # 把可识别的模型保存声明换成应用根据落盘状态生成的回执。
            claims_saved = decision.kind == "reply" and bool(response.reply and _MEMORY_CLAIM.search(response.reply))
            if claims_saved:
                response = replace(response, reply=None)
            memory_requested = decision.memory_intent or decision.note_candidate is not None or claims_saved
            self._store.complete(claim, text=text, response=response, pending_notes=pending,
                                 memory_requested=memory_requested)
        except BaseException as error:
            try:
                if stage is not None and isinstance(error, (Exception, KeyboardInterrupt)) and not isinstance(
                    error, (ConversationBusyError, TurnConflictError),
                ):
                    self._store.fail_before_dispatch(claim, text=text, reason=_failure_reason(stage, error))
                else:
                    self._store.release(claim)
            except Exception:
                _LOG.warning("未能立即结算或释放本轮处理权，待下次核对。")
            raise

        self._finish_notes(claim)
        return self._with_memory_notice(claim, response)

    def _with_memory_notice(self, claim: TurnClaim, response: OutgoingResponse) -> OutgoingResponse:
        try:
            notice = self._store.memory_notice(claim)
        except (sqlite3.Error, OSError):
            return response if response.memory_notice or response.reply or response.planning else replace(
                response, memory_notice="记忆保存状态待核对。",
            )
        return replace(response, memory_notice=notice) if notice != response.memory_notice else response

    def _set_pre_dispatch_stage(self, stage: PreDispatchStage | None) -> None:
        active = self._active.get()
        if active is None:
            raise TurnConflictError()
        active.pre_dispatch_stage = stage

    def read_for_request(self, request: IncomingRequest[object], *, stage: str, budget: ModelBudget | None = None,
                         estimate: TokenEstimator | None = None, force_shrink: bool = False,
                         snapshot: PreparedContext | None = None) -> PreparedContext:
        active = self._require_active(request)
        if budget is None and estimate is None:
            return replace(active.context, diagnostics=replace(active.context.diagnostics, stage=stage))
        if budget is None or estimate is None:
            raise ValueError("阶段上下文需要同时提供模型预算和估算器。")
        return self._context.prepare(active.claim, system_prompt=active.context.rules.system, text=active.context.text,
                                     model_budget=budget, estimate=estimate, summarize=self._summarize, stage=stage,
                                     force_shrink=force_shrink, snapshot=snapshot or active.context)

    def prepare_planning_context(self, context: "PlanningContext", *, budget: ModelBudget,
                                 estimate: Callable[["PlanningContext"], int], force_shrink: bool = False) -> PreparedContext:
        return self.read_for_request(context.request, stage="planning", budget=budget, force_shrink=force_shrink,
                                     snapshot=context.memory, estimate=lambda memory: estimate(replace(context, memory=memory)))

    def usage_for_request(self, request: IncomingRequest[object], *, stage: UsageStage = "planning") -> RunnableConfig:
        claim = self._require_active(request).claim
        return {"callbacks": [usage_callback(self._usage, scope=claim.scope, thread_id=claim.thread_id,
                                             request_id=claim.request_id, run_id=None, stage=stage)]}

    def _require_active(self, request: IncomingRequest[object]) -> _ActiveRequest:
        active = self._active.get()
        if active is None or _identity(request) != _identity(active.request):
            raise TurnConflictError()
        self._store.read_for_claim(active.claim, text=active.context.text)
        return active

    def _decide(
        self, claim: TurnClaim, text: str, system_prompt: str, decide: DecisionCall,
    ) -> tuple[RequestDecision, PreparedContext]:
        # 本地会话命令使用显式预算或已加载的预算。只有新会话轮次需要取得模型 profile。
        if self._load_decision_budget is not None:
            self._model_budget = self._load_decision_budget()
        budget = self._model_budget

        def prepare(*, force_shrink: bool = False) -> PreparedContext:
            return self._context.prepare(claim, system_prompt=system_prompt, text=text, model_budget=budget,
                                         estimate=self._estimate, summarize=self._summarize, stage="decision",
                                         force_shrink=force_shrink)

        context = prepare()
        config: RunnableConfig = {"callbacks": [usage_callback(
            self._usage, scope=claim.scope, thread_id=claim.thread_id, request_id=claim.request_id, run_id=None, stage="decision",
        )]}
        try:
            return decide(DecisionInput(text, context), config), context
        except ContextOverflowError:
            smaller = prepare(force_shrink=True)
        size = smaller.diagnostics.estimated_input_tokens
        if size >= context.diagnostics.estimated_input_tokens:
            raise ContextBudgetError(size, smaller.diagnostics.input_budget)
        try:
            return decide(DecisionInput(text, smaller), config), smaller
        except ContextOverflowError:
            raise ContextBudgetError(size, smaller.diagnostics.input_budget) from None

    def _reconcile_prior(self, scope: MemoryScope, thread_id: str | None, request_id: str, lookup: ReceiptLookup) -> None:
        if thread_id is not None:
            for prior in self._store.unsettled(scope, thread_id):
                if prior.request_id != request_id:
                    self._store.reconcile(prior, get_receipt=lookup)

    def _validated_notes(self, scope: MemoryScope, decision: RequestDecision, text: str) -> tuple[PendingNote, ...]:
        if decision.note_candidate is None or not self._notes.auto_memory_enabled:
            return ()
        try:
            return (self._notes.validate(scope, candidate=decision.note_candidate, source_text=text),)
        except InvalidNoteCandidateError:
            _LOG.info("已跳过缺少合格用户出处或超出范围的记忆候选。")
            return ()

    def _retry_prior_notes(self, scope: MemoryScope, thread_id: str) -> None:
        if not self._notes.auto_memory_enabled:
            return
        try:
            prior = self._store.pending_note_claims(scope, thread_id)
        except (sqlite3.Error, OSError):
            _LOG.warning("待写笔记暂时无法读取，稍后可重试。")
            return
        for claim in prior:
            self._finish_notes(claim)

    def _finish_notes(self, claim: TurnClaim) -> None:
        if not self._notes.auto_memory_enabled:
            return
        try:
            pending = self._store.pending_notes(claim)
        except (sqlite3.Error, OSError):
            _LOG.warning("待写笔记暂时无法读取，稍后可重试。")
            return
        for note in pending:
            try:
                with self._store.note_write_guard(claim):
                    status = self._notes.apply(claim.scope, note).status
            except TurnConflictError:
                return
            except InvalidNoteCandidateError:
                status = "conflict"
            except Exception:
                _LOG.warning("自动笔记写入失败，已保留待写意图。")
                continue
            if status in ("applied", "conflict"):
                try:
                    self._store.finish_note(claim, note.note_id, outcome=status)
                except (sqlite3.Error, OSError, TurnConflictError):
                    _LOG.warning("自动笔记结算未确认，稍后可按原候选重试。")


def _identity(request: IncomingRequest[object]) -> tuple:
    return request.principal_id, request.thread_id, request.request_id, request.agent_ref, request.source, request.payload


def _failure_reason(stage: PreDispatchStage, error: BaseException) -> str:
    if isinstance(error, (MissingModelApiKeyError, ModelClientConfigurationError, AgentDecisionError,
                          ContextBudgetError, PlanningError, PlanValidationError)):
        detail = str(error)
    elif isinstance(error, KeyboardInterrupt):
        detail = "用户中断。"
    elif isinstance(error, (sqlite3.Error, OSError)):
        detail = "本地存储或文件访问失败。"
    else:
        detail = "处理时出现内部错误。"
    return f"{stage}失败。{detail}"


def build_receipt_lookup(repository: "SqliteTaskPlanRepository", *, db_path: Path) -> ReceiptLookup:
    from orchestration.app import lookup_execution_receipt

    def lookup(claim: TurnClaim) -> OutgoingResponse | None:
        ref = repository.find_published_ref(claim.scope.principal_id, claim.request_id, claim.agent_ref)
        if ref is None:
            return None
        # 待核对的 Run 可以展示，但不可固化成会话终态并遮住之后的已验收结果。
        return lookup_execution_receipt(principal_id=claim.scope.principal_id, request_id=claim.request_id,
                                        plan_ref=ref, db_path=db_path, settled_only=True)

    return lookup


@contextmanager
def open_memory_cli(*, workspace: Path, data_root: Path, settings_path: Path, task_db_path: Path,
                    orchestration_db_path: Path, clock: Callable[[], datetime],
                    make_model: ModelFactory | None = None, shell_access: ShellAccess = ShellAccess.OFF,
                    retention_days: int | None = 30, progress: Callable[[str], None] | None = None) -> Iterator[MemoryCli]:
    """装配记忆 CLI。会话和 Run 共享 SQLite 连接，模型客户端按阶段初始化。"""
    from langchain_core.messages import HumanMessage, SystemMessage, get_buffer_string
    from langchain_core.messages.utils import count_tokens_approximately
    from langchain_core.utils.function_calling import convert_to_openai_tool

    from agents.decision import build_request_decider, decision_prompt
    from agents.definitions import build_planning_model, load_agents
    from agents.definitions.builder import build_agent
    from agents.entry import build_agent_entry
    from harness.app import configure_harness_entry
    from harness.results import to_outgoing_response
    from orchestration.app import configure_orchestration_entry
    from perception.cli.conversations import ConversationController
    from task_plan.app import configure_task_entry
    from task_plan.planner import PlanningDecision, planning_prompt
    from task_plan.repository import SqliteTaskPlanRepository

    from .approvals import SessionApprovals
    from .checkpoints import execution_checkpoint_key, open_memory_checkpoints
    from .execution import ExecutionMemory
    from .maintenance import MemoryMaintenance
    from .reading import MemoryReader
    from .scope import MemoryPaths
    from .sessions import SessionDirectory

    catalog, routes = load_agents(settings_path)
    if "cli" not in routes:
        raise ValueError(f"配置文件 {settings_path}.routes.cli 缺少 CLI Agent 路由。")
    ref = catalog.require_selectable(routes["cli"])
    definition = catalog.get(ref)
    system_prompt = catalog.get_prompt(definition.prompt_ref).text
    scope = resolve_scope(f"local:{geteuid()}", workspace=workspace)
    paths = MemoryPaths(data_root)
    directory = SessionDirectory(paths.sessions_db, clock=clock)
    reader = MemoryReader(paths=paths)
    notes = NoteStore(reader, clock=clock)
    usage = UsageStore(paths.sessions_db)
    task_repository = SqliteTaskPlanRepository(task_db_path)
    lookup = build_receipt_lookup(task_repository, db_path=orchestration_db_path)

    @cache
    def model(stage: ModelStage) -> BaseChatModel:
        if make_model is not None:
            return make_model(ref, stage)
        return build_planning_model(catalog, settings_path, ref)

    @cache
    def decider():
        return build_request_decider(model("decision"), system_prompt=system_prompt)

    # 本地诊断先用显式上限。进入模型阶段时再合并供应商提供的较小预算。
    default_budget = ModelBudget(configured_limit=8_192)

    @cache
    def budget_for(stage: ModelStage) -> ModelBudget:
        profile = model(stage).profile or {}
        return replace(default_budget, max_input_tokens=profile.get("max_input_tokens"))

    def call_summary(messages, config, output_target):
        limit, _ = budget_for("summary").limits()
        estimated = count_tokens_approximately(messages)
        if estimated + output_target > limit:
            raise ContextBudgetError(estimated + output_target, limit)
        return model("summary").invoke(messages, config=config, max_tokens=output_target).text

    def summarize_conversation(source, config):
        return call_summary(source.model_messages(), config, source.target_tokens)

    def summarize_run(messages, config):
        prompt = [SystemMessage(content="只摘要本次执行历史。保留来源、已核对的事实、进度和未解决事项。"),
                  HumanMessage(content=get_buffer_string(messages, format="xml"))]
        return call_summary(prompt, config, 512)

    decision_schema = convert_to_openai_tool(RequestDecision)
    planning_schema = convert_to_openai_tool(PlanningDecision)

    def estimate_decision(memory):
        prompt = decision_prompt(DecisionInput(memory.text, memory), system_prompt=system_prompt)
        return count_tokens_approximately(prompt.to_messages(), tools=[decision_schema])

    def estimate_planning(context):
        return count_tokens_approximately(planning_prompt(context).to_messages(), tools=[planning_schema])

    with open_memory_checkpoints(paths.sessions_db) as saver:
        store = ConversationStore(directory)
        runtime = MemoryRuntime(store, ContextService(store, reader, usage), notes, usage, workspace=workspace,
                                model_budget=default_budget, estimate=estimate_decision, summarize=summarize_conversation,
                                load_decision_budget=lambda: budget_for("decision"))
        prepared_harness: TaskReceive | None = None
        graph = None
        graph_lock = Lock()

        def prepare_agent(agent_ref: AgentRef) -> None:
            nonlocal prepared_harness, graph
            if agent_ref != ref:
                raise TurnConflictError()
            with graph_lock:
                if prepared_harness is None:
                    # Agent 层构图后，Harness 查询准备好的同版本实例。
                    execution_model = model("execution")
                    budget = budget_for("execution")
                    budget.limits()
                    execution = ExecutionMemory(
                        usage, workspace=workspace, model_budget=budget, summarize=summarize_run,
                        read_context=lambda request: runtime.read_for_request(request, stage="execution"),
                    )
                    graph = build_agent(definition, system_prompt=system_prompt, shell_access=shell_access,
                                        model=execution_model, checkpointer=saver,
                                        memory_middleware=execution.middleware(execution_model), single_agent=True)
                    prepared_harness = configure_harness_entry(get_built_agent={ref: graph}.__getitem__,
                                                               execution_memory=execution)

        def prepare_dispatch(agent_ref: AgentRef) -> None:
            # 编排只在还没有派发记录时进入此回调，准备完成后才会提交派发记录。
            runtime._set_pre_dispatch_stage("派发准备")
            prepare_agent(agent_ref)
            runtime._set_pre_dispatch_stage(None)

        def receive_harness(request: IncomingRequest[object]) -> OutgoingResponse:
            if prepared_harness is None:
                raise RuntimeError("派发前尚未准备 Harness 入口。")
            return prepared_harness(request)

        def recover_run(request: IncomingRequest[object]) -> OutgoingResponse | None:
            order = request.work_order
            config = {"configurable": {"thread_id": execution_checkpoint_key(order.run_id)}}
            saved = saver.get_tuple(config)
            if saved is None:
                return None
            try:
                prepare_agent(order.agent_ref)
            except (MissingModelApiKeyError, ModelClientConfigurationError):
                return None
            # 读取确切检查点，未被图提交的节点结果仍需核对。
            state = graph.get_state(saved.config)
            if state.next or state.interrupts or not state.values:
                return None
            return to_outgoing_response(request_id=request.request_id, plan_ref=order.plan_ref,
                                        run_id=order.run_id, state=state.values,
                                        required_capabilities=order.required_capabilities)

        def make_plan_receiver(repository):
            receive = configure_orchestration_entry(get_task=repository.get_task, get_plan=repository.get_plan,
                                                    db_path=orchestration_db_path, receive_harness=receive_harness,
                                                    prepare_dispatch=prepare_dispatch,
                                                    on_dispatch=(lambda: progress("正在执行计划…")) if progress else None)

            def receive_plan(request: IncomingRequest[object]) -> OutgoingResponse:
                # 从进入编排开始，异常默认要通过持久化回执核对。
                runtime._set_pre_dispatch_stage(None)
                return receive(request)

            return receive_plan

        task_receive = configure_task_entry(
            catalog=catalog, make_model=lambda _: model("planning"), db_path=task_db_path,
            shell_access=shell_access,
            make_plan_receiver=make_plan_receiver, usage_for_request=runtime.usage_for_request,
            prepare_memory=lambda context, force: runtime.prepare_planning_context(
                context, budget=budget_for("planning"), estimate=estimate_planning, force_shrink=force,
            ),
        )

        def submit_task(request: IncomingRequest[object]) -> OutgoingResponse:
            runtime._set_pre_dispatch_stage("任务规划")
            if progress is not None:
                progress("正在生成计划…")
            return task_receive(request)

        def receive_bound(request: IncomingRequest[object]) -> OutgoingResponse:
            if not isinstance(request.payload, CliPayload) or request.agent_ref != ref:
                raise TurnConflictError()
            return runtime.handle_turn(cast(IncomingRequest[CliPayload], request),
                                       decide=lambda value, config: decider().invoke(value, config=config),
                                       submit=submit_task, get_receipt=lookup, system_prompt=system_prompt)

        submit = build_agent_entry(catalog=catalog, routes=routes, submit=receive_bound)
        maintenance = MemoryMaintenance(paths, directory, saver, reader, notes, usage, runtime,
                                        system_prompt=lambda _: system_prompt, retention_days=retention_days)
        approvals = SessionApprovals(store=store, repository=task_repository, run_db=orchestration_db_path,
                                     saver=saver, agent_ref=ref, shell_access=shell_access, prepare=prepare_agent,
                                     resume=receive_harness, recover=recover_run)
        controller = ConversationController(scope, directory, store, resolve_agent_id=lambda: ref.agent_id,
                                            maintenance=maintenance, approvals=approvals)
        yield MemoryCli(submit, controller, clock)

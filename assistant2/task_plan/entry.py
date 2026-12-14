"""把已绑定的请求转成计划引用，并接收显式计划修订。"""

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta, tzinfo
from hashlib import sha256
import json
from typing import cast
from uuid import uuid4

from langchain_core.runnables import Runnable, RunnableLambda

from common.contracts import AgentRef, NeedsInput, PlanRef
from perception.inputs import CliPayload, IncomingRequest

from .contracts import InputRef, PatchSubmission, PlanDraft, ScopeResolver, Task, TaskPlan
from .planner import PlanningContext, PlanningDecision, PlanningError
from .repository import PublishedPlan, SqliteTaskPlanRepository, SubmissionKey
from .validation import PlanValidationError, validate_plan


class InvalidTaskRequestError(ValueError):
    pass


def _has_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_agent_ref(ref: object) -> bool:
    return isinstance(ref, AgentRef) and _has_text(ref.agent_id) and _has_text(ref.version)


def _validate_request(request: IncomingRequest[object]) -> IncomingRequest[CliPayload]:
    if request.source != "cli" or not isinstance(request.payload, CliPayload):
        raise InvalidTaskRequestError("当前任务入口需要 CLI 文本请求。")
    if not _has_text(request.principal_id) or not _has_text(request.request_id) or not _has_text(request.payload.text):
        raise InvalidTaskRequestError("任务请求缺少主体、请求标识或正文。")
    if not _valid_agent_ref(request.agent_ref) or request.planning is not None:
        raise InvalidTaskRequestError("任务请求须绑定 Agent 并等待规划。")
    if not isinstance(request.received_at, datetime) or request.received_at.utcoffset() != timedelta(0):
        raise InvalidTaskRequestError("任务请求须提供 UTC 接收时间。")
    return cast(IncomingRequest[CliPayload], request)


def _fingerprint(fields: dict[str, object]) -> str:
    content = json.dumps(fields, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(content.encode("utf-8")).hexdigest()


def _validated_draft(
    planner: Runnable[PlanningContext, PlanningDecision], context: PlanningContext,
) -> PlanDraft | NeedsInput:
    decision = planner.invoke(context)
    if decision.kind == "needs_input" and decision.question is not None:
        return NeedsInput(decision.question)
    if decision.draft is None:
        raise PlanningError("invalid_output")
    draft = decision.draft

    # CLI 请求只有一个可引用的字段。模型生成的 request 引用统一绑定到原始正文。
    nodes = []
    for node in draft.nodes:
        inputs = tuple(
            InputRef(kind="request", ref="text") if input_ref.kind == "request" else input_ref
            for input_ref in node.inputs
        )
        nodes.append(node.model_copy(update={"inputs": inputs}))

    normalized_nodes = tuple(nodes)
    validate_plan(normalized_nodes, draft.acceptance_criteria, context.scope)
    return draft.model_copy(update={"nodes": normalized_nodes})


def _plan_with_recovery(
    planner: Runnable[PlanningContext, PlanningDecision], context: PlanningContext,
) -> PlanDraft | NeedsInput:
    try:
        return _validated_draft(planner, context)
    except PlanningError as error:
        if error.kind == "unavailable":
            raise
        if error.kind == "invalid_output":
            context = replace(context, validation_feedback="上一次输出未通过结构校验，请按要求重新生成。")
    except PlanValidationError as error:
        context = replace(context, validation_feedback=str(error))

    # 瞬时失败和草案修正共享同一次额外调用，第二次结果仍走完整校验。
    return _validated_draft(planner, context)


def build_task_submit(
    repository: SqliteTaskPlanRepository,
    *,
    planner: Runnable[PlanningContext, PlanningDecision],
    resolve_scope: ScopeResolver,
    timezone: tzinfo | None = None,
) -> Runnable[IncomingRequest[object], IncomingRequest[object]]:
    def submit(incoming: IncomingRequest[object]) -> IncomingRequest[object]:
        request = _validate_request(incoming)
        agent_ref = cast(AgentRef, request.agent_ref)
        key = SubmissionKey(request.principal_id, request.request_id, "create", _fingerprint({
            "source": request.source, "agent_ref": asdict(agent_ref), "text": request.payload.text,
        }))
        # 已有回执直接提供发布时的版本；首次规划失败也不会创建数据库。
        previous = repository.find_submission(key)
        if previous is not None:
            return replace(request, planning=previous.plan.ref)

        context = PlanningContext(
            request, resolve_scope(request.principal_id, agent_ref), request.received_at.astimezone(timezone),
        )
        draft = _plan_with_recovery(planner, context)
        if isinstance(draft, NeedsInput):
            return replace(request, planning=draft)

        ref = PlanRef(uuid4().hex, 1)
        task = Task(
            task_id=ref.task_id, principal_id=request.principal_id, source=request.source,
            request_id=request.request_id, received_at=request.received_at, agent_ref=agent_ref,
            objective=draft.objective, constraints=draft.constraints, current_plan_version=ref.version,
        )
        plan = TaskPlan(ref=ref, nodes=draft.nodes, acceptance_criteria=draft.acceptance_criteria,
                        created_at=datetime.now(UTC))
        published = repository.publish_initial(key, task, plan)
        return replace(request, planning=published.plan.ref)

    return RunnableLambda(submit, name="submit_task")


def build_patch_submit(
    repository: SqliteTaskPlanRepository, *, resolve_scope: ScopeResolver,
) -> Runnable[PatchSubmission, PublishedPlan]:
    def submit(submission: PatchSubmission) -> PublishedPlan:
        if not all(_has_text(value) for value in (
            submission.principal_id, submission.request_id, submission.patch.task_id,
        )):
            raise InvalidTaskRequestError("计划修订缺少主体、请求标识或目标任务。")
        proposer = submission.proposer_agent_ref
        if proposer is not None and not _valid_agent_ref(proposer):
            raise InvalidTaskRequestError("计划修订的提议方缺少有效 Agent 版本。")
        key = SubmissionKey(submission.principal_id, submission.request_id, "patch", _fingerprint({
            "patch": submission.patch.model_dump(mode="json"),
            "proposer": asdict(proposer) if proposer is not None else None,
        }))
        previous = repository.find_submission(key)
        if previous is not None:
            return previous

        task = repository.get_task(submission.principal_id, submission.patch.task_id)
        scope = resolve_scope(task.principal_id, task.agent_ref)
        return repository.publish_patch(key, submission, scope=scope)

    return RunnableLambda(submit, name="submit_plan_patch")

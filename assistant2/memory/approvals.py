"""从当前会话查找暂停的 Run，并将审批结果写回原轮次。"""

from collections.abc import Callable, Iterator
import json
from pathlib import Path

from langgraph.types import Interrupt

from agents.environment import ShellAccess
from common.contracts import AgentRef, OutgoingResponse
from harness.results import ApprovalBatch, approval_batch
from orchestration.approvals import ApprovalDecision, ApprovalRun, consume_batch, load_approval_run
from orchestration.checkpoints import finish_approval, read_approval
from orchestration.contracts import RunResult
from perception.inputs import IncomingRequest
from task_plan.repository import SqliteTaskPlanRepository

from .checkpoints import execution_checkpoint_key
from .scope import MemoryScope
from .turns import ConversationStore, TurnClaim


class SessionApprovals:
    def __init__(self, *, store: ConversationStore, repository: SqliteTaskPlanRepository, run_db: Path,
                 saver, agent_ref: AgentRef, shell_access: ShellAccess,
                 prepare: Callable[[AgentRef], None],
                 resume: Callable[[IncomingRequest[object]], OutgoingResponse],
                 recover: Callable[[IncomingRequest[object]], OutgoingResponse | None]) -> None:
        self._store = store
        self._repository = repository
        self._run_db = run_db
        self._saver = saver
        self._agent_ref = agent_ref
        self._shell_access = shell_access
        self._prepare = prepare
        self._resume = resume
        self._recover = recover

    def list_pending(self, scope: MemoryScope, thread_id: str) -> str:
        lines = []
        for claim, run in self._runs(scope, thread_id):
            batch = self._current_batch(claim, run)
            if batch is None:
                record = read_approval(self._run_db, run.execution_key)
                if record is not None and record.result is None:
                    lines.append(f"Run {run.run_id} 的审批结果待核对。")
                    if reason := self._blocked_reason(claim):
                        lines.append(reason)
                continue
            lines.append(f"Run {run.run_id} · 审批 {batch.approval_id}")
            lines.extend(f"  {index}. {action['name']} {json.dumps(action['args'], ensure_ascii=False)}"
                         for index, action in enumerate(batch.actions, 1))
            if reason := self._blocked_reason(claim):
                lines.append(reason)
        return "\n".join(lines) if lines else "当前会话没有待审批的 Run。"

    def decide(self, scope: MemoryScope, thread_id: str, run_id: str, approval_id: str,
               decision: ApprovalDecision) -> OutgoingResponse:
        for claim, run in self._runs(scope, thread_id):
            if run.run_id == run_id:
                break
        else:
            raise ValueError("当前会话中没有此待审批 Run。")

        if reason := self._blocked_reason(claim):
            raise ValueError(reason)
        batch = self._current_batch(claim, run)
        if batch is None or batch.approval_id != approval_id:
            raise ValueError("审批 ID 已失效或正在核对，请用 /pending 查询。")
        if decision != "cancel":
            # 模型无法初始化时保留待审批。持久占用批次后才允许恢复图执行。
            self._prepare(claim.agent_ref)
        result = consume_batch(self._run_db, run, approval_id, decision, resume=self._resume)
        return self._settle(claim, run, result)

    def _runs(self, scope: MemoryScope, thread_id: str) -> Iterator[tuple[TurnClaim, ApprovalRun]]:
        for claim in self._store.unsettled(scope, thread_id, include_waiting=True):
            ref = self._repository.find_published_ref(scope.principal_id, claim.request_id, claim.agent_ref)
            if ref is None:
                continue
            run = load_approval_run(
                self._run_db, principal_id=scope.principal_id, thread_id=thread_id, request_id=claim.request_id,
                agent_ref=claim.agent_ref, plan_ref=ref,
            )
            if run is None:
                continue
            if run.record and run.record.result and run.record.result.status != "waiting":
                self._settle(claim, run, run.record.result)
                continue
            yield claim, run

    def _current_batch(self, claim: TurnClaim, run: ApprovalRun) -> ApprovalBatch | None:
        saved = self._saver.get_tuple({"configurable": {"thread_id": execution_checkpoint_key(run.run_id)}})
        writes = saved.pending_writes or () if saved is not None else ()
        interrupts = tuple(
            item for _, channel, values in writes if channel == "__interrupt__"
            for item in values if isinstance(item, Interrupt)
        )
        batch = approval_batch(interrupts)
        record = run.record
        if record is None:
            return batch
        if batch is not None and batch.approval_id == record.approval_id:
            return None
        if record.result is None:
            if batch is not None:
                result = RunResult(run.run_id, "waiting", reason="等待下一批工具审批。")
            elif self._blocked_reason(claim) is None and (response := self._recover(run.request)) is not None:
                result = run.verify_result(response)
            else:
                return None
            # 只根据已落盘的后续状态结算，绝不再次提交原审批决定。
            finish_approval(self._run_db, run.execution_key, record.approval_id, result)
            self._settle(claim, run, result)
        return batch

    def _settle(self, claim: TurnClaim, run: ApprovalRun, result: RunResult) -> OutgoingResponse:
        response = OutgoingResponse(claim.request_id, planning=run.request.planning, run_id=run.run_id,
                                    reply=result.output, execution_status=result.status, execution_reason=result.reason)
        if result.status != "waiting":
            self._store.settle_approval(claim, response)
        return response

    def _blocked_reason(self, claim: TurnClaim) -> str | None:
        if claim.agent_ref != self._agent_ref:
            return "当前 Agent 版本与原 Run 绑定不一致，审批保持暂停。"
        if self._shell_access is not ShellAccess.CONFIRM:
            return "当前 Shell 执行模式与原审批不一致，审批保持暂停。"
        return None

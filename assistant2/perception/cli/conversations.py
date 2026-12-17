"""处理 CLI 本地会话命令与当前会话的切换。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING
from uuid import uuid4

from memory.sessions import ConversationNotAccessibleError

from .commands import APPROVAL_COMMANDS, CONVERSATION_COMMANDS, MAINTENANCE_COMMANDS, CommandSpec, find_command, parse_command
from .session import format_outgoing_response

if TYPE_CHECKING:
    from memory.approvals import SessionApprovals
    from memory.maintenance import DeletionPlan, DeletionResult, MemoryMaintenance
    from memory.scope import MemoryScope
    from memory.sessions import SessionDirectory
    from memory.turns import ConversationStore


class ConversationController:
    def __init__(
        self, scope: MemoryScope, directory: SessionDirectory, store: ConversationStore, *,
        resolve_agent_id: Callable[[], str], maintenance: MemoryMaintenance | None = None,
        approvals: SessionApprovals | None = None,
    ) -> None:
        self.scope = scope
        self._directory = directory
        self._store = store
        self._resolve_agent_id = resolve_agent_id
        self._maintenance = maintenance
        self._approvals = approvals
        self._delete_plan: DeletionPlan | None = None
        self._note_plan: DeletionPlan | None = None
        self._current_thread_id: str | None = None
        self._listed_threads: dict[str, str] = {}

    @property
    def commands(self) -> tuple[CommandSpec, ...]:
        maintenance = MAINTENANCE_COMMANDS if self._maintenance is not None else ()
        approvals = APPROVAL_COMMANDS if self._approvals is not None else ()
        return (*CONVERSATION_COMMANDS, *maintenance, *approvals)

    def session_completion_targets(self) -> Iterator[tuple[str, str]]:
        numbers = {thread_id: number for number, thread_id in self._listed_threads.items()}
        for chat in self._directory.list(self.scope):
            if chat.agent_id is not None and chat.agent_id != self._resolve_agent_id():
                continue
            title = _preview(chat.title)
            yield chat.thread_id, title
            if chat.thread_id in numbers:
                yield numbers[chat.thread_id], title

    def note_completion_targets(self, level: str) -> Iterator[tuple[str, str]]:
        if self._maintenance is not None:
            for note in self._maintenance.list_notes(self.scope):
                if note.level == level:
                    yield note.note_id, _preview(note.title)

    def handle(self, text: str) -> str | None:
        parsed = parse_command(text)
        if parsed is None:
            return None
        name, argument = parsed
        command = find_command(name, self.commands)
        return self.handle_command(command, argument) if command is not None else None

    def handle_command(self, command: CommandSpec, argument: str) -> str:
        if command in APPROVAL_COMMANDS:
            return self._handle_approval(command, argument)
        if command in MAINTENANCE_COMMANDS:
            return self._handle_maintenance(command.name, argument)
        if command.name == "/resume":
            if len(argument.split()) != 1:
                raise ValueError(f"用法：{command.usage}")
            return self._resume(argument)
        if command.name == "/rename":
            if not argument:
                raise ValueError(f"用法：{command.usage}")
            chat = self._directory.rename(self.scope, self._selected_thread(), argument)
            return f"已改名为「{chat.title}」"
        if command.name == "/history":
            return self._history(argument)
        if argument:
            raise ValueError(f"{command.name} 不接收参数。")
        if command.name == "/new":
            thread_id = self._new()
            return f"已新建会话 {thread_id}"
        if command.name == "/sessions":
            return self._list_sessions()
        pinned = command.name == "/pin"
        chat = self._directory.set_pinned(self.scope, self._selected_thread(), pinned)
        return f"{'已置顶' if pinned else '已取消置顶'}「{chat.title}」"

    def _handle_approval(self, command: CommandSpec, argument: str) -> str:
        approvals = self._approvals
        if approvals is None:
            raise ValueError("当前入口未配置 Run 审批。")
        if command.name == "/pending":
            if argument:
                raise ValueError(f"用法：{command.usage}")
            return approvals.list_pending(self.scope, self._selected_thread())
        parts = argument.split()
        if len(parts) != 2:
            raise ValueError(f"用法：{command.usage}")
        run_id, approval_id = parts
        response = approvals.decide(self.scope, self._selected_thread(), run_id, approval_id, command.name.removeprefix("/"))
        result = format_outgoing_response(response)
        if response.execution_status == "waiting":
            result += "\n" + approvals.list_pending(self.scope, self._selected_thread())
        return f"Run {run_id}\n{result}"

    def startup(self) -> str | None:
        if self._maintenance is None:
            return None
        result = self._maintenance.prune_due(self.scope)
        return result.reason or ("已清理过期会话。" if result.completed else None)

    def _handle_maintenance(self, command: str, argument: str) -> str:
        maintenance = self._maintenance
        if command == "/delete":
            if argument == "cancel":
                self._delete_plan = None
                return "已取消删除确认。"
            if argument == "confirm":
                if self._delete_plan is None:
                    raise ValueError("请先预览要删除的会话。")
                plan = self._delete_plan
                self._delete_plan = None
                result = maintenance.delete_conversation(self.scope, plan)
                if plan.target in result.completed:
                    if self._current_thread_id == plan.target:
                        self._current_thread_id = None
                    self._listed_threads = {key: thread for key, thread in self._listed_threads.items() if thread != plan.target}
                if result.pending:
                    self._delete_plan = plan
                return _deletion_message(result)
            self._delete_plan = None
            if len(argument.split()) != 1:
                raise ValueError("用法：/delete <会话编号或 ID>")
            plan = maintenance.preview_delete(self.scope, self._resolve_thread(argument))
            if plan.reason:
                return plan.reason
            self._delete_plan = plan
            return (f"将删除会话 {plan.target}「{plan.title}」的记录与用量，清理 {len(plan.items)} 个检查点键。"
                    "输入 /delete confirm 确认，或 /delete cancel 取消。")
        if command == "/memory":
            return self._handle_notes(argument)
        if command == "/remember":
            parts = argument.split(maxsplit=1)
            if len(parts) != 2 or parts[0] not in {"user", "project"}:
                raise ValueError("用法：/remember <user|project> <内容>")
            level, text = parts
            note_id = maintenance.remember(self.scope, level=level, text=text)
            return f"记忆已保存。用 /memory show {level} {note_id} 查看。"
        if argument:
            raise ValueError(f"{command} 不接收参数。")
        thread_id = self._selected_thread()
        if command == "/compact":
            result = maintenance.compact(self.scope, thread_id, operation_id=uuid4().hex)
            return {
                "compacted": "会话压缩完成。", "skipped": "当前会话没有可压缩的旧轮次。",
                "failed": "会话压缩失败，仍可使用上一个检查点。", "stale": "会话状态已变化，请重新压缩。",
            }[result.status]
        snapshot = maintenance.inspect(self.scope, thread_id)
        budget, usage = snapshot.budget, snapshot.usage
        return "\n".join([
            f"当前上下文估算 {budget.estimated_input_tokens} token，输入预算 {budget.input_budget}，整理门槛 {budget.soft_limit}。",
            f"会话实际用量 {usage.total_tokens if usage.total_tokens is not None else '未知'} token，已登记 {usage.call_count} 次模型调用。",
            f"完全缺失用量 {usage.missing_usage_calls} 次，部分缺失 {usage.partial_usage_calls} 次。"
            + (" 存储记录可能不完整。" if usage.storage_incomplete else ""),
            *(f"已加载 {source}" for source in snapshot.sources),
        ])

    def _handle_notes(self, argument: str) -> str:
        maintenance = self._maintenance
        if not argument:
            return "\n".join(f"{note.level} {note.note_id} · {note.title}" for note in maintenance.list_notes(self.scope)) or "没有可查看的自动笔记。"
        arguments = argument.split()
        if arguments == ["forget", "confirm"]:
            if self._note_plan is None:
                raise ValueError("请先预览要删除的笔记。")
            result = maintenance.delete_note(self.scope, self._note_plan)
            if not result.pending:
                self._note_plan = None
            return _deletion_message(result)
        if len(arguments) != 3 or arguments[0] not in {"show", "forget"} or arguments[1] not in {"user", "project"}:
            raise ValueError("用法：/memory [show|forget <user|project> <笔记 ID>]")
        operation, level, note_id = arguments
        if operation == "show":
            note, body = maintenance.read_note(self.scope, level, note_id)
            return f"{note.note_id} v{note.revision}\n{body}"
        self._note_plan = None
        self._note_plan = maintenance.preview_note(self.scope, level, note_id)
        return f"将删除 {level} 笔记 {note_id}。输入 /memory forget confirm 确认。"

    def ensure_current(self) -> str:
        """首条有效业务输入到达时才按需建立会话。"""
        return self._current_thread_id or self._new()

    def _new(self) -> str:
        chat = self._directory.create(self.scope)
        self._delete_plan = None
        self._current_thread_id = chat.thread_id
        return chat.thread_id

    def _selected_thread(self) -> str:
        if self._current_thread_id is None:
            raise ValueError("当前没有会话，请先用 /new 创建或用 /resume 选择。")
        return self._current_thread_id

    def _list_sessions(self) -> str:
        chats = self._directory.list(self.scope)
        # 编号绑定已显示的列表，后台更新排序时也不会静默切到别的会话。
        self._listed_threads = {str(number): chat.thread_id for number, chat in enumerate(chats, 1)}
        if not chats:
            return "当前没有已保存的会话。"
        rows = []
        for number, chat in enumerate(chats, 1):
            current = "→" if chat.thread_id == self._current_thread_id else " "
            pinned = "★" if chat.pinned else " "
            activity = chat.last_activity_at
            last_chat = activity.astimezone().strftime("%Y-%m-%d %H:%M") if activity else "尚未对话"
            rows.append(f"{current} {number:>2} {pinned} {chat.title}  {last_chat}  [{chat.thread_id}]")
        rows.append("输入 /resume <编号> 切换会话，例如 /resume 1。")
        return "\n".join(rows)

    def _resolve_thread(self, target: str) -> str:
        # 会话 ID 为 32 位十六进制 UUID，即便碰巧全是数字也可以直接恢复。
        thread_id = target
        if target.isascii() and target.isdecimal() and len(target) < 32:
            listed_thread = self._listed_threads.get(target)
            if listed_thread is None:
                raise ValueError("会话编号无效，请先用 /sessions 查看列表。")
            thread_id = listed_thread
        return thread_id

    def _owned_chat(self, thread_id: str):
        chat = self._directory.get(self.scope, thread_id)
        if chat.agent_id is not None and chat.agent_id != self._resolve_agent_id():
            raise ConversationNotAccessibleError()
        return chat

    def _history(self, argument: str) -> str:
        if argument and (not argument.isascii() or not argument.isdecimal() or len(argument) > 2):
            raise ValueError("轮数须为 1 到 50 之间的整数。")
        limit = int(argument) if argument else 10
        if not 1 <= limit <= 50:
            raise ValueError("轮数须为 1 到 50 之间的整数。")
        thread_id = self._selected_thread()
        chat = self._owned_chat(thread_id)
        turns = self._store.recent_turns(self.scope, thread_id, limit=limit)
        if not turns:
            return "当前会话没有已保存的聊天记录。"
        lines = [f"「{chat.title}」最近 {len(turns)} 轮"]
        for turn in turns:
            lines.append(f"\n用户\n{turn.text}\n回执\n{_response_text(turn.response)}")
        return "\n".join(lines)

    def _resume(self, target: str) -> str:
        thread_id = self._resolve_thread(target)
        chat = self._owned_chat(thread_id)
        lines = [f"已切换到「{chat.title}」"]
        recent_turns = self._store.recent_turns(self.scope, thread_id, limit=1)
        if recent_turns:
            (recent,) = recent_turns
            lines.append(f"最近输入：{_preview(recent.text)}")
            lines.append(f"最近回执：{_preview(_response_text(recent.response))}")
        if self._current_thread_id != thread_id:
            self._delete_plan = None
        self._current_thread_id = thread_id
        return "\n".join(lines)


def _response_text(response) -> str:
    try:
        return format_outgoing_response(response)
    except ValueError:
        return response.reply or response.execution_reason or "暂无可显示的正文。"


def _preview(text: str) -> str:
    line = " ".join("".join(char if char.isprintable() else " " for char in text).split())
    return f"{line[:120]}…" if len(line) > 120 else line


def _deletion_message(result: DeletionResult) -> str:
    if result.pending:
        return f"{result.reason or '部分清理未完成。'} 已完成 {len(result.completed)} 项。待处理 {'、'.join(result.pending)}。"
    return result.reason or "清理完成。"

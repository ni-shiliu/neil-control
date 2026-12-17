"""声明本地命令并生成命令帮助。"""

from dataclasses import dataclass
from difflib import get_close_matches
import re


@dataclass(frozen=True)
class CommandSpec:
    name: str
    description: str
    parameters: str = ""
    aliases: tuple[str, ...] = ()

    @property
    def usage(self) -> str:
        return f"{self.name} {self.parameters}" if self.parameters else self.name


TERMINAL_COMMANDS = (
    CommandSpec("/help", "查看命令列表或指定命令的用法", "[命令]"),
    CommandSpec("/paste", "开始输入多行正文"),
    CommandSpec("/send", "发送当前多行正文"),
    CommandSpec("/exit", "退出 CLI", aliases=("/quit",)),
)
CONVERSATION_COMMANDS = (
    CommandSpec("/new", "创建并切换到新会话", aliases=("/clear",)),
    CommandSpec("/sessions", "列出当前项目的会话"),
    CommandSpec("/history", "按顺序查看当前会话的逐轮原文和回执", "[轮数]"),
    CommandSpec("/resume", "切换到已有会话", "<会话编号或 ID>"),
    CommandSpec("/rename", "修改当前会话的标题", "<标题>"),
    CommandSpec("/pin", "置顶当前会话"),
    CommandSpec("/unpin", "取消置顶当前会话"),
)
MAINTENANCE_COMMANDS = (
    CommandSpec("/context", "查看当前会话的上下文和模型用量"),
    CommandSpec("/compact", "压缩当前会话中符合条件的旧轮次"),
    CommandSpec("/memory", "查看或管理自动记忆笔记", "[show|forget <user|project> <笔记 ID> | forget confirm]"),
    CommandSpec("/remember", "将正文保存到用户或项目记忆", "<user|project> <内容>"),
    CommandSpec("/delete", "预览、确认或取消删除会话", "<会话编号或 ID | confirm | cancel>"),
)
APPROVAL_COMMANDS = (
    CommandSpec("/pending", "查看当前会话中等待审批的工具调用"),
    CommandSpec("/approve", "批准原 Run 的一批工具调用", "<Run ID> <审批 ID>"),
    CommandSpec("/reject", "拒绝原 Run 的一批工具调用", "<Run ID> <审批 ID>"),
    CommandSpec("/cancel", "取消停在审批点的原 Run", "<Run ID> <审批 ID>"),
)

_COMMAND_NAME = re.compile(r"/[A-Za-z][A-Za-z0-9_-]*")


def is_command_prefix(text: str) -> bool:
    return text == "/" or _COMMAND_NAME.fullmatch(text) is not None


def parse_command(text: str) -> tuple[str, str] | None:
    words = text.strip().split(maxsplit=1)
    # 只识别完整的命令词，目录路径与对话里的斜杠原样交给感知适配器。
    if not words or not _COMMAND_NAME.fullmatch(words[0]):
        return None
    return words[0], words[1] if len(words) == 2 else ""


def find_command(name: str, commands: tuple[CommandSpec, ...]) -> CommandSpec | None:
    return next((command for command in commands if name == command.name or name in command.aliases), None)


def unknown_command(name: str, commands: tuple[CommandSpec, ...]) -> str:
    names = [spelling for command in commands for spelling in (command.name, *command.aliases)]
    matches = get_close_matches(name, names, n=1)
    hint = f"你是不是想输入 {matches[0]}？" if matches else "输入 /help 查看可用命令。"
    return f"未知命令 {name}。{hint}"


def format_help(argument: str, commands: tuple[CommandSpec, ...]) -> str:
    if not argument:
        return "\n".join(["可用命令", *(_help_line(command) for command in commands)])
    if len(argument.split()) != 1:
        raise ValueError("用法：/help [命令]")
    name = "/" + argument.removeprefix("/")
    command = find_command(name, commands)
    if command is None:
        raise ValueError(unknown_command(name, commands))
    return f"用法：{_help_line(command)}"


def _help_line(command: CommandSpec) -> str:
    alias = f"（别名 {'、'.join(command.aliases)}）" if command.aliases else ""
    return f"{command.usage}{alias}  {command.description}"

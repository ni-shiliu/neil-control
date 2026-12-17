"""为交互终端提供本地命令候选与输入编辑。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from typing import TYPE_CHECKING

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import CompleteEvent, Completer, Completion, DummyCompleter
from prompt_toolkit.document import Document
from prompt_toolkit.filters import has_completions
from prompt_toolkit.key_binding import KeyBindings

from .commands import CommandSpec, find_command, is_command_prefix

if TYPE_CHECKING:
    from .conversations import ConversationController


class CommandCompleter(Completer):
    def __init__(
        self, commands: tuple[CommandSpec, ...], conversations: ConversationController | None = None,
    ) -> None:
        self._commands = commands
        self._conversations = conversations

    def get_completions(self, document: Document, complete_event: CompleteEvent) -> Iterator[Completion]:
        if document.text_after_cursor or "\n" in document.text:
            return
        text = document.text_before_cursor.lstrip()
        words = text.split()
        if not words or not is_command_prefix(words[0]):
            return
        # 末尾空格开始新的参数，退格回到命令名时重新列出匹配项。
        if text[-1].isspace():
            words.append("")
        *prefix, word = words
        fragment = word.casefold()
        match_title = False
        if not prefix:
            candidates = self._command_targets()
        else:
            command = find_command(prefix[0], self._commands)
            if command is None:
                return
            candidates = self._argument_targets(command.name, prefix[1:])
            if command.name == "/help":
                fragment = fragment.removeprefix("/")
            match_title = command.name in {"/resume", "/delete"} or (
                command.name == "/memory" and len(prefix) == 3
            )
        try:
            for value, description in candidates:
                spelling = value.removeprefix("/") if prefix and prefix[0] == "/help" else value
                if spelling.casefold().startswith(fragment) or (
                    match_title and description.casefold().startswith(fragment)
                ):
                    yield Completion(value, start_position=-len(word), display_meta=description)
        except (OSError, ValueError, sqlite3.Error):
            # 目录读取异常时仍可继续编辑和提交，命令执行入口负责报告错误。
            return

    def _command_targets(self) -> Iterator[tuple[str, str]]:
        for command in self._commands:
            for name in (command.name, *command.aliases):
                yield name, command.description

    def _argument_targets(self, name: str, preceding_args: list[str]) -> Iterator[tuple[str, str]]:
        if name == "/help" and not preceding_args:
            yield from self._command_targets()
        elif name in {"/resume", "/delete"} and not preceding_args and self._conversations is not None:
            yield from self._conversations.session_completion_targets()
        elif name == "/memory":
            match preceding_args:
                case []:
                    yield "show", "查看笔记正文"
                    yield "forget", "预览删除笔记"
                case ["show" | "forget"]:
                    yield "user", "用户笔记"
                    yield "project", "项目笔记"
                case ["show" | "forget", "user" | "project" as level] if self._conversations is not None:
                    yield from self._conversations.note_completion_targets(level)


def create_terminal_prompt(
    commands: tuple[CommandSpec, ...], conversations: ConversationController | None,
):
    bindings = KeyBindings()

    @bindings.add("tab")
    def complete_or_select(event):
        # 让 Tab 在输入缓冲区内选择候选，提交仍由回车处理。
        buffer = event.current_buffer
        if buffer.complete_state is None:
            buffer.start_completion(select_first=True)
        elif not event.is_repeat and buffer.complete_state.current_completion is not None:
            buffer.apply_completion(buffer.complete_state.current_completion)
        else:
            buffer.complete_next()

    @bindings.add("escape", filter=has_completions)
    def cancel_completion(event):
        event.current_buffer.cancel_completion()

    completer = CommandCompleter(commands, conversations)
    session = PromptSession(completer=completer, key_bindings=bindings)

    def prompt(message: str, *, complete: bool = True) -> str:
        return session.prompt(message, completer=completer if complete else DummyCompleter())

    return prompt

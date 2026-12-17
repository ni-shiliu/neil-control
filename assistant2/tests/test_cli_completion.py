import errno
import fcntl
import os
import pty
import select
import sqlite3
import struct
import subprocess
import sys
import termios
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import pytest
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document

from memory.scope import MemoryPaths, resolve_scope
from memory.sessions import SessionDirectory
from memory.turns import ConversationStore
from perception.cli.commands import TERMINAL_COMMANDS
from perception.cli.conversations import ConversationController
from perception.cli.terminal import CommandCompleter


def _candidates(completer, text):
    return {
        item.text: item.display_meta_text
        for item in completer.get_completions(Document(text), CompleteEvent(text_inserted=True))
    }


def test_command_and_argument_candidates_follow_available_commands():
    terminal = CommandCompleter(TERMINAL_COMMANDS)
    assert _candidates(terminal, "") == {}
    assert _candidates(terminal, "/re") == {}
    assert _candidates(terminal, "/help qu") == {"/quit": "退出 CLI"}
    assert _candidates(terminal, "/Users/me/file") == {}
    assert _candidates(terminal, "请查看 /re") == {}
    assert _candidates(terminal, "1") == {}


def test_session_and_note_candidates_are_scoped_to_existing_records(tmp_path):
    scope = resolve_scope("user-a", workspace=tmp_path / "project")
    other_project = resolve_scope("user-a", workspace=tmp_path / "other-project")
    other_user = resolve_scope("user-b", workspace=tmp_path / "project")
    paths = MemoryPaths(tmp_path / "app")
    directory = SessionDirectory(paths.sessions_db, clock=lambda: datetime(2026, 12, 16, tzinfo=UTC))
    first = directory.create(scope).thread_id
    directory.rename(scope, first, "周报材料")
    directory.set_pinned(scope, first, True)
    second = directory.create(scope).thread_id
    directory.rename(scope, second, "另一个 Agent 的会话")
    directory.bind_agent(scope, second, "another-agent")
    directory.create(other_project)
    directory.create(other_user)

    def list_notes(request_scope):
        assert request_scope == scope
        return (
            SimpleNamespace(level="project", note_id="weekly", title="周报格式"),
            SimpleNamespace(level="user", note_id="style", title="写作偏好"),
        )

    controller = ConversationController(
        scope, directory, ConversationStore(directory), resolve_agent_id=lambda: "agent",
        maintenance=SimpleNamespace(list_notes=list_notes),
    )
    completer = CommandCompleter((*TERMINAL_COMMANDS, *controller.commands), controller)
    assert set(_candidates(completer, "/re")) == {"/resume", "/rename", "/remember"}
    assert _candidates(completer, "/resume ") == {first: "周报材料"}
    assert _candidates(completer, "/resume 周") == {first: "周报材料"}
    assert _candidates(completer, "/delete ") == {first: "周报材料"}
    assert _candidates(completer, "/help /mem") == {"/memory": "查看或管理自动记忆笔记"}
    assert set(_candidates(completer, "/memory ")) == {"show", "forget"}
    assert set(_candidates(completer, "/memory forget ")) == {"user", "project"}
    assert _candidates(completer, "/memory show user ") == {"style": "写作偏好"}
    assert _candidates(completer, "/memory forget project 周") == {"weekly": "周报格式"}
    with pytest.raises(ValueError, match="先用 /sessions"):
        controller.handle("/resume 1")

    controller.handle("/sessions")
    directory.set_pinned(scope, first, False)
    directory.set_pinned(scope, second, True)
    assert _candidates(completer, "/resume ") == {first: "周报材料", "1": "周报材料"}
    assert controller.handle("/resume 1") == "已切换到「周报材料」"


class Terminal:
    def __init__(self, master):
        self.master = master
        self.output = b""
        self.transcript = b""

    def send(self, keys):
        os.write(self.master, keys)

    def expect(self, text):
        deadline = monotonic() + 15
        pattern = text.encode() if isinstance(text, str) else text
        while pattern not in self.output:
            timeout = max(0, deadline - monotonic())
            if not select.select([self.master], [], [], timeout)[0]:
                pytest.fail(f"终端没有显示 {text!r}，输出为 {self.output!r}")
            try:
                data = os.read(self.master, 65536)
                self.output += data
                self.transcript += data
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                pytest.fail(f"终端提前退出，等待 {text!r}，输出为 {self.output!r}")
        self.output = self.output.split(pattern, maxsplit=1)[1]


@pytest.fixture
def cli_terminal(tmp_path):
    with open_cli_terminal(tmp_path) as result:
        yield result


@contextmanager
def open_cli_terminal(tmp_path, *args, **overrides):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
    env = {
        **os.environ,
        "UV_PROJECT_ENVIRONMENT": sys.prefix,
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
        "ASSISTANT2_MEMORY_DATA_ROOT": str(tmp_path / "app"),
        "TASK_PLAN_DB_PATH": str(tmp_path / "plans.sqlite3"),
        "ORCHESTRATION_DB_PATH": str(tmp_path / "runs.sqlite3"),
        "MODEL_API_KEY": "",
        "SHELL_ACCESS": "off",
        "PYTHON_DOTENV_DISABLED": "1",
        "PROMPT_TOOLKIT_NO_CPR": "1",
        "TERM": "xterm-256color",
    }
    env.pop("PYTHONPATH", None)
    env.update(overrides)
    try:
        with subprocess.Popen(
            ["uv", "run", "--offline", "--locked", "--no-sync", "--python", sys.executable, *(args or ("main.py",))],
            cwd=Path(__file__).resolve().parents[1],
            env=env, stdin=slave, stdout=slave, stderr=slave,
        ) as process:
            os.close(slave)
            slave = None
            terminal = Terminal(master)
            try:
                terminal.expect("输入 /help 查看命令。")
                yield terminal, process
            finally:
                if process.poll() is None:
                    process.kill()
    finally:
        if slave is not None:
            os.close(slave)
        os.close(master)


def test_tty_completes_commands_without_executing_until_enter(cli_terminal, tmp_path):
    terminal, process = cli_terminal
    terminal.send(b"/re")
    terminal.expect("/resume")
    terminal.expect("/rename")
    terminal.send(b"\t")
    terminal.expect(b"\x1b[0msume\x1b[0m")
    terminal.send(b"\t")
    terminal.expect(b"\x1b[0;7m /rename ")
    terminal.send(b"\x1b")
    terminal.expect(b"\x1b[K")

    db = tmp_path / "app" / "memory" / "sessions-text.sqlite3"
    with closing(sqlite3.connect(db)) as conn:
        before = conn.serialize()
        terminal.send(b"\x7f\x7fne")
        terminal.expect("创建并切换到新会话")
        terminal.send(b"\t")
        terminal.expect(b"\x1b[0mw\x1b[0m")
        assert conn.serialize() == before
        assert not (tmp_path / "plans.sqlite3").exists()
        assert not (tmp_path / "runs.sqlite3").exists()

        terminal.send(b"\r")
        terminal.expect("已新建会话")
        assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone() == (1,)
        assert conn.execute("SELECT COUNT(*) FROM turns").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM model_usage").fetchone() == (0,)
        (thread_id,) = conn.execute("SELECT thread_id FROM conversations").fetchone()

    terminal.expect(b"\x1b[?2004h")
    terminal.send("/rename 周报会话\r".encode())
    terminal.expect("已改名为「周报会话」")
    terminal.expect(b"\x1b[?2004h")
    terminal.send("/resume 周".encode())
    terminal.expect(thread_id)
    terminal.send(b"\x1b[B")
    terminal.expect(f"\x1b[0m{thread_id}\x1b[0m")
    terminal.send(b"\t")
    terminal.expect(b"\x1b[K")
    terminal.send(b"\r")
    terminal.expect("已切换到「周报会话」")

    terminal.expect(b"\x1b[?2004h")
    terminal.send(b"\x04")
    assert process.wait(timeout=10) == 0


def test_tty_ctrl_c_exits_with_interrupt_status(cli_terminal):
    terminal, process = cli_terminal
    terminal.expect(b"\x1b[?2004h")
    terminal.send("请查看 /Users/me/file\r".encode())
    terminal.expect("提交失败：")
    terminal.expect("未配置模型密钥")
    terminal.expect(b"\x1b[?2004h")
    terminal.send(b"\x03")
    assert process.wait(timeout=10) == 130


def test_tty_bracketed_paste_submits_one_original_only_after_enter(cli_terminal, tmp_path):
    terminal, process = cli_terminal
    terminal.expect(b"\x1b[?2004h")
    text = "/resume 1\n第二行材料 📝\n第三行保留空格  "
    terminal.send(b"\x1b[200~" + text.encode() + b"\x1b[201~")
    terminal.expect("第三行保留空格")
    db = tmp_path / "app" / "memory" / "sessions-text.sqlite3"
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM turns").fetchone() == (0,)
        terminal.send(b"\r")
        terminal.expect("未配置模型密钥")
        assert conn.execute("SELECT user_text FROM turns").fetchall() == [(text,)]
    terminal.expect(b"\x1b[?2004h")
    terminal.send(b"\x04")
    assert process.wait(timeout=10) == 0

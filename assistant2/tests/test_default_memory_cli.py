import json
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from io import StringIO
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from langchain_openai import ChatOpenAI

from agents.decision import RequestDecision
from agents.environment import ShellAccess
from agents.model_config import MissingModelApiKeyError
from common.contracts import AgentRef, NeedsInput, OutgoingResponse, PlanRef
from fake_model import FakeModel
from memory.checkpoints import open_memory_checkpoints
from memory.runtime import open_memory_cli
from memory.scope import MemoryPaths, resolve_scope
from memory.sessions import SessionDirectory
from memory.turns import ConversationStore
from orchestration.app import lookup_execution_receipt
from perception.inputs import CliPayload, IncomingRequest
from task_plan.contracts import PatchSubmission, PlanningScope
from task_plan.repository import SqliteTaskPlanRepository, SubmissionKey
from test_memory_integration import NOW, _clock, _draft, _paths_scope, _seed


def _uv_run(tmp_path, *args, stdin=None, **overrides):
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PYTHONNOUSERSITE"] = "1"
    env["UV_CACHE_DIR"] = str(tmp_path / "uv-cache")
    env["UV_PROJECT_ENVIRONMENT"] = sys.prefix
    env.update(overrides)

    # 复用测试所用的 uv 环境，隔离外部导入路径且避免在测试中重新装包。
    return subprocess.run(
        [
            "uv",
            "run",
            "--offline",
            "--locked",
            "--no-sync",
            "--python",
            sys.executable,
            *args,
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_default_cli_runtime_imports_sqlite_checkpointer(tmp_path):
    result = _uv_run(tmp_path, "python", "-c", "from langgraph.checkpoint.sqlite import SqliteSaver")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("exit_command", ["/exit", "/quit"])
def test_help_exit_and_unknown_commands_are_local(tmp_path, exit_command):
    root = tmp_path / "data"
    task_db = tmp_path / "plans.sqlite3"
    run_db = tmp_path / "runs.sqlite3"
    result = _uv_run(
        tmp_path, "main.py", stdin=f"/help\n/help resume\n/resum\n\n{exit_command}\n/new\n",
        ASSISTANT2_MEMORY_DATA_ROOT=str(root), TASK_PLAN_DB_PATH=str(task_db), ORCHESTRATION_DB_PATH=str(run_db),
        MODEL_API_KEY="", PYTHON_DOTENV_DISABLED="1", SHELL_ACCESS="off",
    )

    assert result.returncode == 0, result.stderr
    assert "可用命令" in result.stdout and "用法：/resume <会话编号或 ID>" in result.stdout
    assert "/exit（别名 /quit）" in result.stdout and "/context" in result.stdout
    assert "未知命令 /resum" in result.stderr and "你是不是想输入 /resume" in result.stderr
    assert "模型密钥" not in result.stderr and "输入不能为空" not in result.stderr
    assert "已新建会话" not in result.stdout
    paths = MemoryPaths(root)
    with closing(sqlite3.connect(paths.sessions_db)) as conn:
        for table in ("conversations", "turns", "model_usage"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
    assert not task_db.exists() and not run_db.exists()


def test_uv_main_creates_and_reopens_session_without_model_key(tmp_path):
    root = tmp_path / "app-data"
    task_db = tmp_path / "plans.sqlite3"
    runs_db = tmp_path / "runs.sqlite3"
    settings = {
        "ASSISTANT2_MEMORY_DATA_ROOT": str(root),
        "TASK_PLAN_DB_PATH": str(task_db),
        "ORCHESTRATION_DB_PATH": str(runs_db),
        "MODEL_API_KEY": "",
        "PYTHON_DOTENV_DISABLED": "1",
        "SHELL_ACCESS": "off",
    }
    first = _uv_run(tmp_path, "main.py", stdin="/new\n/rename 无密钥会话\n/sessions\n", **settings)
    assert first.returncode == 0 and not first.stderr
    assert "感知层 CLI 已启动" in first.stdout and "已新建会话" in first.stdout
    thread_id = first.stdout.split("已新建会话 ", 1)[1].splitlines()[0]
    assert "无密钥会话" in first.stdout and thread_id

    second = _uv_run(tmp_path, "main.py", stdin="/sessions\n/resume 1\n/context\n", **settings)
    assert second.returncode == 0 and not second.stderr
    assert thread_id in second.stdout and "已切换到「无密钥会话」" in second.stdout
    assert "已登记 0 次模型调用" in second.stdout
    assert (root / "memory" / "sessions-text.sqlite3").is_file()
    assert not task_db.exists() and not runs_db.exists()


def test_uv_main_keeps_original_text_and_failure_reason_without_model_key(tmp_path):
    root = tmp_path / "app-data"
    plan_db = tmp_path / "plans.sqlite3"
    run_db = tmp_path / "runs.sqlite3"
    settings = {
        "ASSISTANT2_MEMORY_DATA_ROOT": str(root), "TASK_PLAN_DB_PATH": str(plan_db),
        "ORCHESTRATION_DB_PATH": str(run_db), "MODEL_API_KEY": "",
        "PYTHON_DOTENV_DISABLED": "1", "SHELL_ACCESS": "off",
    }
    text = "  请保留这条原文  "
    first = _uv_run(tmp_path, "main.py", stdin=f"{text}\n/sessions\n", **settings)
    assert first.returncode == 0
    assert "未配置模型密钥" in first.stderr

    with closing(sqlite3.connect(MemoryPaths(root).sessions_db)) as conn:
        (thread_id, original, state, status, reason, owner, lease, run_id), = conn.execute(
            "SELECT thread_id, user_text, state, execution_status, execution_reason, "
            "owner_token, lease_until, run_id FROM turns"
        )
        assert (original, state, status, owner, lease, run_id) == (text, "complete", "failed", None, None, None)
        assert "意图判断" in reason and "未配置模型密钥" in reason
        assert conn.execute("SELECT COUNT(*) FROM model_usage").fetchone() == (0,)

    assert "请保留这条原文" in first.stdout and thread_id in first.stdout
    second = _uv_run(tmp_path, "main.py", stdin=f"/resume {thread_id}\n/delete {thread_id}\n", **settings)
    assert second.returncode == 0 and not second.stderr
    assert "最近输入：请保留这条原文" in second.stdout
    assert "最近回执：" in second.stdout and reason in second.stdout
    assert f"将删除会话 {thread_id}" in second.stdout
    assert not plan_db.exists() and not run_db.exists()


def test_redirected_paste_remember_and_history_without_key(tmp_path):
    root = tmp_path / "app"
    settings = {
        "ASSISTANT2_MEMORY_DATA_ROOT": str(root), "TASK_PLAN_DB_PATH": str(tmp_path / "plans.sqlite3"),
        "ORCHESTRATION_DB_PATH": str(tmp_path / "runs.sqlite3"), "MODEL_API_KEY": "",
        "PYTHON_DOTENV_DISABLED": "1", "SHELL_ACCESS": "off",
    }
    text = "/resume 1\n第二行 📝\n第三行  "
    result = _uv_run(
        tmp_path, "main.py",
        stdin=f"/paste\n应当取消的文字\n/cancel\n/paste\n{text}\n/send\n/history\n"
              "/remember project 周报先写风险\n/sessions\n",
        **settings,
    )
    assert result.returncode == 0 and "已取消多行输入" in result.stdout
    assert text in result.stdout and "正在生成计划" not in result.stdout
    (note_id,) = re.findall(r"/memory show project (manual-[0-9a-f]+)", result.stdout)
    reopened = _uv_run(tmp_path, "main.py", stdin=f"/new\n/memory show project {note_id}\n", **settings)
    assert reopened.returncode == 0 and not reopened.stderr and "周报先写风险" in reopened.stdout
    with closing(sqlite3.connect(MemoryPaths(root).sessions_db)) as conn:
        assert conn.execute("SELECT user_text FROM turns").fetchall() == [(text,)]
        assert conn.execute("SELECT count(*) FROM model_usage").fetchone() == (0,)


def test_tty_shows_business_stages_before_result(tmp_path):
    from test_cli_completion import open_cli_terminal
    from test_memory_integration import WEEKLY_TEXT

    locations = _seed(tmp_path)
    worker = Path(__file__).with_name("test_memory_integration.py")
    with open_cli_terminal(tmp_path, str(worker), str(tmp_path), "progress",
                           PYTHONPATH=str(worker.resolve().parents[1])) as (terminal, process):
        terminal.expect(b"\x1b[?2004h")
        terminal.send(b"hi\r")
        terminal.expect("你好！有什么可以帮你？")
        assert "正在生成计划".encode() not in terminal.transcript
        assert "正在执行计划".encode() not in terminal.transcript
        terminal.expect(b"\x1b[?2004h")
        terminal.send(WEEKLY_TEXT.encode() + b"\r")
        terminal.expect("正在生成计划…")
        assert not locations["task_db_path"].exists()
        (tmp_path / "release-planning").touch()
        terminal.expect("正在执行计划…")
        assert locations["orchestration_db_path"].is_file()
        (tmp_path / "release-execution").touch()
        terminal.expect("隔离周报执行完成")
        terminal.expect(b"\x1b[?2004h")
        terminal.send(b"\x04")
        assert process.wait(timeout=10) == 0
    with closing(sqlite3.connect(locations["orchestration_db_path"])) as conn:
        assert conn.execute("SELECT count(*) FROM orchestration_executions").fetchone() == (1,)


def _terminal_command(terminal, command, expected):
    terminal.expect(b"\x1b[?2004h")
    terminal.send(command.encode() + b"\r")
    terminal.expect(expected)


def test_human_terminal_sessions_memory_and_delete_guard(tmp_path):
    from test_cli_completion import open_cli_terminal

    db = MemoryPaths(tmp_path / "app").sessions_db
    text = "/resume 1\n周报核对材料 📝\n最后一行  "
    with open_cli_terminal(tmp_path) as (terminal, process):
        _terminal_command(terminal, "/help", "可用命令")
        _terminal_command(terminal, "/new", "已新建会话")
        _terminal_command(terminal, "/rename 审阅 A", "已改名为「审阅 A」")
        _terminal_command(terminal, "/pin", "已置顶")
        _terminal_command(terminal, "/remember project 周报总是先写风险", "记忆已保存")
        terminal.expect(b"\x1b[?2004h")
        terminal.send(b"\x1b[200~" + text.encode() + b"\x1b[201~\r")
        terminal.expect("未配置模型密钥")
        _terminal_command(terminal, "/new", "已新建会话")
        _terminal_command(terminal, "/rename 审阅 B", "已改名为「审阅 B」")
        _terminal_command(terminal, "/sessions", "输入 /resume <编号>")
        terminal.expect(b"\x1b[?2004h")
        terminal.send(b"/res")
        terminal.expect("切换到已有会话")
        terminal.send(b"\t")
        terminal.expect(b"\x1b[0mume\x1b[0m")
        terminal.send(b" 1\r")
        terminal.expect("已切换到「审阅 A」")
        _terminal_command(terminal, "/history", "周报核对材料 📝")
        _terminal_command(terminal, "/delete 1", "输入 /delete confirm")
        _terminal_command(terminal, "/resume 2", "已切换到「审阅 B」")
        _terminal_command(terminal, "/delete confirm", "请先预览要删除的会话")
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            assert conn.execute("SELECT title FROM conversations ORDER BY title").fetchall() == [("审阅 A",), ("审阅 B",)]
            assert conn.execute("SELECT user_text FROM turns").fetchall() == [(text,)]
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        terminal.expect(b"\x1b[?2004h")
        terminal.send(b"\x04")
        assert process.wait(timeout=10) == 0

    (note,) = (tmp_path / "app").glob("**/manual-*.md")
    with open_cli_terminal(tmp_path) as (terminal, process):
        _terminal_command(terminal, "/sessions", "输入 /resume <编号>")
        _terminal_command(terminal, "/resume 1", "已切换到「审阅 A」")
        _terminal_command(terminal, f"/memory show project {note.stem}", "周报总是先写风险")
        _terminal_command(terminal, "/history 1", "最后一行")
        terminal.expect(b"\x1b[?2004h")
        terminal.send(b"\x04")
        assert process.wait(timeout=10) == 0
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM model_usage").fetchone() == (0,)
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_human_terminal_approval_after_restart(tmp_path):
    from test_cli_completion import open_cli_terminal
    from test_memory_integration import WEEKLY_TEXT

    locations = _seed(tmp_path)
    worker = Path(__file__).with_name("test_memory_integration.py")
    options = dict(PYTHONPATH=str(worker.resolve().parents[1]))
    with open_cli_terminal(tmp_path, str(worker), str(tmp_path), "approval-pause", **options) as (terminal, process):
        _terminal_command(terminal, WEEKLY_TEXT, "等待审批工具调用")
        _terminal_command(terminal, "/pending", "echo RESTART")
        run_id, approval_id = re.search(r"Run ([0-9a-f]+) · 审批 ([0-9a-f]+)", terminal.transcript.decode()).groups()
        terminal.expect(b"\x1b[?2004h")
        terminal.send(b"\x04")
        assert process.wait(timeout=10) == 0

    paths, scope = _paths_scope(locations)
    (chat,) = SessionDirectory(paths.sessions_db, clock=_clock).list(scope)
    with open_cli_terminal(tmp_path, str(worker), str(tmp_path), "approval-resume", **options) as (terminal, process):
        _terminal_command(terminal, f"/resume {chat.thread_id}", "已切换到")
        _terminal_command(terminal, f"/approve {run_id} {approval_id}", "已续跑原 Run")
        _terminal_command(terminal, "/pending", "没有待审批")
        terminal.expect(b"\x1b[?2004h")
        terminal.send(b"\x04")
        assert process.wait(timeout=10) == 0
    with closing(sqlite3.connect(locations["orchestration_db_path"])) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM orchestration_executions").fetchone() == (1,)


def test_open_cli_can_list_and_resume_without_building_model(tmp_path, monkeypatch, capsys):
    locations = _seed(tmp_path)

    def unexpected_model(*_):
        pytest.fail("会话管理命令不能构建模型")

    monkeypatch.setattr(sys, "stdin", StringIO("/sessions\n/new\n/sessions\n/resume 1\n/context\n/compact\n"))
    with open_memory_cli(**locations, clock=_clock, make_model=unexpected_model) as cli:
        cli.run()

    output = capsys.readouterr()
    assert "已新建会话" in output.out and "已切换到" in output.out
    assert "输入预算 8192" in output.out and "已登记 0 次模型调用" in output.out
    assert "当前会话没有可压缩的旧轮次" in output.out and not output.err
    assert not locations["task_db_path"].exists()
    assert not locations["orchestration_db_path"].exists()


def test_model_key_is_first_required_when_submitting_text(tmp_path, monkeypatch, capsys):
    locations = _seed(tmp_path)
    monkeypatch.setattr("agents.environment.ENV_FILE", tmp_path / ".env")
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    monkeypatch.setattr(sys, "stdin", StringIO("\n/new\n/context\n你好\n"))

    with open_memory_cli(**locations, clock=_clock) as cli:
        cli.run()

    output = capsys.readouterr()
    assert "已新建会话" in output.out and "输入预算 8192" in output.out
    assert output.err.count("未配置模型密钥") == 1
    assert not locations["task_db_path"].exists()


def test_disabled_retention_keeps_old_session_and_allows_manual_maintenance(tmp_path, monkeypatch, capsys):
    locations = _seed(tmp_path)
    paths, scope = _paths_scope(locations)
    old = SessionDirectory(paths.sessions_db, clock=lambda: NOW - timedelta(days=31)).create(scope)
    monkeypatch.setattr(sys, "stdin", StringIO(f"/resume {old.thread_id}\n/delete {old.thread_id}\n"))

    with open_memory_cli(**locations, clock=_clock, retention_days=None) as cli:
        cli.run()

    output = capsys.readouterr()
    assert "已切换到" in output.out and "输入 /delete confirm 确认" in output.out
    assert not output.err


class _RoutingModel(FakeModel):
    model_name: str | None = None

    def with_structured_output(self, schema, *, method):
        def decide(prompt):
            if schema is RequestDecision:
                result = {"kind": "reply", "reply": "你好"} if prompt.messages[-1].text == "你好" else {"kind": "plan"}
            else:
                result = ({"kind": "needs_input", "question": "请提供记录"}
                          if prompt.messages[-1].text == "资料不足" else _draft())
            return schema.model_validate(result)

        return RunnableLambda(decide)


def _request(scope, chat, request_id, text):
    return IncomingRequest("cli", scope.principal_id, request_id, NOW, CliPayload(text), thread_id=chat.thread_id)


@pytest.mark.parametrize(("model_stage", "failure_stage", "published"), [
    ("decision", "意图判断", False),
    ("planning", "任务规划", False),
    ("execution", "派发准备", True),
])
def test_model_initialization_failure_is_replayed_as_a_terminal_receipt(tmp_path, model_stage, failure_stage, published):
    locations = _seed(tmp_path)
    paths, scope = _paths_scope(locations)
    directory = SessionDirectory(paths.sessions_db, clock=_clock)
    chat = directory.create(scope)
    incoming = _request(scope, chat, "same-request", "写本周周报")

    def model(_ref, stage):
        if stage == model_stage:
            raise MissingModelApiKeyError("未配置模型密钥：请设置环境变量 TEST_MODEL_KEY")
        return _RoutingModel(messages=iter(()))

    with open_memory_cli(**locations, clock=_clock, make_model=model) as cli:
        with pytest.raises(MissingModelApiKeyError, match="TEST_MODEL_KEY"):
            cli._submit(incoming)

    def unexpected_model(*_):
        pytest.fail("重投已收口的失败请求时不能加载模型")

    with open_memory_cli(**locations, clock=_clock, make_model=unexpected_model) as cli:
        response = cli._submit(incoming)
        assert cli._submit(incoming) == response

    turn, = ConversationStore(directory).read(scope, chat.thread_id).turns
    assert turn.text == incoming.payload.text and turn.response == response
    assert response.execution_status == "failed" and response.run_id is None
    assert response.execution_reason == f"{failure_stage}失败。未配置模型密钥：请设置环境变量 TEST_MODEL_KEY"
    assert locations["task_db_path"].exists() is published
    run_db = locations["orchestration_db_path"]
    assert run_db.exists() is published
    if published:
        with closing(sqlite3.connect(run_db)) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name = 'orchestration_executions'",
            ).fetchone() == (0,)


def test_interrupt_before_dispatch_records_failure_and_propagates(tmp_path):
    locations = _seed(tmp_path)
    paths, scope = _paths_scope(locations)
    directory = SessionDirectory(paths.sessions_db, clock=_clock)
    chat = directory.create(scope)
    incoming = _request(scope, chat, "cancelled", "写本周周报")

    def interrupt(*_):
        raise KeyboardInterrupt()

    with open_memory_cli(**locations, clock=_clock, make_model=interrupt) as cli:
        with pytest.raises(KeyboardInterrupt):
            cli._submit(incoming)
        response = cli._submit(incoming)
    (turn,) = ConversationStore(directory).read(scope, chat.thread_id).turns
    assert turn.text == incoming.payload.text and turn.response == response
    assert response.execution_status == "failed" and response.execution_reason == "意图判断失败。用户中断。"
    assert not locations["orchestration_db_path"].exists()


def test_summary_model_is_loaded_only_when_there_are_turns_to_compact(tmp_path, monkeypatch, capsys):
    locations = _seed(tmp_path)
    paths, scope = _paths_scope(locations)
    chat = SessionDirectory(paths.sessions_db, clock=_clock).create(scope)
    stages = []

    def model(_ref, stage):
        stages.append(stage)
        if stage == "decision":
            return _RoutingModel(messages=iter(()))
        assert stage == "summary"
        return FakeModel(messages=iter([AIMessage(content="已互相问候。")]))

    monkeypatch.setattr(sys, "stdin", StringIO(f"/resume {chat.thread_id}\n/compact\n"))
    with open_memory_cli(**locations, clock=_clock, make_model=model) as cli:
        for index in range(3):
            cli._submit(_request(scope, chat, f"hello-{index}", "你好"))
        assert stages == ["decision"]
        cli.run()
    assert stages == ["decision", "summary"]
    assert "会话压缩完成" in capsys.readouterr().out


def test_agent_graph_is_built_only_for_new_dispatch_before_claim(tmp_path, monkeypatch, single_agent_test_model_name):
    from agents.definitions import builder
    from orchestration import app

    locations = _seed(tmp_path)
    paths, scope = _paths_scope(locations)
    chat = SessionDirectory(paths.sessions_db, clock=_clock).create(scope)
    ref = AgentRef("cli-assistant", "v1")
    stages, graphs = [], []
    execution_unavailable = True
    build_agent = builder.build_agent
    claim_execution = app.claim_execution

    def model(agent_ref, stage):
        assert agent_ref == ref
        stages.append(stage)
        if stage != "execution":
            assert stage != "summary"
            return _RoutingModel(messages=iter(()))
        if execution_unavailable:
            raise RuntimeError("执行模型缺少配置")
        return _RoutingModel(model_name=single_agent_test_model_name,
                             messages=iter([AIMessage(content="周报完成"), AIMessage(content="第二份周报完成")]))

    def build(definition, **options):
        assert definition.ref == ref
        if locations["orchestration_db_path"].exists():
            with closing(sqlite3.connect(locations["orchestration_db_path"])) as conn:
                assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'orchestration_executions'").fetchone() == (0,)
        graph = build_agent(definition, **options)
        graphs.append(graph)
        return graph

    def claim(*args, **kwargs):
        claimed = claim_execution(*args, **kwargs)
        if claimed:
            assert len(graphs) == 1
        return claimed

    monkeypatch.setattr(builder, "build_agent", build)
    monkeypatch.setattr(builder, "skill_directories", lambda: [])
    monkeypatch.setattr(app, "claim_execution", claim)

    hello = _request(scope, chat, "hello", "你好")
    needs_input = _request(scope, chat, "missing", "资料不足")
    failed = _request(scope, chat, "unavailable", "写本周周报")
    with open_memory_cli(**locations, clock=_clock, make_model=model) as cli:
        assert stages == graphs == []
        assert cli._submit(hello).reply == "你好"
        assert cli._submit(needs_input).planning == NeedsInput("请提供记录")
        assert stages == ["decision", "planning"] and graphs == []
        with pytest.raises(RuntimeError, match="执行模型缺少配置"):
            cli._submit(failed)
        plan = SqliteTaskPlanRepository(locations["task_db_path"]).find_published_ref(scope.principal_id, "unavailable", ref)
        assert plan is not None and lookup_execution_receipt(
            principal_id=scope.principal_id, request_id="unavailable", plan_ref=plan,
            db_path=locations["orchestration_db_path"],
        ) is None

        execution_unavailable = False
        report = _request(scope, chat, "first", "写本周周报")
        response = cli._submit(report)
        assert response.reply == "周报完成" and response.run_id
        assert cli._submit(_request(scope, chat, "second", "再写一份周报")).reply == "第二份周报完成"
        assert len(graphs) == 1 and stages == ["decision", "planning", "execution", "execution"]

    def unexpected_model(*_):
        pytest.fail("重投和回执查询不能构建模型")

    with open_memory_cli(**locations, clock=_clock, make_model=unexpected_model) as cli:
        assert cli._submit(report) == response
        assert lookup_execution_receipt(
            principal_id=scope.principal_id, request_id=report.request_id, plan_ref=response.planning,
            db_path=locations["orchestration_db_path"],
        ) == response
    repository = SqliteTaskPlanRepository(locations["task_db_path"])
    receive_plan = app.configure_orchestration_entry(
        get_task=repository.get_task, get_plan=repository.get_plan, db_path=locations["orchestration_db_path"],
        prepare_dispatch=unexpected_model, receive_harness=unexpected_model,
    )
    assert receive_plan(replace(report, agent_ref=ref, planning=response.planning)) == response


@pytest.mark.parametrize("shell_access", list(ShellAccess))
def test_default_execution_profile_and_shell_modes(tmp_path, monkeypatch, shell_access):
    from agents.definitions import builder

    locations = _seed(tmp_path)
    paths, scope = _paths_scope(locations)
    chat = SessionDirectory(paths.sessions_db, clock=_clock).create(scope)
    settings_path = locations["settings_path"]
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    definition = settings["agents"]["cli-assistant"]["v1"]
    model_name = "test-configured-memory-agent"
    definition["model_config"] = {"model": model_name}
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    requests, shell_backends = [], []
    backend = builder.LocalShellBackend

    class ShellBackendSpy(backend):
        def __init__(self, **options):
            shell_backends.append(options)
            super().__init__(**options)

        def execute(self, *_args, **_kwargs):
            pytest.fail("off 和 confirm 均不能执行命令，auto 仅验证配置传递")

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        message = {"role": "assistant", "content": "周报完成"}
        finish_reason = "stop"
        if shell_access is ShellAccess.CONFIRM:
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "confirm-shell", "type": "function",
                "function": {"name": "execute", "arguments": json.dumps({"command": "echo review"})},
            }]}
            finish_reason = "tool_calls"
        return httpx.Response(200, json={
            "id": "chatcmpl-test", "object": "chat.completion", "created": 0, "model": model_name,
            "choices": [{"index": 0, "finish_reason": finish_reason, "message": message}],
        })

    monkeypatch.setattr(builder, "LocalShellBackend", ShellBackendSpy)
    monkeypatch.setattr(builder, "skill_directories", lambda: [])
    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        def model(_agent_ref, stage):
            if stage == "execution":
                return ChatOpenAI(model=definition["model_config"]["model"], api_key="test",
                                  base_url="https://model.example/v1", http_client=transport)
            assert stage in ("decision", "planning")
            return _RoutingModel(messages=iter(()))

        with open_memory_cli(**locations, clock=_clock, make_model=model, shell_access=shell_access) as cli:
            response = cli._submit(_request(scope, chat, "weekly", "写周报"))

    request, = requests
    assert request["model"] == model_name
    tools = [item["function"]["name"] for item in request["tools"]]
    assert "task" not in tools
    assert ("execute" in tools) == (shell_access is not ShellAccess.OFF)
    assert len(shell_backends) == (shell_access is not ShellAccess.OFF)
    if shell_access is ShellAccess.CONFIRM:
        assert response.execution_status == "waiting" and response.execution_reason == "等待审批工具调用。"
    else:
        assert response.execution_status == "completed" and response.reply == "周报完成"


@pytest.fixture
def default_cli(tmp_path, monkeypatch):
    from agents.definitions import builder, settings
    from orchestration import app as orchestration
    from task_plan import app as planning

    locations = _seed(tmp_path)
    env_file = tmp_path / ".env"
    workspace = locations["workspace"]
    home = tmp_path / "user-home"
    # 清除已导出的环境配置，同时让 monkeypatch 能撤销 dotenv 在测试期间写入的值。
    for name in ("ASSISTANT2_MEMORY_DATA_ROOT", "TASK_PLAN_DB_PATH", "ORCHESTRATION_DB_PATH",
                 "SHELL_ACCESS", "MODEL_API_KEY", "PYTHON_DOTENV_DISABLED"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setattr("agents.environment.ENV_FILE", env_file)
    monkeypatch.setattr(settings, "SETTINGS_FILE", locations["settings_path"])
    monkeypatch.setattr(builder, "WORK_DIR", workspace)
    monkeypatch.setattr(builder, "skill_directories", lambda: [])
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(planning, "DEFAULT_DB_PATH", locations["task_db_path"])
    monkeypatch.setattr(orchestration, "DEFAULT_DB_PATH", locations["orchestration_db_path"])
    monkeypatch.chdir(tmp_path)
    return locations, env_file, home


def test_main_starts_persistent_cli_without_new_flags(default_cli, monkeypatch, tmp_path, capsys):
    from main import main
    from memory.scope import MemoryPaths

    locations, _, home = default_cli
    paths = MemoryPaths(home / ".assistant2")
    _, scope = _paths_scope(locations)
    monkeypatch.setattr(sys, "stdin", StringIO("/new\n/rename 无密钥会话\n/sessions\n"))
    main()

    output = capsys.readouterr()
    assert "已新建会话" in output.out and "无密钥会话" in output.out and not output.err
    chat, = SessionDirectory(paths.sessions_db, clock=_clock).list(scope)
    assert chat.title == "无密钥会话"
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    monkeypatch.setattr(sys, "stdin", StringIO("/sessions\n/resume 1\n/context\n"))
    main()

    output = capsys.readouterr()
    assert chat.thread_id in output.out and "已切换到「无密钥会话」" in output.out
    assert "已登记 0 次模型调用" in output.out and not output.err
    assert not locations["task_db_path"].exists() and not locations["orchestration_db_path"].exists()


@pytest.mark.parametrize("source", ["environment", "dotenv", "default"])
def test_default_cli_uses_existing_db_overrides_on_submit_and_recovery(
    default_cli, monkeypatch, tmp_path, capsys, single_agent_test_model_name, source,
):
    from main import main
    from perception import input_dispatch

    locations, env_file, _ = default_cli
    paths, scope = _paths_scope(locations)
    monkeypatch.setenv("ASSISTANT2_MEMORY_DATA_ROOT", str(locations["data_root"]))
    names = {"TASK_PLAN_DB_PATH": "plans.sqlite3", "ORCHESTRATION_DB_PATH": "runs.sqlite3"}
    env_files = [tmp_path / "exported" / name for name in names.values()]
    dotenv_files = [tmp_path / "dotenv" / name for name in names.values()]
    defaults = [locations["task_db_path"], locations["orchestration_db_path"]]
    if source != "default":
        env_file.write_text("".join(f"{key}={path.relative_to(tmp_path)}\n"
                                    for key, path in zip(names, dotenv_files, strict=True)), encoding="utf-8")
    if source == "environment":
        for key, path in zip(names, env_files, strict=True):
            monkeypatch.setenv(key, str(path.relative_to(tmp_path)))
    plan_db, run_db = {"environment": env_files, "dotenv": dotenv_files, "default": defaults}[source]

    request_id = UUID("d40f0000-0000-4000-8000-000000000021")
    ref = AgentRef("cli-assistant", "v1")
    monkeypatch.setattr(input_dispatch, "uuid4", lambda: request_id)
    built_models = []

    def make_model(_catalog, settings_path, agent_ref):
        assert settings_path == locations["settings_path"] and agent_ref == ref
        built_models.append(agent_ref)
        return _RoutingModel(model_name=single_agent_test_model_name,
                             messages=iter([AIMessage(content="已按历史计划完成周报")]))

    def interrupt_settlement(*_args, **_kwargs):
        raise RuntimeError("模拟会话结算中断")

    monkeypatch.setattr("agents.definitions.build_planning_model", make_model)
    with monkeypatch.context() as patch:
        patch.setattr(ConversationStore, "complete", interrupt_settlement)
        patch.setattr(sys, "stdin", StringIO("/new\n写周报\n"))
        main()

    assert "模拟会话结算中断" in capsys.readouterr().err
    assert len(built_models) == 3
    directory = SessionDirectory(paths.sessions_db, clock=_clock)
    chat, = directory.list(scope)
    repository = SqliteTaskPlanRepository(plan_db)
    original = repository.find_published_ref(scope.principal_id, str(request_id), ref)
    assert original is not None and original.version == 1
    initial = lookup_execution_receipt(principal_id=scope.principal_id, request_id=str(request_id),
                                       plan_ref=original, db_path=run_db)
    assert initial is not None and initial.reply == "已按历史计划完成周报" and initial.run_id
    revision = PatchSubmission.model_validate({
        "principal_id": scope.principal_id, "request_id": "update", "patch": {
            "task_id": original.task_id, "base_version": 1,
            "operations": [{"kind": "set_acceptance_criteria", "criteria": ["第二版验收条件"]}],
        },
    })
    updated = repository.publish_patch(SubmissionKey(scope.principal_id, "update", "patch", "update"),
                                       revision, scope=PlanningScope())
    assert updated.plan.ref.version == 2 and repository.get_plan(scope.principal_id, original).ref == original

    def unexpected_model(*_):
        pytest.fail("回执恢复时不能创建模型客户端")

    monkeypatch.setattr("agents.definitions.build_planning_model", unexpected_model)
    monkeypatch.setattr(sys, "stdin", StringIO(f"/resume {chat.thread_id}\n写周报\n"))
    main()
    output = capsys.readouterr()
    assert "已按历史计划完成周报" in output.out and not output.err
    with open_memory_checkpoints(paths.sessions_db):
        saved, = ConversationStore(directory).read(scope, chat.thread_id).turns
    assert saved.response == initial
    with closing(sqlite3.connect(run_db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM orchestration_executions").fetchone() == (1,)
    for unused in set(env_files + dotenv_files + defaults) - {plan_db, run_db}:
        assert not unused.exists()


def _run_main_script():
    import runpy

    runpy.run_path(str(Path(__file__).resolve().parents[1] / "main.py"), run_name="__main__")


@pytest.mark.parametrize("mode", ["invalid_root", "redirected", "corrupt", "invalid_shell", "eof", "interrupt"])
def test_main_reports_bad_memory_storage_and_closes_on_exit(default_cli, monkeypatch, tmp_path, capsys, mode):
    locations, _, _ = default_cli
    root = tmp_path / "invalid-root" if mode == "invalid_root" else locations["data_root"]
    session_db = root / "memory" / "sessions-text.sqlite3"
    monkeypatch.setenv("ASSISTANT2_MEMORY_DATA_ROOT", str(root))
    if mode == "invalid_root":
        root.touch()
    elif mode == "redirected":
        session_db.parent.mkdir(parents=True, exist_ok=True)
        protected = tmp_path / "protected.sqlite3"
        protected.write_bytes(b"existing-data")
        session_db.symlink_to(protected)
    elif mode == "corrupt":
        session_db.parent.mkdir(parents=True, exist_ok=True)
        session_db.write_bytes(b"existing-data")
    elif mode == "invalid_shell":
        monkeypatch.setenv("SHELL_ACCESS", "unsupported-test-mode")

    connections = []
    connect = sqlite3.connect

    def track(*args, **kwargs):
        conn = connect(*args, **kwargs)
        connections.append(conn)
        return conn

    class InterruptedInput(StringIO):
        def readline(self, *_):
            raise KeyboardInterrupt

    monkeypatch.setattr(sqlite3, "connect", track)
    monkeypatch.setattr(sys, "stdin", InterruptedInput() if mode == "interrupt" else StringIO(""))
    if mode == "eof":
        _run_main_script()
    else:
        with pytest.raises(SystemExit) as exit_status:
            _run_main_script()
        assert exit_status.value.code == (130 if mode == "interrupt" else 1)
    output = capsys.readouterr()
    if mode in ("eof", "interrupt"):
        assert "感知层 CLI 已启动" in output.out and not output.err and connections
    else:
        assert "启动失败" in output.err and "感知层 CLI 已启动" not in output.out
        assert "Traceback" not in output.err
        if mode == "invalid_shell":
            assert "SHELL_ACCESS" in output.err and not session_db.exists()
        else:
            assert str(session_db) in output.err
        if mode == "redirected":
            assert "符号链接" in output.err and protected.read_bytes() == b"existing-data"
        if mode == "corrupt":
            assert session_db.read_bytes() == b"existing-data" and connections
    for conn in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")


def test_default_cli_prunes_only_expired_settled_sessions_in_current_project(
    default_cli, monkeypatch, tmp_path, capsys,
):
    from main import main

    locations, _, _ = default_cli
    paths, scope = _paths_scope(locations)
    foreign_scope = resolve_scope(scope.principal_id, workspace=tmp_path / "other-workspace")
    monkeypatch.setenv("ASSISTANT2_MEMORY_DATA_ROOT", str(locations["data_root"]))
    # 保留期边界按固定时钟检查，避免启动耗时把边界会话算作过期。
    monkeypatch.setattr("memory.launch._utc_now", _clock)
    old_clock = lambda: NOW - timedelta(days=31)
    directory = SessionDirectory(paths.sessions_db, clock=old_clock)
    expired = directory.create(scope)
    waiting = directory.create(scope)
    foreign = directory.create(foreign_scope)
    boundary = SessionDirectory(paths.sessions_db, clock=lambda: NOW - timedelta(days=30)).create(scope)
    with open_memory_checkpoints(paths.sessions_db):
        store = ConversationStore(directory)
        pending = replace(_request(scope, waiting, "waiting", "待审批的工作"), agent_ref=AgentRef("cli-assistant", "v1"))
        response = OutgoingResponse("waiting", planning=PlanRef("weekly", 1), run_id="pending", execution_status="waiting")
        store.complete(store.claim(scope, pending), text=pending.payload.text, response=response)
    monkeypatch.setattr(sys, "stdin", StringIO("/sessions\n"))
    main()

    output = capsys.readouterr()
    assert "已清理过期会话" in output.out and not output.err
    assert expired.thread_id not in output.out and foreign.thread_id not in output.out
    assert {chat.thread_id for chat in directory.list(scope)} == {boundary.thread_id, waiting.thread_id}
    assert directory.get(foreign_scope, foreign.thread_id) == foreign

import json
import os
import re
import sqlite3
import subprocess
import sys
from time import monotonic, sleep
from contextlib import closing
from datetime import UTC, datetime
from functools import partial
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import tool
from pydantic import PrivateAttr

from common.contracts import NeedsInput
from fake_model import FakeModel, tool_call
from agents.environment import ShellAccess
from memory.checkpoints import execution_checkpoint_key, open_memory_checkpoints
from memory.scope import MemoryPaths, resolve_scope
from memory.sessions import SessionDirectory
from memory.turns import ConversationStore
from memory.usage import UsageStore
from task_plan.contracts import TaskPlan


HERE = Path(__file__).resolve().parent
NOW = datetime(2026, 12, 15, 2, tzinfo=UTC)
A_TEXT = "A 的周报范围是仅统计编排验收。今后周报先写结论。"
B_TEXT = "B 的周报主题是整理面试资料。"
RESUME_TEXT = "刚才约定的周报范围是什么？"
GREETING = "你好！有什么可以帮你？"
WEEKLY_TEXT = "请按三步写本周周报。今后周报先写结论。"
SECOND_WEEKLY_TEXT = "请再按三步写一份周报。"
NEEDS_TEXT = "请写上周周报，但我还没给资料。"
SHELL_TEXT = "请执行已经给定的 Shell 测试命令"
REPORT = "周报结论：编排验收已完成。"


def _clock():
    return NOW


def _locations(base):
    return dict(workspace=base / "workspace", data_root=base / "data", settings_path=base / "agents.json",
                task_db_path=base / "task" / "plans.sqlite3", orchestration_db_path=base / "orchestration" / "runs.sqlite3")


def _paths_scope(locations):
    return MemoryPaths(locations["data_root"]), resolve_scope(f"local:{os.geteuid()}", workspace=locations["workspace"])


def _seed(base):
    locations = _locations(base)
    locations["workspace"].mkdir()
    locations["settings_path"].write_text(json.dumps({
        "agents": {"cli-assistant": {"v1": {"role": "CLI 对话助手", "system_prompt": "集成测试 Agent"}}},
        "routes": {"cli": {"agent_id": "cli-assistant", "version": "v1"}},
    }, ensure_ascii=False), encoding="utf-8")
    paths, scope = _paths_scope(locations)
    for layer, content in (("user", "个人规则：回复简洁"), ("project", "项目规则：保留验收依据")):
        path = paths.rule_file(scope, level=layer)
        path.parent.mkdir(parents=True)
        path.write_text(content, encoding="utf-8")
    return locations


def _note():
    return {"note_id": "weekly-format", "kind": "user", "summary": "周报格式", "body": "周报采用结论优先格式。",
            "evidence": "今后周报先写结论", "durable": True}


def _draft():
    nodes = []
    for index, (name, objective) in enumerate((("collect", "整理记录"), ("draft", "起草周报"), ("review", "核对周报"))):
        last = nodes[-1]["node_id"] if nodes else None
        nodes.append({"node_id": name, "objective": objective, "depends_on": [last] if last else [],
                      "inputs": [{"kind": "node_output", "ref": last}] if index else [{"kind": "request", "ref": "text"}],
                      "capabilities": [], "output": {"kind": "report", "description": objective},
                      "acceptance_criteria": ["保留依据"]})
    return {"kind": "plan", "draft": {"objective": "本周周报", "nodes": nodes, "acceptance_criteria": ["结论可追溯"]}}


class _CliModel(FakeModel):
    model_name: str
    stage: str
    _observe: object = PrivateAttr()

    def with_structured_output(self, schema, *, method):
        assert method == "function_calling"
        return self | RunnableLambda(lambda message: schema.model_validate_json(message.text))

    def _generate(self, messages, *args, **kwargs):
        text = "\n".join(message.text for message in messages)
        user_text = messages[-1].text
        self._observe(self.stage, text)
        tools = []
        if self.stage == "decision":
            assert "集成测试 Agent" in text
            assert "个人规则：回复简洁" in text and "项目规则：保留验收依据" in text
            if user_text == "hi":
                output = {"kind": "reply", "reply": GREETING}
            elif user_text == A_TEXT:
                output = {"kind": "reply", "reply": "已记录 A 的范围和周报格式。", "note_candidate": _note()}
            elif user_text == B_TEXT:
                assert "周报采用结论优先格式" in text and A_TEXT not in text
                output = {"kind": "reply", "reply": "已在 B 记录面试资料主题，并读到周报格式偏好。"}
            elif user_text == RESUME_TEXT:
                assert A_TEXT in text and B_TEXT not in text and "周报采用结论优先格式" in text
                output = {"kind": "reply", "reply": "A 的周报范围是仅统计编排验收。"}
            else:
                assert user_text in (WEEKLY_TEXT, SECOND_WEEKLY_TEXT, NEEDS_TEXT, SHELL_TEXT)
                output = {"kind": "plan"}
                if user_text == WEEKLY_TEXT:
                    output["note_candidate"] = _note()
            answer = json.dumps(output, ensure_ascii=False)
        elif self.stage == "planning":
            assert "项目规则：保留验收依据" in text
            assert user_text in (WEEKLY_TEXT, SECOND_WEEKLY_TEXT, NEEDS_TEXT, SHELL_TEXT) and text.count(user_text) == 1
            result = {"kind": "needs_input", "question": "请提供上周的工作记录。"} if user_text == NEEDS_TEXT else _draft()
            if user_text == SHELL_TEXT:
                assert '"capabilities":[{"id":"execute"' in text
                result["draft"]["nodes"][0]["capabilities"] = ["execute"]
            answer = json.dumps(result, ensure_ascii=False)
        elif self.stage == "execution":
            assert {"task", "execute"}.isdisjoint(self.bound_tools)
            assert "项目规则：保留验收依据" in text
            assert all(step in text for step in ("整理记录", "起草周报", "核对周报"))
            results = [message for message in messages if isinstance(message, ToolMessage)]
            if results:
                observation, = results
                assert observation.tool_call_id == "weekly-read" and "编排验收已完成" in observation.text
                answer = REPORT
            else:
                assert "read_weekly_record" in self.bound_tools
                answer = ""
                tools = [{"name": "read_weekly_record", "args": {}, "id": "weekly-read"}]
        else:
            pytest.fail("这些输入未达到摘要门槛")
        self.messages = iter([AIMessage(content=answer, tool_calls=tools,
                                        usage_metadata={"input_tokens": 18, "output_tokens": 6, "total_tokens": 24})])
        return super()._generate(messages, *args, **kwargs)


def _model_factory(name, observe):
    def make(ref, stage):
        assert (ref.agent_id, ref.version) == ("cli-assistant", "v1")
        model = _CliModel(model_name=name, stage=stage, messages=iter(()))
        model._observe = observe
        return model
    return make


def _run_entry(locations, factory, patch, entry, *, shell_access=ShellAccess.OFF):
    from memory.runtime import open_memory_cli

    patch.setenv("LANGSMITH_TRACING", "false")
    if entry == "isolated":
        with open_memory_cli(**locations, clock=_clock, make_model=factory, shell_access=shell_access) as cli:
            cli.run()
        return

    from agents.definitions import builder, settings
    from main import main
    from memory import launch

    patch.setenv("ASSISTANT2_MEMORY_DATA_ROOT", str(locations["data_root"]))
    patch.setenv("TASK_PLAN_DB_PATH", str(locations["task_db_path"]))
    patch.setenv("ORCHESTRATION_DB_PATH", str(locations["orchestration_db_path"]))
    patch.setenv("PYTHON_DOTENV_DISABLED", "1")
    patch.setenv("SHELL_ACCESS", shell_access.value)
    patch.setattr(builder, "WORK_DIR", locations["workspace"])
    patch.setattr(settings, "SETTINGS_FILE", locations["settings_path"])
    patch.setattr(launch, "_utc_now", _clock)
    # 通过真实启动装配读取路径和环境配置，只在模型工厂注入替身。
    patch.setattr(launch, "open_memory_cli", partial(open_memory_cli, make_model=factory))
    main()


def _run_child(base, entry):
    from deepagents import GeneralPurposeSubagentProfile, HarnessProfile, register_harness_profile

    name = "neil-memory-cli-test:single-agent"
    register_harness_profile(name, HarnessProfile(general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False)))

    def observe(stage, text):
        with (base / "child-events.jsonl").open("a", encoding="utf-8") as log:
            print(json.dumps({"pid": os.getpid(), "stage": stage, "text": text}, ensure_ascii=False), file=log)

    with pytest.MonkeyPatch.context() as patch:
        model = _model_factory(name, observe)
        if entry == "progress":
            def hold(stage):
                release = base / f"release-{stage}"
                deadline = monotonic() + 10
                while not release.exists():
                    if monotonic() >= deadline:
                        raise AssertionError(f"未收到 {stage} 测试阶段的放行信号")
                    sleep(0.01)

            class ExecutionModel(FakeModel):
                def _generate(self, *args, **kwargs):
                    hold("execution")
                    return super()._generate(*args, **kwargs)

            def observe_planning(stage, text):
                if stage == "planning":
                    hold("planning")
                observe(stage, text)

            routed = _model_factory(name, observe_planning)

            def progress_model(ref, stage):
                if stage == "execution":
                    return ExecutionModel(messages=iter([AIMessage(content="隔离周报执行完成")]))
                return routed(ref, stage)

            _run_entry(_locations(base), progress_model, patch, "default")
        elif entry in {"approval-pause", "approval-resume"}:
            from agents.definitions import builder
            from deepagents.backends.local_shell import LocalShellBackend
            from deepagents.backends.protocol import ExecuteResponse

            def execute(_backend, command, **_options):
                observe("shell", command)
                return ExecuteResponse("隔离工具结果", 0, False)

            def with_shell(ref, stage):
                if stage != "execution":
                    return model(ref, stage)
                output = (tool_call("execute", {"command": "echo RESTART"}, "restart") if entry == "approval-pause"
                          else AIMessage(content="已续跑原 Run"))
                return FakeModel(model_name=name, messages=iter([output]))

            patch.setattr(builder, "skill_directories", lambda: [])
            patch.setattr(LocalShellBackend, "execute", execute)
            _run_entry(_locations(base), with_shell, patch, "default", shell_access=ShellAccess.CONFIRM)
        else:
            _run_entry(_locations(base), model, patch, entry)


def _child(base, *lines, entry):
    return subprocess.run([sys.executable, str(Path(__file__).resolve()), str(base), entry], cwd=HERE.parent,
                          env={**os.environ, "PYTHONPATH": str(HERE.parent)}, input="\n".join(lines) + "\n",
                          capture_output=True, text=True, timeout=30, check=True)


@pytest.mark.parametrize("entry", ["isolated", "default"])
def test_cli_two_chats_restart_and_resume_correct_thread(tmp_path, entry):
    locations = _seed(tmp_path)
    paths, scope = _paths_scope(locations)
    first = _child(tmp_path, "/new", A_TEXT, "/new", B_TEXT, "/sessions", entry=entry)
    directory = SessionDirectory(paths.sessions_db, clock=_clock)
    a, = [chat for chat in directory.list(scope) if chat.title == A_TEXT]
    b, = [chat for chat in directory.list(scope) if chat.title == B_TEXT]
    second = _child(tmp_path, "/sessions", f"/resume {a.thread_id}", RESUME_TEXT, "/context", entry=entry)
    events = [json.loads(line) for line in (tmp_path / "child-events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events[0]["pid"] == events[1]["pid"] != events[2]["pid"]
    assert [event["stage"] for event in events] == ["decision"] * 3
    assert "已在 B 记录面试资料主题，并读到周报格式偏好。" in first.stdout
    assert f"已切换到「{A_TEXT}」" in second.stdout and "A 的周报范围是仅统计编排验收。" in second.stdout
    assert not first.stderr and not second.stderr
    with open_memory_checkpoints(paths.sessions_db):
        store = ConversationStore(directory)
        assert [turn.text for turn in store.read(scope, a.thread_id).turns] == [A_TEXT, RESUME_TEXT]
        assert [turn.text for turn in store.read(scope, b.thread_id).turns] == [B_TEXT]
    usage = UsageStore(paths.sessions_db)
    assert usage.summarize(scope, a.thread_id).total_tokens == 48
    assert usage.summarize(scope, b.thread_id).total_tokens == 24
    assert paths.topic_file(scope, level="project", note_id="weekly-format").exists()
    assert not (locations["workspace"] / "memory").exists() and not locations["task_db_path"].exists()
    # 用 -s 保留真实的终端输出，供联调汇报直接引用。
    print(f"\n进程一\n{first.stdout}\n进程二\n{second.stdout}")


@pytest.fixture
def wired(tmp_path, monkeypatch, single_agent_test_model_name):
    from agents.definitions import builder
    from harness import app as harness_app
    from orchestration import app as orchestration_app
    from perception.cli import session
    from memory.notes import NoteStore

    locations = _seed(tmp_path)
    paths, scope = _paths_scope(locations)
    trace = SimpleNamespace(model_builds=[], models=[], tools=[], runs=[], harness=[], orchestration=[], rendered=[], notes=[])

    @tool
    def read_weekly_record() -> str:
        """读取隔离测试中的一条只读周报记录。"""
        trace.tools.append("read_weekly_record")
        return "编排验收已完成"

    create = builder.create_deep_agent

    def build(**options):
        graph = create(tools=[read_weekly_record], **options)
        original = graph.invoke

        def invoke(graph_input, *, config, **kwargs):
            trace.runs.append((graph_input, config, kwargs))
            return original(graph_input, config=config, **kwargs)

        monkeypatch.setattr(graph, "invoke", invoke)
        return graph

    monkeypatch.setattr(builder, "create_deep_agent", build)
    monkeypatch.setattr(builder, "skill_directories", lambda: [])
    harness_entry = harness_app.configure_harness_entry
    orchestration_entry = orchestration_app.configure_orchestration_entry
    render = session.format_outgoing_response
    apply = NoteStore.apply

    def configure_harness(**options):
        receive = harness_entry(**options)

        def dispatch(request):
            assert locations["task_db_path"].is_file()
            assert locations["orchestration_db_path"].is_file()
            with closing(sqlite3.connect(locations["orchestration_db_path"])) as conn:
                assert conn.execute("SELECT COUNT(*) FROM orchestration_executions").fetchone() == (1,)
            response = receive(request)
            trace.harness.append((request, response))
            return response
        return dispatch

    def configure_orchestration(**options):
        receive = orchestration_entry(**options)

        def dispatch(request):
            response = receive(request)
            trace.orchestration.append((request, response))
            return response
        return dispatch

    def observe_note(store, owner, pending):
        with closing(sqlite3.connect(paths.sessions_db)) as conn:
            assert conn.execute("SELECT state, run_id FROM turns").fetchone() == (
                "complete", trace.orchestration[-1][1].run_id,
            )
        trace.notes.append(pending)
        return apply(store, owner, pending)

    def show(response):
        trace.rendered.append(response)
        return render(response)

    monkeypatch.setattr(harness_app, "configure_harness_entry", configure_harness)
    monkeypatch.setattr(orchestration_app, "configure_orchestration_entry", configure_orchestration)
    monkeypatch.setattr(NoteStore, "apply", observe_note)
    monkeypatch.setattr(session, "format_outgoing_response", show)
    factory = _model_factory(single_agent_test_model_name, lambda stage, text: trace.models.append((stage, text)))

    def make_model(ref, stage):
        trace.model_builds.append(stage)
        return factory(ref, stage)

    return locations, paths, scope, make_model, trace


def _run(locations, factory, monkeypatch, *lines, entry="isolated"):
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdin", StringIO("\n".join(lines) + "\n"))
        _run_entry(locations, factory, patch, entry)


def test_default_main_greeting_replies_without_publishing_plan(wired, monkeypatch, capsys):
    locations, paths, scope, factory, trace = wired
    _run(locations, factory, monkeypatch, "hi", entry="default")
    output = capsys.readouterr()
    assert GREETING in output.out and not output.err
    assert trace.model_builds == ["decision"] and [stage for stage, _ in trace.models] == ["decision"]
    assert trace.orchestration == trace.harness == trace.runs == trace.tools == []
    assert not locations["task_db_path"].exists() and not locations["orchestration_db_path"].exists()
    directory = SessionDirectory(paths.sessions_db, clock=_clock)
    chat, = directory.list(scope)
    with open_memory_checkpoints(paths.sessions_db):
        turn, = ConversationStore(directory).read(scope, chat.thread_id).turns
    assert turn.text == "hi" and turn.response.reply == GREETING
    assert turn.response.planning is None and turn.response.run_id is None


@pytest.mark.parametrize("entry", ["isolated", "default"])
def test_cli_three_step_report_has_one_dispatch_and_original_reply(wired, monkeypatch, capsys, entry):
    locations, paths, scope, factory, trace = wired
    _run(locations, factory, monkeypatch, "/new", WEEKLY_TEXT, entry=entry)
    output = capsys.readouterr()
    assert "执行完成" in output.out and REPORT in output.out and not output.err
    (outgoing_request, harness_reply), = trace.harness
    (_, response), = trace.orchestration
    order = outgoing_request.work_order
    assert order.run_id == response.run_id == harness_reply.run_id
    assert order.plan_ref == response.planning and order.principal_id == scope.principal_id
    plan = TaskPlan.model_validate_json(order.plan)
    assert plan.ref == response.planning
    assert [(node.node_id, node.depends_on) for node in plan.nodes] == [
        ("collect", ()), ("draft", ("collect",)), ("review", ("draft",)),
    ]
    assert plan.nodes[0].inputs[0].ref == "text"
    assert dict(order.inputs)["用户原始请求"] == WEEKLY_TEXT
    assert trace.rendered[0].reply == response.reply == REPORT
    assert "/memory show project weekly-format" in trace.rendered[0].memory_notice
    assert trace.tools == ["read_weekly_record"] and len(trace.runs) == len(trace.notes) == 1
    assert [stage for stage, _ in trace.models] == ["decision", "planning", "execution", "execution"]
    assert trace.runs[0][1]["configurable"]["thread_id"] == execution_checkpoint_key(order.run_id)
    assert trace.runs[0][2]["durability"] == "sync"
    assert paths.topic_file(scope, level="project", note_id="weekly-format").exists()
    with open_memory_checkpoints(paths.sessions_db) as saver:
        assert saver.get_tuple(trace.runs[0][1]) is not None
        assert saver.conn.execute(
            "SELECT user_text, reply_text FROM turns WHERE request_id = ?", (outgoing_request.request_id,),
        ).fetchone() == (WEEKLY_TEXT, REPORT)
    with closing(sqlite3.connect(locations["orchestration_db_path"])) as conn:
        for table, column in (("checkpoints", "checkpoint"), ("checkpoints", "metadata"), ("writes", "value")):
            assert conn.execute(
                f"SELECT DISTINCT typeof({column}), json_valid({column}) FROM {table}",
            ).fetchall() == [("text", 1)]
    assert UsageStore(paths.sessions_db).summarize(scope, outgoing_request.thread_id).total_tokens == 96
    print(f"\n周报联调\n{output.out}")


@pytest.mark.parametrize("entry", ["isolated", "default"])
def test_cli_missing_information_returns_without_dispatch(wired, monkeypatch, capsys, entry):
    locations, _, _, factory, trace = wired
    _run(locations, factory, monkeypatch, "/new", NEEDS_TEXT, entry=entry)
    assert "请提供上周的工作记录。" in capsys.readouterr().out
    assert trace.rendered[0].planning == NeedsInput("请提供上周的工作记录。")
    assert trace.model_builds == ["decision", "planning"]
    assert trace.harness == trace.runs == trace.tools == []
    assert not locations["task_db_path"].exists() and not locations["orchestration_db_path"].exists()


@pytest.mark.parametrize("failure", ["before_settlement", "during_settlement"])
@pytest.mark.parametrize("entry", ["isolated", "default"])
def test_cli_replay_after_interrupted_commit_does_not_repeat_actions(wired, monkeypatch, capsys, failure, entry):
    from orchestration import app as orchestration_app
    from perception import input_dispatch

    locations, paths, scope, factory, trace = wired
    request_id = UUID("d40f0000-0000-4000-8000-000000000001")
    monkeypatch.setattr(input_dispatch, "uuid4", lambda: request_id)
    directory = SessionDirectory(paths.sessions_db, clock=_clock)
    chat = directory.create(scope)
    if failure == "during_settlement":
        with closing(sqlite3.connect(paths.sessions_db)) as conn, conn:
            conn.execute("CREATE TRIGGER interrupt_index BEFORE UPDATE OF revision ON conversations "
                         "BEGIN SELECT RAISE(ABORT, '模拟会话结算中断'); END")

    def interrupt(*_args, **_kwargs):
        raise RuntimeError("模拟会话结算中断")

    with monkeypatch.context() as patch:
        if failure == "before_settlement":
            patch.setattr(ConversationStore, "complete", interrupt)
        _run(locations, factory, patch, f"/resume {chat.thread_id}", WEEKLY_TEXT, entry=entry)
    first = capsys.readouterr()
    assert "模拟会话结算中断" in first.err and REPORT not in first.out
    assert trace.rendered == [] and directory.get(scope, chat.thread_id).revision == 0
    with closing(sqlite3.connect(paths.sessions_db)) as conn, conn:
        assert conn.execute(
            "SELECT state, execution_status, user_text FROM turns WHERE request_id = ?", (str(request_id),),
        ).fetchone() == ("unknown", None, WEEKLY_TEXT)
        conn.execute("DROP TRIGGER IF EXISTS interrupt_index")

    def unexpected_claim(*_args, **_kwargs):
        pytest.fail("重投只能核对已有派发，不能再次取得派发权")

    monkeypatch.setattr(orchestration_app, "claim_execution", unexpected_claim)
    _run(locations, factory, monkeypatch, f"/resume {chat.thread_id}", WEEKLY_TEXT, entry=entry)
    replay = capsys.readouterr()
    assert REPORT in replay.out and not replay.err
    (request, _), = trace.harness
    recovered = trace.rendered[-1]
    assert recovered == trace.orchestration[0][1] and recovered.run_id == request.work_order.run_id
    assert recovered.request_id == str(request_id)
    assert len(trace.runs) == len(trace.orchestration) == len(trace.tools) == 1
    assert trace.model_builds == ["decision", "planning", "execution"]
    assert [stage for stage, _ in trace.models] == ["decision", "planning", "execution", "execution"]
    with closing(sqlite3.connect(locations["orchestration_db_path"])) as conn:
        assert conn.execute("SELECT COUNT(*) FROM orchestration_executions").fetchone() == (1,)
    assert UsageStore(paths.sessions_db).summarize(scope, chat.thread_id).call_count == 4
    with open_memory_checkpoints(paths.sessions_db):
        store = ConversationStore(directory)
        turn, = store.read(scope, chat.thread_id).turns
        assert turn.response == recovered


def test_interrupt_during_dispatch_stays_pending_after_restart(wired, monkeypatch, capsys):
    from harness import app as harness_app
    from perception import input_dispatch

    locations, paths, scope, factory, trace = wired
    request_id = UUID("d40f0000-0000-4000-8000-000000000031")
    monkeypatch.setattr(input_dispatch, "uuid4", lambda: request_id)
    chat = SessionDirectory(paths.sessions_db, clock=_clock).create(scope)
    configure_harness = harness_app.configure_harness_entry

    def interrupt_after_execution(**options):
        dispatch = configure_harness(**options)

        def receive(request):
            dispatch(request)
            raise KeyboardInterrupt()

        return receive

    with monkeypatch.context() as patch:
        patch.setattr(harness_app, "configure_harness_entry", interrupt_after_execution)
        with pytest.raises(KeyboardInterrupt):
            _run(locations, factory, patch, f"/resume {chat.thread_id}", WEEKLY_TEXT, entry="default")
    capsys.readouterr()

    def unexpected_model(*_):
        pytest.fail("待核对的同一请求只能查原回执")

    _run(locations, unexpected_model, monkeypatch, f"/resume {chat.thread_id}", WEEKLY_TEXT,
         f"/delete {chat.thread_id}", entry="default")
    replay = capsys.readouterr()
    assert "该请求的结果仍待核对" in replay.out and "会话存在处理中、待审批或待核对的请求" in replay.out
    assert not replay.err and REPORT not in replay.out
    assert len(trace.harness) == len(trace.runs) == len(trace.tools) == 1
    with closing(sqlite3.connect(paths.sessions_db)) as conn:
        assert conn.execute("SELECT state, execution_status, user_text FROM turns").fetchall() == [
            ("unknown", None, WEEKLY_TEXT),
        ]
    with closing(sqlite3.connect(locations["orchestration_db_path"])) as conn:
        assert conn.execute("SELECT COUNT(*) FROM orchestration_executions").fetchone() == (1,)


@pytest.fixture
def approval_cli(tmp_path, monkeypatch, capsys, single_agent_test_model_name):
    from deepagents.backends.local_shell import LocalShellBackend
    from deepagents.backends.protocol import ExecuteResponse

    from agents.definitions import builder
    locations = _seed(tmp_path)
    paths, scope = _paths_scope(locations)
    calls = []
    models = []
    marker = tmp_path / "executed.txt"

    def execute(_backend, command, **_options):
        calls.append(command)
        with marker.open("a", encoding="utf-8") as file:
            print(command, file=file)
        return ExecuteResponse("隔离工具结果", 0, False)

    monkeypatch.setattr(builder, "skill_directories", lambda: [])
    monkeypatch.setattr(LocalShellBackend, "execute", execute)
    base = _model_factory(single_agent_test_model_name, lambda *_: None)

    def factory(*execution, capture=None):
        def make(ref, stage):
            models.append(stage)
            if stage == "execution":
                model = FakeModel(model_name=single_agent_test_model_name, messages=iter(execution))
                if capture is not None:
                    capture.append(model)
                return model
            return base(ref, stage)
        return make

    def run(*lines, model, shell_access=ShellAccess.CONFIRM):
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdin", StringIO("\n".join(lines) + "\n"))
            _run_entry(locations, model, patch, "default", shell_access=shell_access)
        return capsys.readouterr()

    return locations, SessionDirectory(paths.sessions_db, clock=_clock), scope, calls, models, marker, factory, run


def _unexpected_approval_model(*_):
    pytest.fail("这个审批操作无需加载模型")


def _approval_ids(output):
    return re.findall(r"Run (\w+) · 审批 (\w+)", output)


def test_shell_approval_survives_process_restart(tmp_path):
    locations = _seed(tmp_path)
    paths, scope = _paths_scope(locations)
    directory = SessionDirectory(paths.sessions_db, clock=_clock)
    paused = _child(tmp_path, WEEKLY_TEXT, "/pending", entry="approval-pause")
    assert not paused.stderr and "echo RESTART" in paused.stdout
    (run_id, approval_id), = _approval_ids(paused.stdout)
    (chat,) = directory.list(scope)
    resume = f"/resume {chat.thread_id}"
    approve = f"/approve {run_id} {approval_id}"
    resumed = _child(tmp_path, resume, approve, entry="approval-resume")
    assert not resumed.stderr and "已续跑原 Run" in resumed.stdout
    replay = _child(tmp_path, resume, approve, entry="approval-resume")
    assert "没有此待审批 Run" in replay.stderr
    events = [json.loads(line) for line in (tmp_path / "child-events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [event["stage"] for event in events] == ["decision", "planning", "shell"]
    assert events[0]["pid"] == events[1]["pid"] != events[2]["pid"]
    turn, = ConversationStore(directory).read(scope, chat.thread_id).turns
    assert turn.response.reply == "已续跑原 Run" and turn.response.run_id == run_id


@pytest.mark.parametrize("decision", ["approve", "reject", "cancel"])
def test_shell_approval_restarts_original_run(approval_cli, decision):
    locations, directory, scope, calls, models, marker, factory, run = approval_cli
    commands = ["echo FIRST", "echo SECOND"]
    propose = AIMessage(content="", tool_calls=[
        {"name": "execute", "args": {"command": command}, "id": f"call-{index}"}
        for index, command in enumerate(commands)
    ])
    first = run(WEEKLY_TEXT, "/pending", model=factory(propose))
    assert "等待审批工具调用" in first.out and not first.err
    (run_id, approval_id), = _approval_ids(first.out)
    assert all(command in first.out for command in commands) and not marker.exists()
    chat, = directory.list(scope)

    wrong_mode = run(f"/resume {chat.thread_id}", "/pending", f"/approve {run_id} {approval_id}",
                     model=_unexpected_approval_model, shell_access=ShellAccess.OFF)
    assert "执行模式与原审批不一致" in wrong_mode.err and approval_id in wrong_mode.out
    resumed_models = []
    resumed_factory = factory(AIMessage(content="原 Run 已完成"), capture=resumed_models)
    done = run(f"/resume {chat.thread_id}", f"/{decision} {run_id} {approval_id}", "/pending",
               model=_unexpected_approval_model if decision == "cancel" else resumed_factory)
    assert "没有待审批" in done.out and not done.err
    expected = {
        "approve": ("执行完成", "已核对 Shell 工具回执，退出码为 0。", "completed"),
        "reject": ("Shell 审批已拒绝", "被拒绝的命令未执行", "rejected"),
        "cancel": ("执行失败", "用户取消", "failed"),
    }[decision]
    assert all(term in done.out for term in expected[:2])
    assert sorted(calls) == sorted(commands if decision == "approve" else [])
    if decision == "approve":
        assert sorted(marker.read_text().splitlines()) == sorted(commands)
    else:
        assert not marker.exists()
    replay = run(f"/resume {chat.thread_id}", f"/{decision} {run_id} {approval_id}", model=_unexpected_approval_model)
    assert "没有此待审批 Run" in replay.err
    turn, = ConversationStore(directory).read(scope, chat.thread_id).turns
    assert turn.response.run_id == run_id and turn.response.planning.version == 1
    assert turn.response.execution_status == expected[2]
    if decision != "cancel":
        resumed, = resumed_models
        messages = resumed.first_messages
        assert sum(message.id == "run-memory:order" for message in messages) == 1
        if decision == "reject":
            assert [message.status for message in messages if isinstance(message, ToolMessage)] == ["error", "error"]
    with closing(sqlite3.connect(locations["orchestration_db_path"])) as conn:
        assert conn.execute("SELECT COUNT(*) FROM orchestration_executions").fetchone() == (1,)
    assert models == ["decision", "planning", "execution"] + ([] if decision == "cancel" else ["execution"])


def test_shell_approval_keeps_two_runs_and_later_batches_separate(approval_cli):
    _, directory, scope, calls, _, _, factory, run = approval_cli
    command_a = tool_call("execute", {"command": "echo A"}, "a")
    command_b = tool_call("execute", {"command": "echo B"}, "b")
    output = run(WEEKLY_TEXT, SECOND_WEEKLY_TEXT, "/pending", model=factory(command_a, command_b))
    assert not output.err
    (run_a, approval_a), (run_b, approval_b) = _approval_ids(output.out)
    chat, = directory.list(scope)
    other_chat = run("/new", f"/approve {run_a} {approval_a}", model=_unexpected_approval_model)
    assert "没有此待审批 Run" in other_chat.err

    next_action = tool_call("execute", {"command": "echo A2"}, "a-2")
    approved = run(f"/resume {chat.thread_id}", f"/approve {run_a} {approval_a}", model=factory(next_action))
    (same_run, next_approval), still_waiting = _approval_ids(approved.out)
    assert not approved.err and (same_run, still_waiting) == (run_a, (run_b, approval_b))
    assert next_approval != approval_a
    stale = run(f"/resume {chat.thread_id}", f"/approve {run_a} {approval_a}", model=_unexpected_approval_model)
    assert "审批 ID 已失效" in stale.err
    result = run(f"/resume {chat.thread_id}", f"/reject {run_a} {next_approval}", "/pending",
                 model=factory(AIMessage(content="A 已收口")))
    assert not result.err and _approval_ids(result.out) == [(run_b, approval_b)]
    assert calls == ["echo A"]
    turns = ConversationStore(directory).read(scope, chat.thread_id).turns
    assert [(turn.response.run_id, turn.response.execution_status) for turn in turns] == [
        (run_a, "rejected"), (run_b, "waiting"),
    ]


def test_cli_shell_required_without_tool_call_persists_not_executed(approval_cli):
    locations, directory, scope, calls, _, marker, factory, run = approval_cli
    output = run(SHELL_TEXT, "/pending", model=factory(AIMessage(content="命令执行成功，退出码 0。")))
    assert not output.err and "Shell 未执行" in output.out and "没有待审批" in output.out
    assert "执行成功" not in output.out and not calls and not marker.exists()
    chat, = directory.list(scope)
    (turn,) = ConversationStore(directory).read(scope, chat.thread_id).turns
    assert turn.response.execution_status == "not_executed"
    replay = run(f"/resume {chat.thread_id}", "/history 1", model=_unexpected_approval_model)
    assert "Shell 未执行" in replay.out
    with closing(sqlite3.connect(locations["orchestration_db_path"])) as conn:
        assert conn.execute("SELECT COUNT(*) FROM orchestration_executions").fetchone() == (1,)


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_shell_approval_recovers_after_result_commit_is_interrupted(approval_cli, monkeypatch, decision):
    locations, directory, scope, calls, _, _, factory, run = approval_cli
    from orchestration import approvals

    start = run(WEEKLY_TEXT, "/pending", model=factory(tool_call("execute", {"command": "echo A"}, "a")))
    (run_id, approval_id), = _approval_ids(start.out)
    chat, = directory.list(scope)

    def interrupted(*_):
        raise RuntimeError("模拟审批回执提交中断")

    with monkeypatch.context() as patch:
        patch.setattr(approvals, "finish_approval", interrupted)
        failed = run(f"/resume {chat.thread_id}", f"/{decision} {run_id} {approval_id}",
                     model=factory(AIMessage(content="原 Run 已完成")))
    expected = ["echo A"] if decision == "approve" else []
    assert "模拟审批回执提交中断" in failed.err and calls == expected
    replay = run(f"/resume {chat.thread_id}", "/pending", f"/approve {run_id} {approval_id}", model=factory())
    assert "没有待审批" in replay.out and "没有此待审批 Run" in replay.err
    assert calls == expected
    turn, = ConversationStore(directory).read(scope, chat.thread_id).turns
    assert turn.response.run_id == run_id
    assert turn.response.execution_status == ("completed" if decision == "approve" else "rejected")
    with closing(sqlite3.connect(locations["orchestration_db_path"])) as conn:
        assert conn.execute("SELECT COUNT(*) FROM orchestration_executions").fetchone() == (1,)


def test_shell_approval_with_uncertain_result_never_reexecutes(approval_cli):
    _, directory, scope, calls, _, _, factory, run = approval_cli
    start = run(WEEKLY_TEXT, "/pending", model=factory(tool_call("execute", {"command": "echo A"}, "a")))
    (run_id, approval_id), = _approval_ids(start.out)
    chat, = directory.list(scope)
    # 用完模型替身的回复，让工具执行后的下一步失败。
    failed = run(f"/resume {chat.thread_id}", f"/approve {run_id} {approval_id}", model=factory())
    assert "命令处理失败" in failed.err and calls == ["echo A"]
    retry = run(f"/resume {chat.thread_id}", "/pending", f"/approve {run_id} {approval_id}",
                f"/delete {chat.thread_id}", model=factory())
    assert "审批结果待核对" in retry.out and "审批 ID 已失效或正在核对" in retry.err
    assert "会话存在处理中、待审批或待核对的请求" in retry.out
    turn, = ConversationStore(directory).read(scope, chat.thread_id).turns
    assert turn.response.execution_status == "waiting" and calls == ["echo A"]


def test_shell_approval_remains_pending_when_agent_version_changes(approval_cli):
    locations, directory, scope, calls, _, _, factory, run = approval_cli
    first = run(WEEKLY_TEXT, "/pending", model=factory(tool_call("execute", {"command": "echo A"}, "a")))
    (run_id, approval_id), = _approval_ids(first.out)
    chat, = directory.list(scope)
    path = locations["settings_path"]
    settings = json.loads(path.read_text(encoding="utf-8"))
    settings["agents"]["cli-assistant"]["v2"] = settings["agents"]["cli-assistant"]["v1"]
    settings["routes"]["cli"]["version"] = "v2"
    path.write_text(json.dumps(settings, ensure_ascii=False), encoding="utf-8")
    denied = run(f"/resume {chat.thread_id}", "/pending", f"/approve {run_id} {approval_id}",
                 model=_unexpected_approval_model)
    assert _approval_ids(denied.out) == [(run_id, approval_id)]
    assert "Agent 版本与原 Run 绑定不一致" in denied.err and calls == []


@pytest.mark.parametrize("interrupted", [False, True])
def test_memory_database_resources_close_on_eof_and_interrupt(wired, monkeypatch, interrupted):
    from memory import checkpoints

    locations, _, _, factory, _ = wired
    connections = []
    connect = sqlite3.connect

    def observe(*args, **kwargs):
        conn = connect(*args, **kwargs)
        connections.append(conn)
        return conn

    class InterruptedInput(StringIO):
        def readline(self, *_):
            raise KeyboardInterrupt()

    monkeypatch.setattr(checkpoints.sqlite3, "connect", observe)
    if interrupted:
        from memory.runtime import open_memory_cli

        monkeypatch.setattr(sys, "stdin", InterruptedInput())
        with pytest.raises(KeyboardInterrupt), open_memory_cli(**locations, clock=_clock, make_model=factory) as cli:
            cli.run()
    else:
        _run(locations, factory, monkeypatch, "/new", WEEKLY_TEXT)
    assert connections
    for conn in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")


if __name__ == "__main__":
    _run_child(Path(sys.argv[1]), sys.argv[2])

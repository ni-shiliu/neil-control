from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel


@pytest.fixture(autouse=True)
def task_db(tmp_path, monkeypatch):
    path = tmp_path / "state" / "task-plan.sqlite3"
    monkeypatch.setenv("TASK_PLAN_DB_PATH", str(path))
    return path


def run_main():
    runpy.run_path(str(Path(__file__).resolve().parents[1] / "main.py"), run_name="__main__")


def test_main_starts_without_sending_any_input(task_db):
    # 不发送任何输入，这样启动测试不会触发模型调用。
    project_dir = Path(__file__).resolve().parent.parent
    env = dict(os.environ, LANGSMITH_TRACING="false", PYTHONDONTWRITEBYTECODE="1")

    completed = subprocess.run(
        [sys.executable, "main.py"],
        cwd=project_dir,
        input="",
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "感知层 CLI 已启动" in completed.stdout
    assert not task_db.parent.exists()


def test_main_exits_cleanly_when_interrupted_at_prompt(monkeypatch, capsys):
    def interrupt(prompt):
        assert prompt == "> "
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupt)

    with pytest.raises(SystemExit) as exit_status:
        run_main()

    assert exit_status.value.code == 130
    output = capsys.readouterr()
    assert output.out.endswith("\n\n")
    assert output.err == ""


def plan_response(*, invalid=False):
    return {
        "kind": "plan",
        "draft": {
            "objective": "写本周周报", "acceptance_criteria": ["结论有记录依据"],
            "nodes": [
                {"node_id": "collect", "objective": "整理工作记录", "depends_on": ["missing"] if invalid else [],
                 "output": {"kind": "records", "description": "工作记录"}, "acceptance_criteria": ["保留来源"]},
                {"node_id": "draft", "objective": "写周报", "depends_on": ["collect"],
                 "output": {"kind": "report", "description": "周报"}, "acceptance_criteria": ["覆盖所有项目"]},
            ],
        },
    }


def use_fake_models(monkeypatch, *planner_replies, agent_error=None):
    """用假的规划模型和假的 Deep Agent 替换真实调用，并记录它们收到的参数。"""
    captured = {"clients": [], "agent_builds": [], "agent_inputs": [], "methods": [], "prompts": []}
    replies = iter(planner_replies)

    class Model:
        def with_structured_output(self, schema, *, method):
            captured["methods"].append(method)

            def plan(prompt):
                captured["prompts"].append(prompt.to_string())
                reply = next(replies)
                if isinstance(reply, BaseException):
                    raise reply
                return schema.model_validate(reply)

            return RunnableLambda(plan)

    class Agent:
        def invoke(self, messages, config=None):
            captured["agent_inputs"].append(messages)
            if agent_error is not None:
                raise agent_error
            return {"messages": [AIMessage(content="这是本周周报正文。")]}

    monkeypatch.setenv("MODEL_API_KEY", "test-key")
    monkeypatch.setattr(
        "agents.definitions.builder.ChatOpenAI", lambda **kwargs: captured["clients"].append(kwargs) or Model()
    )
    monkeypatch.setattr(
        "agents.definitions.builder.create_deep_agent",
        lambda **kwargs: captured["agent_builds"].append(kwargs) or Agent(),
    )
    return captured


@pytest.fixture
def injected_orchestration(agent_settings, task_db, tmp_path, monkeypatch):
    from agents.definitions import build_planning_model, configure_agents_entry, load_agents
    from orchestration.app import configure_orchestration_entry
    from orchestration.contracts import RunResult
    from perception.cli import session
    from task_plan.app import configure_task_entry

    catalog, routes = load_agents(agent_settings)
    orchestration_db = tmp_path / "orchestration" / "state.sqlite3"
    trace = {"task_plan": [], "orchestration": [], "work_orders": [], "cli": []}
    format_response = session.format_outgoing_response

    def run_work_order(order):
        trace["work_orders"].append(order)
        return RunResult(order.run_id, "completed", output="这是编排执行替身返回的周报正文。")

    def make_plan_receiver(repository):
        receive = configure_orchestration_entry(
            get_task=repository.get_task, get_plan=repository.get_plan,
            run_work_order=run_work_order, db_path=orchestration_db,
        )

        def observe_orchestration(request):
            response = receive(request)
            trace["orchestration"].append((request, response))
            return response

        return observe_orchestration

    receive_task = configure_task_entry(
        catalog=catalog, db_path=task_db, make_plan_receiver=make_plan_receiver,
        make_model=lambda ref: build_planning_model(catalog, agent_settings, ref),
    )

    def observe_task(request):
        response = receive_task(request)
        trace["task_plan"].append((request, response))
        return response

    def observe_cli(response):
        trace["cli"].append(response)
        return format_response(response)

    configure_agents_entry(path=agent_settings, submit=observe_task)
    monkeypatch.setattr(session, "format_outgoing_response", observe_cli)
    return trace, routes["cli"], orchestration_db


def test_main_dispatches_one_work_order_for_a_three_step_weekly_plan(injected_orchestration, monkeypatch, capsys):
    from common.contracts import OutgoingResponse, PlanRef

    trace, configured_agent, orchestration_db = injected_orchestration
    plan = plan_response()
    nodes = plan["draft"]["nodes"]
    nodes[0]["inputs"] = [{"kind": "request", "ref": "text"}]
    nodes[1]["inputs"] = [{"kind": "node_output", "ref": "collect"}]
    nodes.append({
        "node_id": "review", "objective": "核对周报", "depends_on": ["draft"],
        "inputs": [{"kind": "node_output", "ref": "draft"}],
        "output": {"kind": "report", "description": "已核对的周报"},
        "acceptance_criteria": ["结论可追溯"],
    })
    captured = use_fake_models(monkeypatch, plan)
    text = "周一发布了计划，请写本周周报。"
    monkeypatch.setattr(sys, "stdin", StringIO(f"{text}\n"))

    run_main()

    (bound, task_response), = trace["task_plan"]
    (planned, orchestration_response), = trace["orchestration"]
    rendered, = trace["cli"]
    order, = trace["work_orders"]
    assert isinstance(orchestration_response, OutgoingResponse)
    assert rendered is task_response is orchestration_response
    assert bound.source == "cli"
    assert bound.principal_id == f"local:{os.geteuid()}"
    assert bound.agent_ref == configured_agent
    assert bound.payload.text == text
    assert bound.planning is None
    assert isinstance(planned.planning, PlanRef)
    assert planned == replace(bound, planning=orchestration_response.planning)
    assert orchestration_response.request_id == bound.request_id
    assert order.agent_ref == configured_agent
    assert order.plan_ref == planned.planning
    assert order.inputs == (("用户原始请求", text),)
    steps = json.loads(order.plan)["nodes"]
    assert [(step["node_id"], step["depends_on"]) for step in steps] == [
        ("collect", []), ("draft", ["collect"]), ("review", ["draft"]),
    ]
    assert [step["inputs"] for step in steps] == [
        [{"kind": "request", "ref": "text"}],
        [{"kind": "node_output", "ref": "collect"}],
        [{"kind": "node_output", "ref": "draft"}],
    ]
    assert captured["agent_builds"] == []
    assert captured["agent_inputs"] == []
    assert orchestration_db.is_file()
    output = capsys.readouterr()
    assert output.err == ""
    assert f"任务 {order.plan_ref.task_id} 的计划 v1 执行完成。" in output.out
    assert "这是编排执行替身返回的周报正文。" in output.out


def test_main_requests_more_information_before_orchestration(injected_orchestration, task_db, monkeypatch, capsys):
    from common.contracts import NeedsInput

    trace, configured_agent, orchestration_db = injected_orchestration
    question = "本周工作记录在哪里？"
    captured = use_fake_models(monkeypatch, {"kind": "needs_input", "question": question})
    monkeypatch.setattr(sys, "stdin", StringIO("写周报\n"))

    run_main()

    (bound, task_response), = trace["task_plan"]
    rendered, = trace["cli"]
    assert bound.agent_ref == configured_agent
    assert task_response.planning == NeedsInput(question)
    assert rendered is task_response
    assert trace["orchestration"] == trace["work_orders"] == []
    assert captured["agent_builds"] == []
    assert not task_db.exists()
    assert not orchestration_db.exists()
    output = capsys.readouterr()
    assert output.err == ""
    assert question in output.out


def test_main_publishes_the_plan_and_prints_the_agent_reply(agent_settings, task_db, monkeypatch, capsys):
    from common.contracts import AgentRef, PlanRef
    from task_plan.repository import SqliteTaskPlanRepository
    import re

    captured = use_fake_models(monkeypatch, plan_response())
    monkeypatch.setattr(sys, "stdin", StringIO("写一下本周的周报\n"))

    run_main()

    # 两个模型客户端都由 Agent 层构建：Planner 的关闭自动重试，Deep Agent 的保持默认重试。
    assert captured["clients"] == [
        {"model": "test-model", "base_url": "https://api.deepseek.com", "api_key": "test-key", "max_retries": 0},
        {"model": "test-model", "base_url": "https://api.deepseek.com", "api_key": "test-key"},
    ]
    assert captured["methods"] == ["function_calling"]
    # Deep Agent 按登记的提示词构建一次，并收到按计划拼出的工作指令。
    assert [build["system_prompt"] for build in captured["agent_builds"]] == ["测试提示词 {literal}\n"]
    instruction = captured["agent_inputs"][0]["messages"][0]["content"]
    assert "写一下本周的周报" in instruction
    assert "整理工作记录" in instruction and "写周报" in instruction
    output = capsys.readouterr()
    match = re.search(r"任务 (\S+) 的计划 v1 已准备。\n这是本周周报正文。", output.out)
    assert match, output.out
    assert output.err == ""
    repo = SqliteTaskPlanRepository(task_db)
    owner = f"local:{os.geteuid()}"
    assert repo.get_task(owner, match[1]).agent_ref == AgentRef("cli-assistant", "v1")
    assert [node.node_id for node in repo.get_plan(owner, PlanRef(match[1], 1)).nodes] == ["collect", "draft"]


@pytest.mark.parametrize("corrected", [True, False])
def test_main_only_prints_the_final_planning_result(agent_settings, task_db, monkeypatch, capsys, corrected):
    use_fake_models(monkeypatch, plan_response(invalid=True), plan_response(invalid=not corrected))
    monkeypatch.setattr(sys, "stdin", StringIO("写周报\n"))

    run_main()

    output = capsys.readouterr()
    if corrected:
        assert output.out.count("的计划 v1 已准备。") == 1
        assert output.err == ""
    else:
        assert "已准备" not in output.out
        assert output.err.count("提交失败") == 1
        assert not task_db.parent.exists()


def test_main_reports_a_planning_question_without_running_the_agent(agent_settings, task_db, monkeypatch, capsys):
    captured = use_fake_models(monkeypatch, {"kind": "needs_input", "question": "周报资料在哪里？"})
    monkeypatch.setattr(sys, "stdin", StringIO("写周报\n"))

    run_main()

    output = capsys.readouterr()
    assert "周报资料在哪里？" in output.out
    assert "已准备" not in output.out
    assert output.err == ""
    assert captured["agent_builds"] == []
    assert not task_db.parent.exists()


def test_main_interrupts_planning_without_creating_storage(agent_settings, task_db, monkeypatch, capsys):
    use_fake_models(monkeypatch, KeyboardInterrupt())
    monkeypatch.setattr(sys, "stdin", StringIO("写周报\n"))

    with pytest.raises(SystemExit) as exit_status:
        run_main()

    assert exit_status.value.code == 130
    assert capsys.readouterr().err == ""
    assert not task_db.parent.exists()


def test_main_interrupts_execution_with_exit_code_130(agent_settings, task_db, monkeypatch, capsys):
    use_fake_models(monkeypatch, plan_response(), agent_error=KeyboardInterrupt())
    monkeypatch.setattr(sys, "stdin", StringIO("写周报\n"))

    with pytest.raises(SystemExit) as exit_status:
        run_main()

    assert exit_status.value.code == 130
    assert capsys.readouterr().err == ""


def test_main_reports_an_agent_failure_once_and_keeps_the_plan(agent_settings, task_db, monkeypatch, capsys):
    use_fake_models(monkeypatch, plan_response(), agent_error=RuntimeError("执行失败"))
    monkeypatch.setattr(sys, "stdin", StringIO("写周报\n"))

    run_main()

    output = capsys.readouterr()
    assert output.err.count("提交失败") == 1
    assert "执行失败" in output.err
    assert "已准备" not in output.out
    assert task_db.exists()


def test_task_layer_does_not_build_model_clients():
    import inspect
    from task_plan import app

    source = inspect.getsource(app)

    assert "build_model_client" not in source
    assert "ChatOpenAI" not in source
    assert "agents.definitions.builder" not in source


def test_main_reports_an_invalid_route_before_building(agent_settings, monkeypatch, capsys):
    content = agent_settings.read_text(encoding="utf-8")
    agent_settings.write_text(content.replace('"version": "v1"', '"version": "private-route-value"'), encoding="utf-8")
    captured = []
    monkeypatch.setattr("agents.definitions.builder.ChatOpenAI", lambda **kwargs: captured.append(kwargs))
    monkeypatch.setattr(sys, "stdin", StringIO("你好\n"))

    run_main()

    output = capsys.readouterr()
    assert "提交失败：" in output.err
    assert "routes.cli" in output.err
    assert "private-route-value" not in output.err
    assert output.out.startswith("感知层 CLI 已启动\n")
    assert "已准备" not in output.out
    assert captured == []


def test_main_reports_model_validation_without_echoing_the_value(agent_settings, monkeypatch, capsys):
    class ModelArguments(BaseModel):
        temperature: float

    config = json.loads(agent_settings.read_text(encoding="utf-8"))
    config["agents"]["cli-assistant"]["v1"]["model_config"]["parameters"] = {"temperature": "private-parameter"}
    agent_settings.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("MODEL_API_KEY", "test-key")
    monkeypatch.setattr("agents.definitions.builder.ChatOpenAI", ModelArguments)
    monkeypatch.setattr(sys, "stdin", StringIO("你好\n"))

    run_main()

    output = capsys.readouterr()
    assert "提交失败：" in output.err
    assert f"{agent_settings}.agents.cli-assistant.v1.model_config.parameters.temperature" in output.err
    assert "private-parameter" not in output.err

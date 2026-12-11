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

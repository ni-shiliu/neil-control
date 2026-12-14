from datetime import UTC, datetime
from dataclasses import replace
import json

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel

from agents.environment import ShellAccess
from common.contracts import AgentRef, NeedsInput, OutgoingResponse, PlanRef
from perception.inputs import CliPayload, IncomingRequest


CLI_AGENT = AgentRef("cli-assistant", "v1")


class FakeRuntime:
    """代替真实构建的 Agent：记录收到的消息并返回固定回复。"""

    def __init__(self, reply="假回复"):
        self.reply = reply
        self.inputs = []
        self.configs = []

    def invoke(self, messages, config=None):
        self.inputs.append(messages)
        self.configs.append(config)
        return {"messages": [AIMessage(content=self.reply)]}


pytestmark = pytest.mark.usefixtures("agent_settings", "published_plan")


def make_request(text="播放周杰伦"):
    return IncomingRequest(
        source="cli",
        principal_id="local:42",
        request_id="request-001",
        received_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        payload=CliPayload(text=text),
    )


def use_fake_runtime(monkeypatch, reply="假回复"):
    runtime = FakeRuntime(reply)
    built = []

    def fake_build(definition, *, system_prompt, shell_access):
        built.append((definition.ref, definition.model_config.model, system_prompt, shell_access))
        return runtime

    # 接收入口通过包里的这个名字构建 Agent，替换它就不会创建真实的模型客户端。
    monkeypatch.setattr("agents.definitions.build_agent", fake_build)
    return runtime, built


def test_agent_uses_the_model_decision_to_reply_or_forward_the_same_request(monkeypatch):
    from agents import definitions
    from agents.decision import RequestDecision
    from agents.entry import receive

    request = make_request("你好，帮我看看这周的工作")
    receipt = OutgoingResponse(request_id=request.request_id, planning=NeedsInput("请提供工作记录。"))
    outcomes = iter([RequestDecision(kind="reply", reply="你好！"), RequestDecision(kind="plan")])
    builds = []
    decisions = []
    forwarded = []

    def build_decider(model, *, system_prompt):
        builds.append((model.model_name, system_prompt))

        def decide(text):
            decisions.append(text)
            return next(outcomes)

        return RunnableLambda(decide)

    def submit(bound_request):
        forwarded.append(bound_request)
        return receipt

    runtime, built = use_fake_runtime(monkeypatch)
    monkeypatch.setattr(definitions, "build_request_decider", build_decider)
    monkeypatch.setattr("task_plan.app.configure_task_entry", lambda **_: submit)
    definitions.configure_agents_entry()

    assert receive(request) == OutgoingResponse(request_id=request.request_id, reply="你好！")
    assert forwarded == []
    assert receive(request) is receipt
    assert forwarded == [replace(request, agent_ref=CLI_AGENT)]
    assert decisions == [request.payload.text, request.payload.text]
    assert builds == [("test-model", "测试提示词 {literal}\n")]
    assert runtime.inputs == built == []


def test_unusable_agent_decision_skips_task_planning(monkeypatch):
    from agents import definitions
    from agents.decision import AgentDecisionError
    from agents.entry import receive

    def invalid_decision(_):
        raise AgentDecisionError("Agent 未返回有效的请求决策。")

    def submit(_):
        pytest.fail("决策无效时不能进入任务规划。")

    monkeypatch.setattr(definitions, "build_request_decider", lambda *args, **kwargs: RunnableLambda(invalid_decision))
    monkeypatch.setattr("task_plan.app.configure_task_entry", lambda **_: submit)
    definitions.configure_agents_entry()

    with pytest.raises(AgentDecisionError, match="有效的请求决策"):
        receive(make_request())


def test_hand_off_executes_the_agent_with_the_published_plan(monkeypatch):
    from agents.definitions import configure_agents_entry
    from agents.entry import receive

    runtime, built = use_fake_runtime(monkeypatch)
    configure_agents_entry()

    response = receive(make_request("写一下本周的周报"))

    assert isinstance(response, OutgoingResponse)
    assert response.planning == PlanRef("task-001", 1)
    assert response.reply == "假回复"
    assert built == [(CLI_AGENT, "test-model", "测试提示词 {literal}\n", ShellAccess.OFF)]
    instruction = runtime.inputs[0]["messages"][0]["content"]
    assert "写一下本周的周报" in instruction
    assert "1. draft：写周报" in instruction
    assert "覆盖所有项目" in instruction
    assert "结论有记录依据" in instruction


def test_the_agent_is_built_once_and_run_for_every_request(monkeypatch):
    from agents.definitions import configure_agents_entry, get_agent
    from agents.entry import receive

    runtime, built = use_fake_runtime(monkeypatch)
    configure_agents_entry()

    assert receive(make_request("第一条")).reply == "假回复"
    assert receive(make_request("第二条")).reply == "假回复"

    assert len(built) == 1
    assert len(runtime.inputs) == 2
    assert get_agent(CLI_AGENT) is runtime


def test_each_request_runs_the_agent_in_its_own_thread(monkeypatch):
    from agents.definitions import configure_agents_entry
    from agents.entry import receive

    runtime, _ = use_fake_runtime(monkeypatch)
    configure_agents_entry()

    receive(make_request("第一条"))
    receive(replace(make_request("第二条"), request_id="request-002"))

    # Agent 带检查点，调用时必须给出会话线程；按请求 ID 区分，请求之间互不串扰。
    assert runtime.configs == [
        {"configurable": {"thread_id": "request-001"}},
        {"configurable": {"thread_id": "request-002"}},
    ]


def test_shell_access_is_read_from_the_env_file(tmp_path, monkeypatch):
    from agents.definitions import configure_agents_entry
    from agents.entry import receive

    _, built = use_fake_runtime(monkeypatch)
    env_file = tmp_path / ".env"
    env_file.write_text("SHELL_ACCESS=confirm\n", encoding="utf-8")
    monkeypatch.setattr("agents.environment.ENV_FILE", env_file)
    configure_agents_entry()

    receive(make_request())

    assert built == [(CLI_AGENT, "test-model", "测试提示词 {literal}\n", ShellAccess.CONFIRM)]


def test_build_uses_the_registered_model_and_prompt_after_the_file_changes(agent_settings, monkeypatch):
    from agents.definitions import configure_agents_entry
    from agents.entry import receive

    _, built = use_fake_runtime(monkeypatch)
    configure_agents_entry(path=agent_settings)
    edited_settings = json.loads(agent_settings.read_text(encoding="utf-8"))
    definition = edited_settings["agents"]["cli-assistant"]["v1"]
    definition["system_prompt"] = "修改后的提示词"
    definition["model_config"]["model"] = "edited-model"
    agent_settings.write_text(json.dumps(edited_settings), encoding="utf-8")

    assert receive(make_request()).reply == "假回复"
    assert receive(make_request("第二条")).reply == "假回复"
    assert built == [(CLI_AGENT, "test-model", "测试提示词 {literal}\n", ShellAccess.OFF)]


def test_failed_reconfiguration_keeps_the_loaded_entry_and_runtime(agent_settings, monkeypatch):
    from agents.definitions import configure_agents_entry, get_agent
    from agents.entry import receive

    runtime, built = use_fake_runtime(monkeypatch)
    configure_agents_entry()
    assert receive(make_request()).reply == "假回复"
    agent_settings.write_text("{}", encoding="utf-8")

    with pytest.raises(ValueError, match="agents.json"):
        configure_agents_entry(path=agent_settings)

    assert receive(make_request()).reply == "假回复"
    assert get_agent(CLI_AGENT) is runtime
    assert len(built) == 1


def test_reply_text_is_joined_when_the_agent_returns_content_blocks(monkeypatch):
    from agents.definitions import configure_agents_entry
    from agents.entry import receive

    runtime, _ = use_fake_runtime(monkeypatch)
    runtime.reply = [{"type": "text", "text": "块回复"}, {"type": "text", "text": "，续"}]
    configure_agents_entry()

    assert receive(make_request()).reply == "块回复，续"


def test_requests_that_cannot_be_executed_are_rejected(monkeypatch):
    from agents.definitions import configure_agents_entry, hand_off_request
    from agents.entry import receive

    use_fake_runtime(monkeypatch)
    configure_agents_entry()

    # 未经感知层绑定的请求直接进入执行口子时，缺少 Agent 版本。
    with pytest.raises(ValueError, match="尚未绑定"):
        hand_off_request(make_request())
    with pytest.raises(ValueError, match="文本"):
        receive(replace(make_request(), payload=CliPayload(text="  ")))


def test_invalid_model_parameters_are_reported_with_the_config_path(agent_settings, monkeypatch):
    from agents.definitions import configure_agents_entry
    from agents.entry import receive

    class ModelArguments(BaseModel):
        temperature: float

    settings = json.loads(agent_settings.read_text(encoding="utf-8"))
    settings["agents"]["cli-assistant"]["v1"]["model_config"]["parameters"] = {"temperature": "private-parameter"}
    agent_settings.write_text(json.dumps(settings), encoding="utf-8")
    monkeypatch.setenv("MODEL_API_KEY", "test-key")
    monkeypatch.setattr("agents.definitions.builder.ChatOpenAI", ModelArguments)
    configure_agents_entry()

    with pytest.raises(ValueError) as failure:
        receive(make_request())

    message = str(failure.value)
    assert f"{agent_settings}.agents.cli-assistant.v1.model_config.parameters.temperature" in message
    assert "private-parameter" not in message

from dataclasses import replace
import json

import pytest
from langchain_core.messages import AIMessage
from langgraph.types import Command

from agents.definition import AgentDefinition, ModelConfig, PromptRef
from common.contracts import AgentRef
from fake_model import FakeModel, reply_text, text_of, tool_call


CLI_AGENT = AgentDefinition(
    ref=AgentRef("cli-assistant", "v1"),
    role="CLI 对话助手",
    model_config=ModelConfig(),
    prompt_ref=PromptRef("cli-assistant-system", "v1"),
)
SYSTEM_PROMPT = "测试提示词 {literal}"


def build(replies, shell_access):
    from agents.definitions.builder import build_agent
    from agents.environment import ShellAccess

    model = FakeModel(messages=iter(replies))
    agent = build_agent(CLI_AGENT, system_prompt=SYSTEM_PROMPT, shell_access=ShellAccess[shell_access], model=model)
    return agent, model


def run(agent, text="你好"):
    return agent.invoke({"messages": [{"role": "user", "content": text}]}, config={"configurable": {"thread_id": "t"}})


def system_prompt(model):
    return text_of(model.first_messages[0].content)


def test_without_shell_access_the_agent_lists_skills_but_cannot_run_commands():
    agent, model = build([AIMessage(content="你好，有什么可以帮你？")], "OFF")

    run(agent)

    # 启动时只列出 skill 的名称和描述，不包含 SKILL.md 的正文。
    assert "music-control" in system_prompt(model)
    assert "execute" not in model.bound_tools
    assert "read_file" in model.bound_tools


def test_the_agent_uses_the_registered_system_prompt():

    agent, model = build([AIMessage(content="好的")], "OFF")

    run(agent)

    assert SYSTEM_PROMPT in system_prompt(model)


def test_in_confirm_mode_a_command_waits_for_approval():
    agent, _ = build([tool_call("execute", {"command": "echo approved-output"}, "c1"), AIMessage(content="完成")], "CONFIRM")

    result = run(agent)

    request = result["__interrupt__"][0].value["action_requests"][0]
    assert request["args"]["command"] == "echo approved-output"
    resumed = agent.invoke(Command(resume={"decisions": [{"type": "approve"}]}), config={"configurable": {"thread_id": "t"}})
    tool_messages = [message for message in resumed["messages"] if message.type == "tool"]
    assert any("approved-output" in str(message.content) for message in tool_messages)


def test_in_confirm_mode_a_rejected_command_is_not_executed(tmp_path):
    marker = tmp_path / "marker"
    agent, _ = build([tool_call("execute", {"command": f"touch {marker}"}, "c1"), AIMessage(content="好的，不执行。")], "CONFIRM")
    config = {"configurable": {"thread_id": "t"}}

    result = run(agent)
    resumed = agent.invoke(Command(resume={"decisions": [{"type": "reject"}]}), config=config)

    assert not marker.exists()
    assert any("rejected" in str(message.content) for message in resumed["messages"] if message.type == "tool")
    assert reply_text(resumed) == "好的，不执行。"


def test_in_auto_mode_a_command_runs_without_asking():
    agent, _ = build([tool_call("execute", {"command": "echo auto-output"}, "c1"), AIMessage(content="完成")], "AUTO")

    result = run(agent)

    assert "__interrupt__" not in result
    assert any("auto-output" in str(message.content) for message in result["messages"] if message.type == "tool")


def test_inputs_in_the_same_thread_share_one_conversation():
    agent, model = build([AIMessage(content="第一句回复"), AIMessage(content="第二句回复")], "OFF")
    config = {"configurable": {"thread_id": "same"}}

    agent.invoke({"messages": [{"role": "user", "content": "第一句"}]}, config=config)
    agent.invoke({"messages": [{"role": "user", "content": "第二句"}]}, config=config)

    # 第二次调用时，模型看到的消息从 2 条增加到 4 条，说明前面的对话被保留。
    assert model.message_counts == [2, 4]


def test_the_model_client_is_created_from_the_settings_file(agent_settings, monkeypatch):
    from agents.definitions.builder import build_agent
    from agents.definitions.settings import load_agents
    from agents.environment import ShellAccess

    created = []
    settings = json.loads(agent_settings.read_text(encoding="utf-8"))
    settings["agents"]["cli-assistant"]["v1"]["model_config"] = {
        "model": "qwen-max",
        "base_url": "https://dashscope.example/v1",
        "parameters": {"temperature": 0.2, "timeout": 30, "max_completion_tokens": 512},
        "api_key_env": "DASHSCOPE_API_KEY",
    }
    agent_settings.write_text(json.dumps(settings), encoding="utf-8")
    catalog, routes = load_agents(agent_settings)
    definition = catalog.get(routes["cli"])
    monkeypatch.setattr(
        "agents.definitions.builder.ChatOpenAI",
        lambda **kwargs: created.append(kwargs) or FakeModel(messages=iter([AIMessage(content="好的")])),
    )
    monkeypatch.setenv("DASHSCOPE_API_KEY", "dashscope-key")

    build_agent(definition, system_prompt=catalog.get_prompt(definition.prompt_ref).text, shell_access=ShellAccess.OFF)

    assert created == [
        {
            "model": "qwen-max",
            "api_key": "dashscope-key",
            "base_url": "https://dashscope.example/v1",
            "temperature": 0.2,
            "timeout": 30,
            "max_completion_tokens": 512,
        }
    ]


def test_without_a_model_key_the_error_names_the_variable(monkeypatch):
    from agents.definitions.builder import build_agent
    from agents.environment import ShellAccess

    monkeypatch.setattr("agents.definitions.builder.load_environment", lambda: None)
    monkeypatch.delenv("CUSTOM_MODEL_KEY", raising=False)
    definition = replace(CLI_AGENT, model_config=ModelConfig(api_key_env="CUSTOM_MODEL_KEY"))

    with pytest.raises(RuntimeError, match="CUSTOM_MODEL_KEY"):
        build_agent(definition, system_prompt=SYSTEM_PROMPT, shell_access=ShellAccess.OFF)

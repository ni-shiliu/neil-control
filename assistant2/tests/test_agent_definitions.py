from datetime import UTC, datetime
import json

import pytest
from langchain_core.messages import AIMessage

from agents.definition import ModelConfig, PromptRef
from common.contracts import AgentRef
from perception.inputs import CliPayload, IncomingRequest


pytestmark = pytest.mark.usefixtures("agent_settings")


def make_request(source="cli"):
    return IncomingRequest(
        source=source,
        principal_id="local:42",
        request_id="request-001",
        received_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        payload=CliPayload(text="  你好  "),
    )


def test_cli_agent_is_loaded_with_its_prompt_and_receives_its_source(monkeypatch):
    from agents.definitions import load_agents

    monkeypatch.setenv("MODEL_API_KEY", "secret-key-for-test")
    catalog, routes = load_agents()

    ref = AgentRef("cli-assistant", "v1")
    assert routes == {"cli": ref}
    assert catalog.require_selectable(ref) == ref
    definition = catalog.get(ref)
    assert definition.role == "CLI 对话助手"
    assert definition.model_config == ModelConfig(model="test-model")
    assert definition.prompt_ref == PromptRef("cli-assistant-system", "v1")
    assert catalog.get_prompt(definition.prompt_ref).text == "测试提示词 {literal}\n"
    assert "secret-key-for-test" not in repr(definition)


def test_agent_added_to_json_is_loaded_and_routed(agent_settings, published_plan, monkeypatch):
    from agents.definitions import configure_agents_entry
    from agents.entry import receive

    settings = json.loads(agent_settings.read_text(encoding="utf-8"))
    settings["agents"]["cron-added"] = {"v1": {"role": "定时任务助手", "system_prompt": "处理定时任务。"}}
    settings["routes"]["cron"] = {"agent_id": "cron-added", "version": "v1"}
    agent_settings.write_text(json.dumps(settings), encoding="utf-8")

    built = []

    def build(definition, *, system_prompt, shell_access):
        built.append((definition.ref, definition.model_config, system_prompt))
        return type("Agent", (), {"invoke": lambda self, messages, config=None: {"messages": [AIMessage(content="定时助手回复")]}})()

    monkeypatch.setattr("agents.definitions.build_agent", build)
    configure_agents_entry()

    assert receive(make_request(source="cron")).reply == "定时助手回复"
    assert built == [(AgentRef("cron-added", "v1"), ModelConfig(), "处理定时任务。")]


def test_configuration_can_retry_after_the_file_is_fixed(agent_settings, published_plan, monkeypatch):
    from agents.definitions import configure_agents_entry
    from agents.entry import receive

    config = agent_settings.read_text(encoding="utf-8")
    agent_settings.write_text("{}", encoding="utf-8")
    built = []

    def build(definition, *, system_prompt, shell_access):
        built.append(definition.ref)
        return type("Agent", (), {"invoke": lambda self, messages, config=None: {"messages": [AIMessage(content="助手回复")]}})()

    monkeypatch.setattr("agents.definitions.build_agent", build)

    # 配置失败不发布入口，也不构建任何 Agent。
    with pytest.raises(ValueError, match="agents.json"):
        configure_agents_entry()
    assert built == []

    agent_settings.write_text(config, encoding="utf-8")
    configure_agents_entry()
    assert receive(make_request()).reply == "助手回复"
    assert built == [AgentRef("cli-assistant", "v1")]


def test_source_without_an_agent_is_rejected_instead_of_using_another_agent():
    from agents.entry import AgentSourceNotConfiguredError, receive

    with pytest.raises(AgentSourceNotConfiguredError, match="cron"):
        receive(make_request(source="cron"))

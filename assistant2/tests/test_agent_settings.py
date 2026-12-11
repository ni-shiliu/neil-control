import json

import pytest

from agents.definition import ModelConfig
from common.contracts import AgentRef


def test_load_agents_keeps_old_versions_and_routes_new_requests(tmp_path):
    from agents.definitions.settings import load_agents

    path = tmp_path / "agents.json"
    path.write_text(json.dumps({
        "agents": {"cli-assistant": {
            "v1": {"role": "旧助手", "system_prompt": "  旧提示词 {name}\n", "enabled": False},
            "v2": {
                "role": "新助手", "system_prompt": "新提示词",
                "model_config": {"model": "new-model", "parameters": {"timeout": 30, "max_completion_tokens": 512}},
            },
        }},
        "routes": {"cli": {"agent_id": "cli-assistant", "version": "v2"}},
    }), encoding="utf-8")

    catalog, routes = load_agents(path)

    new_ref = AgentRef("cli-assistant", "v2")
    assert routes == {"cli": new_ref}
    assert catalog.require_selectable(new_ref) == new_ref
    assert catalog.get(new_ref).model_config == ModelConfig(
        model="new-model", parameters={"timeout": 30, "max_completion_tokens": 512},
    )
    old = catalog.get(AgentRef("cli-assistant", "v1"))
    assert old.model_config == ModelConfig()
    message, = catalog.load_prompt(old.prompt_ref).format_messages()
    assert message.content == "  旧提示词 {name}\n"


@pytest.mark.parametrize(("content", "field"), [
    (None, "不存在"),
    ('{"cli-assistant":{"model":"old-model"}}', "agents.*routes"),
    ('{broken', "JSON"),
    ('{"agents": NaN, "routes": {}}', "JSON.*非法数值"),
    ('{"agents":{"a":{"v1":{},"v1":{}}},"routes":{}}', "重复.*v1"),
    ('{"agents":{},"routes":{"cli":{},"cli":{}}}', "重复.*cli"),
    ('{"agents":{"a":{"v1":{"promt":"value"}}},"routes":{}}', r"agents\.a\.v1\.promt"),
    ('{"agents":{"a":{"v1":{"role":"role","system_prompt":"   "}}},"routes":{}}', "system_prompt"),
    ('{"agents":{"a":{"v1":{"role":"role","system_prompt":"prompt","enabled":1}}},"routes":{}}', "enabled"),
    ('{"agents":{"a":{"v1":{"role":"role","system_prompt":"prompt"}}},'
     '"routes":{"cli":{"agent_id":"a","version":"v2"}}}', r"routes\.cli.*不存在"),
    ('{"agents":{"a":{"v1":{"role":"role","system_prompt":"prompt","enabled":false}}},'
     '"routes":{"cli":{"agent_id":"a","version":"v1"}}}', r"routes\.cli.*停用"),
])
def test_invalid_configuration_names_the_file_and_field(tmp_path, content, field):
    from agents.definitions.settings import load_agents

    path = tmp_path / "agents.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError, match=f"agents.json.*{field}"):
        load_agents(path)


@pytest.mark.parametrize("parameters", [
    {"api_key": "synthetic-secret"},
    {"openai_api_key": "synthetic-secret"},
    {"default_headers": {"Authorization": "synthetic-secret"}},
    {"model_kwargs": {"api_key": "synthetic-secret"}},
    {"timeout": 30, "request_timeout": 45},
    {"max_tokens": 512, "max_completion_tokens": 256},
])
def test_rejects_client_settings_and_duplicate_parameter_aliases(tmp_path, parameters):
    from agents.definitions.settings import load_agents

    path = tmp_path / "agents.json"
    path.write_text(json.dumps({
        "agents": {"a": {"v1": {
            "role": "role", "system_prompt": "prompt", "model_config": {"parameters": parameters},
        }}},
        "routes": {},
    }), encoding="utf-8")

    with pytest.raises(ValueError, match=r"agents\.a\.v1\.model_config\.parameters") as error:
        load_agents(path)
    assert "synthetic-secret" not in str(error.value)

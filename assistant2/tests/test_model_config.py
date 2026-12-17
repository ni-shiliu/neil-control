import pytest

from agents.definition import ModelConfig
from agents.model_config import MissingModelApiKeyError, parse_model_config, resolve_api_key


LOCATION = "agents.json.agents.cli-assistant.v1.model_config"


def test_empty_model_config_uses_all_defaults():
    assert parse_model_config({}, location=LOCATION) == ModelConfig()


def test_model_fields_from_the_json_override_defaults():
    config = parse_model_config({
        "model": " qwen-max ",
        "base_url": " https://dashscope.example/v1 ",
        "parameters": {"temperature": 0.3, "max_tokens": 512, "timeout": 30},
        "api_key_env": " DASHSCOPE_API_KEY ",
    }, location=LOCATION)

    assert config == ModelConfig(
        model="qwen-max",
        base_url="https://dashscope.example/v1",
        parameters={"temperature": 0.3, "max_tokens": 512, "timeout": 30},
        api_key_env="DASHSCOPE_API_KEY",
    )


@pytest.mark.parametrize(("value", "field"), [
    (None, "model_config"),
    ({"baseUrl": "https://example.invalid"}, "baseUrl"),
    ({"model": 42}, "model"),
    ({"parameters": [1, 2]}, "parameters"),
    ({"parameters": {"temperatur": 0.2}}, "temperatur"),
    ({"api_key_env": ""}, "api_key_env"),
    ({"api_key": "secret"}, "api_key"),
])
def test_invalid_model_fields_name_their_location(value, field):
    with pytest.raises(ValueError, match=rf"cli-assistant.*{field}"):
        parse_model_config(value, location=LOCATION)


def test_the_api_key_is_read_from_the_configured_variable(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "dashscope-key")
    assert resolve_api_key(ModelConfig(api_key_env="DASHSCOPE_API_KEY")) == "dashscope-key"


@pytest.mark.parametrize("api_key", [None, "   "])
def test_a_missing_or_blank_api_key_names_the_variable(monkeypatch, api_key):
    if api_key is None:
        monkeypatch.delenv("CUSTOM_MODEL_KEY", raising=False)
    else:
        monkeypatch.setenv("CUSTOM_MODEL_KEY", api_key)

    with pytest.raises(MissingModelApiKeyError, match="CUSTOM_MODEL_KEY"):
        resolve_api_key(ModelConfig(api_key_env="CUSTOM_MODEL_KEY"))

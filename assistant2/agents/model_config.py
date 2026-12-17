"""解析模型配置，并按指定的环境变量名读取接口密钥。"""

import os

from agents.definition import ModelConfig


CALL_PARAMETERS = frozenset({
    "temperature", "top_p", "max_tokens", "max_completion_tokens", "timeout",
    "request_timeout", "max_retries", "frequency_penalty", "presence_penalty", "seed",
})
PARAMETER_ALIASES = (("max_tokens", "max_completion_tokens"), ("timeout", "request_timeout"))


class MissingModelApiKeyError(RuntimeError):
    """开始初始化客户端时，配置指定的密钥为空。"""


class ModelClientConfigurationError(ValueError):
    """模型客户端无法接受登记的配置。"""


def parse_model_config(value: object, *, location: str) -> ModelConfig:
    """校验嵌套模型配置，省略的字段使用 ModelConfig 的默认值。"""
    if not isinstance(value, dict):
        raise ValueError(f"{location} 必须是 JSON 对象。")

    text_fields = ("model", "base_url", "api_key_env")
    overrides: dict[str, str] = {}
    for name, setting in value.items():
        if name == "parameters":
            continue
        if name not in text_fields:
            raise ValueError(f"{location}.{name} 是未知字段。")
        if not isinstance(setting, str) or not setting.strip():
            raise ValueError(f"{location}.{name} 必须是非空字符串。")
        overrides[name] = setting.strip()

    parameter_location = f"{location}.parameters"
    parameters = value.get("parameters", {})
    if not isinstance(parameters, dict):
        raise ValueError(f"{parameter_location} 必须是 JSON 对象。")
    # 只接受已开放的模型调用参数，客户端配置和凭据使用各自的入口。
    for name in parameters:
        if name not in CALL_PARAMETERS:
            raise ValueError(f"{parameter_location}.{name} 是未知调用参数。")
    for first, second in PARAMETER_ALIASES:
        if first in parameters and second in parameters:
            raise ValueError(f"{parameter_location} 不能同时配置 {first} 和 {second}。")

    return ModelConfig(parameters=parameters.copy(), **overrides)


def resolve_api_key(config: ModelConfig) -> str:
    """按配置指定的变量名读取接口密钥，没有设置时报错并写明变量名。"""
    api_key = os.environ.get(config.api_key_env, "").strip()
    if not api_key:
        raise MissingModelApiKeyError(f"未配置模型密钥：请设置环境变量 {config.api_key_env}")
    return api_key

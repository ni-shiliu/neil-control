"""从已登记的配置构建 Deep Agents 运行实例。"""

import os
from pathlib import Path

from deepagents import create_deep_agent
from deepagents.backends.local_shell import LocalShellBackend
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError

from agents.definition import AgentDefinition, ModelConfig
from agents.environment import ShellAccess, load_environment
from agents.model_config import PARAMETER_ALIASES, resolve_api_key
from agents.skill_sources import build_skill_backend, skill_directories

# 本文件位于 assistant2/agents/definitions/ 下，向上四级是仓库根目录。
WORK_DIR = Path(__file__).resolve().parents[3]


class ModelClientConfigurationError(ValueError):
    """模型客户端无法接受登记的配置。"""


def _model_error_field(error: ValidationError, config: ModelConfig) -> str:
    # 只提取已知字段名，客户端的错误详情可能包含输入值或密钥。
    fields = {
        "model": ".model",
        "model_name": ".model",
        "base_url": ".base_url",
        "openai_api_base": ".base_url",
        "api_key": ".api_key_env",
        "openai_api_key": ".api_key_env",
    }
    fields.update({name: f".parameters.{name}" for name in config.parameters})
    for first, second in PARAMETER_ALIASES:
        if first in fields:
            fields[second] = fields[first]
        elif second in fields:
            fields[first] = fields[second]

    details = error.errors(include_input=False, include_context=False, include_url=False)
    for detail in details:
        location = detail["loc"]
        if location and location[0] in fields:
            return fields[location[0]]
    return ""


def build_model_client(definition: AgentDefinition, *, max_retries: int | None = None) -> ChatOpenAI:
    """按已登记的版本创建聊天模型客户端。"""
    load_environment()
    model_config = definition.model_config
    # 密钥只在创建客户端时读取，调用参数的覆盖也只影响本次创建。
    api_key = resolve_api_key(model_config)
    parameters = dict(model_config.parameters)
    if max_retries is not None:
        parameters["max_retries"] = max_retries
    try:
        return ChatOpenAI(
            model=model_config.model,
            api_key=api_key,
            base_url=model_config.base_url,
            **parameters,
        )
    except ValidationError as error:
        ref = definition.ref
        field = _model_error_field(error, model_config)
        raise ModelClientConfigurationError(
            f"agents.{ref.agent_id}.{ref.version}.model_config{field} 未通过模型客户端校验。"
        ) from None


def build_agent(definition: AgentDefinition, *, system_prompt: str, shell_access: ShellAccess, model=None):
    """使用同一版本的模型配置和提示词构建 Agent。"""
    if model is None:
        model = build_model_client(definition)

    directories = skill_directories()
    default = None
    if shell_access is not ShellAccess.OFF:
        # 启用后命令以当前用户身份在本机执行，没有隔离，由 SHELL_ACCESS 决定是否逐条审批。
        default = LocalShellBackend(root_dir=str(WORK_DIR), virtual_mode=True, env={"PATH": os.environ["PATH"]})

    options = {}
    if directories:
        options["skills"] = [mount for mount, _ in directories]
    if shell_access is ShellAccess.CONFIRM:
        options["interrupt_on"] = {"execute": True}

    return create_deep_agent(
        model=model,
        system_prompt=system_prompt,
        name=definition.ref.agent_id,
        backend=build_skill_backend(directories, default=default),
        checkpointer=InMemorySaver(),
        **options,
    )

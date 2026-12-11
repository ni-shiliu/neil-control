"""保存 Agent、模型、提示词和 Skill 的版本配置。"""

from dataclasses import dataclass, field

from common.contracts import AgentRef


@dataclass(frozen=True)
class ModelConfig:
    model: str = "deepseek-chat"
    base_url: str = "https://api.deepseek.com"
    parameters: dict[str, object] = field(default_factory=dict)
    # 保存接口密钥的环境变量名，这里只写变量名，不写密钥。
    api_key_env: str = "MODEL_API_KEY"


@dataclass(frozen=True)
class PromptRef:
    prompt_id: str
    version: str


@dataclass(frozen=True)
class PromptDefinition:
    ref: PromptRef
    text: str


@dataclass(frozen=True)
class SkillRef:
    skill_id: str
    version: str


@dataclass(frozen=True)
class AgentDefinition:
    ref: AgentRef
    role: str
    model_config: ModelConfig
    prompt_ref: PromptRef
    knowledge_scopes: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    skill_refs: tuple[SkillRef, ...] = ()
    middleware_refs: tuple[str, ...] = ()
    response_format_ref: str | None = None

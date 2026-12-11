"""读取 Agent 配置并建立版本注册表和来源路由。"""

import json
from pathlib import Path

from agents.catalog import AgentCatalog, AgentDisabledError, AgentNotFoundError
from agents.definition import AgentDefinition, PromptDefinition, PromptRef
from agents.model_config import parse_model_config
from common.contracts import AgentRef


SETTINGS_FILE = Path(__file__).resolve().parents[2] / "agents.json"


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复的键 {key}。")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise ValueError("JSON 包含非法数值常量。")


def _read_settings(path: Path) -> object:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ValueError(f"配置文件 {path} 不存在。") from None
    except (OSError, UnicodeError):
        raise ValueError(f"无法以 UTF-8 读取配置文件 {path}。") from None

    try:
        return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except json.JSONDecodeError as error:
        raise ValueError(f"配置文件 {path} 第 {error.lineno} 行第 {error.colno} 列不是合法的 JSON。") from None
    except ValueError as error:
        raise ValueError(f"配置文件 {path}：{error}") from None


def _object(value: object, location: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{location} 必须是 JSON 对象。")
    return value


def _check_fields(
    fields: dict[str, object], location: str, *, required: tuple[str, ...], optional: tuple[str, ...] = ()
) -> None:
    missing = [field for field in required if field not in fields]
    for field in fields:
        if field not in required and field not in optional:
            missing_hint = f"，缺少字段 {', '.join(missing)}" if missing else ""
            raise ValueError(f"{location}.{field} 是未知字段{missing_hint}。")
    if missing:
        raise ValueError(f"{location} 缺少字段 {', '.join(missing)}。")


def _text(value: object, location: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{location} 必须是非空字符串。")
    return value


def _identifier(value: object, location: str) -> str:
    identifier = _text(value, location)
    if identifier != identifier.strip():
        raise ValueError(f"{location} 的标识不能包含首尾空白。")
    return identifier


def _parse_definition(
    ref: AgentRef, value: object, location: str
) -> tuple[AgentDefinition, PromptDefinition, bool]:
    fields = _object(value, location)
    _check_fields(fields, location, required=("role", "system_prompt"), optional=("enabled", "model_config"))
    role = _text(fields["role"], f"{location}.role")
    prompt_text = _text(fields["system_prompt"], f"{location}.system_prompt")
    enabled = fields.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"{location}.enabled 必须是布尔值。")

    config = parse_model_config(fields.get("model_config", {}), location=f"{location}.model_config")
    # 提示词版本跟随 Agent 版本，读取正文时保留原始字符。
    prompt_ref = PromptRef(prompt_id=f"{ref.agent_id}-system", version=ref.version)
    definition = AgentDefinition(ref=ref, role=role, model_config=config, prompt_ref=prompt_ref)
    return definition, PromptDefinition(ref=prompt_ref, text=prompt_text), enabled


def _parse_routes(value: object, location: str, catalog: AgentCatalog) -> dict[str, AgentRef]:
    routes: dict[str, AgentRef] = {}
    for source, target in _object(value, location).items():
        route_location = f"{location}.{source}"
        _identifier(source, route_location)
        fields = _object(target, route_location)
        _check_fields(fields, route_location, required=("agent_id", "version"))
        ref = AgentRef(
            agent_id=_identifier(fields["agent_id"], f"{route_location}.agent_id"),
            version=_identifier(fields["version"], f"{route_location}.version"),
        )
        try:
            routes[source] = catalog.require_selectable(ref)
        except AgentNotFoundError:
            raise ValueError(f"{route_location} 指向的 Agent 版本不存在。") from None
        except AgentDisabledError:
            raise ValueError(f"{route_location} 指向的 Agent 版本已停用。") from None
    return routes


def load_agents(path: Path | None = None) -> tuple[AgentCatalog, dict[str, AgentRef]]:
    """从同一份 JSON 构造注册表和路由，验证通过后一起返回。"""
    path = SETTINGS_FILE if path is None else path
    location = f"配置文件 {path}"
    settings = _object(_read_settings(path), location)
    _check_fields(settings, location, required=("agents", "routes"))
    agents = _object(settings["agents"], f"{location}.agents")
    if not agents:
        raise ValueError(f"{location}.agents 至少需要一个 Agent。")

    definitions: list[AgentDefinition] = []
    prompts: list[PromptDefinition] = []
    selectable_refs: list[AgentRef] = []
    for agent_id, data in agents.items():
        agent_location = f"{location}.agents.{agent_id}"
        _identifier(agent_id, agent_location)
        versions = _object(data, agent_location)
        if not versions:
            raise ValueError(f"{agent_location} 至少需要一个版本。")
        for version, value in versions.items():
            version_location = f"{agent_location}.{version}"
            _identifier(version, version_location)
            ref = AgentRef(agent_id, version)
            definition, prompt, enabled = _parse_definition(ref, value, version_location)
            definitions.append(definition)
            prompts.append(prompt)
            if enabled:
                selectable_refs.append(ref)

    catalog = AgentCatalog(definitions=definitions, prompts=prompts, selectable_refs=selectable_refs)
    return catalog, _parse_routes(settings["routes"], f"{location}.routes", catalog)

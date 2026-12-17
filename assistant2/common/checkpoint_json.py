"""将检查点状态编码为可直接查询的 JSON，仅恢复已登记的类型。"""

import json
from dataclasses import fields, is_dataclass
from datetime import datetime, timedelta
from uuid import UUID

from langchain_core.messages import AIMessage, ChatMessage, FunctionMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.types import Command, Interrupt, Send, TimeoutPolicy
from pydantic import BaseModel

from common.contracts import AgentRef, NeedsInput, OutgoingResponse, PlanRef, RunApproval, WorkOrder


_COMMON_TYPES = (
    AIMessage, ChatMessage, FunctionMessage, HumanMessage, SystemMessage, ToolMessage,
    Command, Interrupt, Send, TimeoutPolicy, AgentRef, NeedsInput, OutgoingResponse, PlanRef, RunApproval, WorkOrder,
)
_TYPE = "$checkpoint_type"
_VALUE = "value"
_CONTAINERS = {"tuple": tuple, "set": set, "frozenset": frozenset}


def _tag(name: str, value: object) -> dict:
    return {_TYPE: name, _VALUE: value}


class CheckpointJsonSerializer:
    def __init__(self, state_types: tuple[type, ...] = ()) -> None:
        self._types = {cls.__name__: cls for cls in (*_COMMON_TYPES, *state_types)}

    def dumps_typed(self, value: object) -> tuple[str, bytes]:
        encoded = json.dumps(self._encode(value), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return "json-v1", encoded.encode("utf-8")

    def loads_typed(self, data: tuple[str, bytes | str]):
        kind, value = data
        if kind != "json-v1":
            raise ValueError("此检查点需要使用 JSON 文本格式。")
        return json.loads(value, object_hook=self._decode_tag)

    def _encode(self, value: object):
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, dict):
            if _TYPE in value or any(not isinstance(key, str) for key in value):
                return _tag("mapping", [[self._encode(key), self._encode(item)] for key, item in value.items()])
            return {key: self._encode(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._encode(item) for item in value]
        if type(value) in _CONTAINERS.values():
            return _tag(type(value).__name__, [self._encode(item) for item in value])
        if isinstance(value, datetime):
            return _tag("datetime", value.isoformat())
        if isinstance(value, timedelta):
            return _tag("timedelta", [value.days, value.seconds, value.microseconds])
        if isinstance(value, UUID):
            return _tag("UUID", str(value))
        cls = type(value)
        if self._types.get(cls.__name__) is not cls:
            raise TypeError(f"检查点类型无法写入 JSON 文本：{cls.__name__}")
        if isinstance(value, BaseModel):
            data = value.model_dump(mode="python", round_trip=True)
        elif isinstance(value, Send):
            data = {"node": value.node, "arg": value.arg, "timeout": value.timeout}
        else:
            data = {field.name: getattr(value, field.name) for field in fields(value)}
        return _tag(cls.__name__, self._encode(data))

    def _decode_tag(self, value: dict):
        if _TYPE not in value:
            return value
        name, payload = value[_TYPE], value[_VALUE]
        if name in _CONTAINERS:
            return _CONTAINERS[name](payload)
        if name == "mapping":
            return dict(payload)
        if name == "datetime":
            return datetime.fromisoformat(payload)
        if name == "timedelta":
            return timedelta(*payload)
        if name == "UUID":
            return UUID(payload)
        cls = self._types.get(name)
        if cls is None:
            raise ValueError(f"未知检查点类型：{name}")
        if issubclass(cls, BaseModel):
            return cls.model_validate(payload)
        return cls(**payload)

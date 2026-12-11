from typing import Any

from langchain_core.language_models import fake_chat_models
from langchain_core.messages import AIMessage
from pydantic import PrivateAttr


class FakeModel(fake_chat_models.GenericFakeChatModel):
    """按给定顺序回复，并记录绑定过的工具名和每次收到的消息数量。"""

    _bound_tools: PrivateAttr[list[str]] = PrivateAttr(default_factory=list)
    _first_messages: PrivateAttr[list[Any]] = PrivateAttr(default_factory=list)
    _message_counts: PrivateAttr[list[int]] = PrivateAttr(default_factory=list)

    @property
    def bound_tools(self) -> list[str]:
        return self._bound_tools

    @property
    def first_messages(self) -> list[Any]:
        return self._first_messages

    @property
    def message_counts(self) -> list[int]:
        return self._message_counts

    def bind_tools(self, tools: Any, **kwargs: Any) -> "FakeModel":
        self._bound_tools = [tool["name"] if isinstance(tool, dict) else tool.name for tool in tools]
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._message_counts.append(len(messages))
        if not self._first_messages:
            self._first_messages = list(messages)
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def tool_call(name: str, args: dict, call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def text_of(content) -> str:
    """消息内容可以是字符串，也可以是由多个文本段组成的列表。"""
    if isinstance(content, str):
        return content
    return "".join(part.get("text", "") for part in content)


def reply_text(result: dict) -> str:
    return text_of(result["messages"][-1].content)

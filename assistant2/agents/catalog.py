"""管理已发布的 Agent 和提示词版本。"""

from collections.abc import Iterable
from copy import deepcopy

from langchain_core.messages import SystemMessage
from langchain_core.prompts import ChatPromptTemplate

from agents.definition import AgentDefinition, PromptDefinition, PromptRef
from common.contracts import AgentRef


class AgentNotFoundError(LookupError):
    pass


class AgentDisabledError(LookupError):
    pass


class AgentCatalog:
    def __init__(
        self,
        *,
        definitions: Iterable[AgentDefinition],
        prompts: Iterable[PromptDefinition],
        selectable_refs: Iterable[AgentRef],
    ) -> None:
        self._prompts: dict[PromptRef, PromptDefinition] = {}
        for prompt in prompts:
            if prompt.ref in self._prompts:
                raise ValueError(f"重复的提示词版本：{prompt.ref}")
            self._prompts[prompt.ref] = prompt

        self._definitions: dict[AgentRef, AgentDefinition] = {}
        for definition in definitions:
            if definition.ref in self._definitions:
                raise ValueError(f"重复的 Agent 版本：{definition.ref}")
            if definition.prompt_ref not in self._prompts:
                raise ValueError(f"提示词版本不存在：{definition.prompt_ref}")
            # 模型参数可能含有可变对象，注册时保存该版本的独立副本。
            self._definitions[definition.ref] = deepcopy(definition)

        self._selectable_refs = frozenset(selectable_refs)

    def get(self, ref: AgentRef) -> AgentDefinition:
        try:
            definition = self._definitions[ref]
        except KeyError:
            raise AgentNotFoundError(f"Agent 版本不存在：{ref}") from None
        return deepcopy(definition)

    def require_selectable(self, ref: AgentRef) -> AgentRef:
        if ref not in self._definitions:
            raise AgentNotFoundError(f"Agent 版本不存在：{ref}")
        if ref not in self._selectable_refs:
            raise AgentDisabledError(f"Agent 版本已停用：{ref}")
        return ref

    def get_prompt(self, ref: PromptRef) -> PromptDefinition:
        try:
            return self._prompts[ref]
        except KeyError:
            raise LookupError(f"提示词版本不存在：{ref}") from None

    def load_prompt(self, ref: PromptRef) -> ChatPromptTemplate:
        prompt = self.get_prompt(ref)
        return ChatPromptTemplate.from_messages([SystemMessage(content=prompt.text)])

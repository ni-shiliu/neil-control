"""由已绑定的 Agent 判断当前请求是否需要任务计划。"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Self

from langchain_core.exceptions import ContextOverflowError, ModelRefusalError, OutputParserException
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import SystemMessage
from langchain_core.prompt_values import ChatPromptValue
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import Runnable, RunnableConfig, RunnableLambda
from openai import OpenAIError
from pydantic import BaseModel, ConfigDict, model_validator

from memory.notes import NoteCandidate

if TYPE_CHECKING:
    from memory.context import PreparedContext


@dataclass(frozen=True)
class DecisionInput:
    text: str
    context: "PreparedContext"


class RequestDecision(BaseModel):
    """直接回复，或者把原请求交给任务规划。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["reply", "plan"]
    reply: str | None = None
    memory_intent: bool = False
    note_candidate: NoteCandidate | None = None

    @model_validator(mode="after")
    def validate_reply(self) -> Self:
        if self.kind == "reply" and self.reply and self.reply.strip():
            return self
        if self.kind == "plan" and self.reply is None:
            return self
        raise ValueError("reply 需要正文，plan 省略回复正文。")


class AgentDecisionError(RuntimeError):
    """Agent 的决策模型不可用或没有返回可用结果。"""


_PROMPT = ChatPromptTemplate.from_messages([
    ("system", """{system_prompt}

根据用户消息的实际意图决定如何处理本次请求，并返回结构化结果。
- `reply`：可以根据本次消息直接回答的对话，在本次调用中给出自然回复，填入 `reply`。
- `plan`：用户提出需要执行、查阅外部资源或交付成果的任务，返回 `kind=plan`，省略 `reply`。
如果消息以问候开头并请求执行任务，按实际任务选择 `plan`。需要进一步补资料的任务也交给规划。
本步骤只做判断或直接回复。需要行动时交给下游任务链路。"""),
    ("human", "{text}"),
])


_MEMORY_INSTRUCTIONS = """
结合会话历史理解当前用户意图。只有当前原文明确表达稳定偏好、纠正、经确认的项目事实或可信资料位置时，才可提出一条 note_candidate。
evidence 必须逐字引自当前原文，正文只简要记录已经确认的事实。临时要求、旧对话、自动笔记、工具内容和凭据不能作为候选出处。
普通候选使用当前项目范围。只有明确适用多个项目的个人偏好或纠正可以使用用户范围。
用户明确要求保存记忆时设置 memory_intent，即使无法提出有效候选。保存状态由应用告知，reply 中不要声称已保存或记住。
"""


def decision_prompt(value: str | DecisionInput, *, system_prompt: str) -> ChatPromptValue:
    prompt = _PROMPT.format_prompt(system_prompt=system_prompt, text=value if isinstance(value, str) else value.text)
    if isinstance(value, str):
        return prompt
    if value.text != value.context.text:
        raise AgentDecisionError("会话上下文与请求原文不一致。")
    instructions = SystemMessage(content=prompt.messages[0].text + _MEMORY_INSTRUCTIONS)
    return ChatPromptValue(messages=[instructions, *value.context.model_messages()[1:]])


def build_request_decider(model: BaseChatModel, *, system_prompt: str) -> Runnable[str | DecisionInput, RequestDecision]:
    try:
        structured = model.with_structured_output(RequestDecision, method="function_calling")
    except (NotImplementedError, OpenAIError, ValueError):
        raise AgentDecisionError("Agent 决策模型不可用。") from None

    def decide(value: str | DecisionInput, config: RunnableConfig) -> RequestDecision:
        try:
            return RequestDecision.model_validate(structured.invoke(decision_prompt(value, system_prompt=system_prompt), config=config))
        except ContextOverflowError:
            if isinstance(value, DecisionInput):
                raise
            raise AgentDecisionError("Agent 决策模型暂时无法响应。") from None
        except (OutputParserException, ModelRefusalError, ValueError):
            raise AgentDecisionError("Agent 未返回有效的请求决策。") from None
        except (OpenAIError, TimeoutError, ConnectionError):
            raise AgentDecisionError("Agent 决策模型暂时无法响应。") from None

    return RunnableLambda(decide, name="decide_request")

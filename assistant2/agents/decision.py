"""由已绑定的 Agent 判断当前请求是否需要任务计划。"""

from typing import Literal, Self

from langchain_core.exceptions import ModelRefusalError, OutputParserException
from langchain_core.language_models import BaseChatModel
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import Runnable, RunnableLambda
from openai import OpenAIError
from pydantic import BaseModel, ConfigDict, model_validator


class RequestDecision(BaseModel):
    """直接回复，或者把原请求交给任务规划。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["reply", "plan"]
    reply: str | None = None

    @model_validator(mode="after")
    def validate_reply(self) -> Self:
        if self.kind == "reply" and self.reply and self.reply.strip():
            return self
        if self.kind == "plan" and self.reply is None:
            return self
        raise ValueError("reply 需要正文，plan 只需要决策类型。")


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


def build_request_decider(model: BaseChatModel, *, system_prompt: str) -> Runnable[str, RequestDecision]:
    try:
        chain = _PROMPT.partial(system_prompt=system_prompt) | model.with_structured_output(
            RequestDecision, method="function_calling",
        )
    except (NotImplementedError, OpenAIError, ValueError):
        raise AgentDecisionError("Agent 决策模型不可用。") from None

    def decide(text: str) -> RequestDecision:
        try:
            return RequestDecision.model_validate(chain.invoke({"text": text}))
        except (OutputParserException, ModelRefusalError, ValueError):
            raise AgentDecisionError("Agent 未返回有效的请求决策。") from None
        except (OpenAIError, TimeoutError, ConnectionError):
            raise AgentDecisionError("Agent 决策模型暂时无法响应。") from None

    return RunnableLambda(decide, name="decide_request")

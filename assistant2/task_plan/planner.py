"""把已绑定的 CLI 请求转换成结构化的计划草案或补充问题。"""

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Literal, Self

import httpx
from langchain_core.exceptions import ContextOverflowError, ModelRefusalError, OutputParserException
from langchain_core.language_models import BaseChatModel
from langchain_core.prompt_values import ChatPromptValue
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import Runnable, RunnableConfig, RunnableLambda
from openai import (
    APIConnectionError,
    APIResponseValidationError,
    APIStatusError,
    ContentFilterFinishReasonError,
    LengthFinishReasonError,
    OpenAIError,
)
from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

from perception.inputs import CliPayload, IncomingRequest
from task_plan.contracts import PlanDraft, PlanningScope

if TYPE_CHECKING:
    from memory.context import PreparedContext


@dataclass(frozen=True)
class PlanningContext:
    request: IncomingRequest[CliPayload]
    scope: PlanningScope
    received_at_local: datetime
    validation_feedback: str | None = None
    memory: "PreparedContext | None" = None


class PlanningDecision(BaseModel):
    """返回计划草案，或提出一条完成原任务所需的补充问题。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["plan", "needs_input"]
    draft: PlanDraft | None = None
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None

    @model_validator(mode="after")
    def validate_choice(self) -> Self:
        if self.kind == "plan" and self.draft is not None and self.question is None:
            return self
        if self.kind == "needs_input" and self.question is not None and self.draft is None:
            return self
        raise ValueError("plan 仅提供 draft，needs_input 仅提供 question。")


PlanningErrorKind = Literal["transient", "invalid_output", "unavailable"]
_ERROR_MESSAGES: dict[PlanningErrorKind, str] = {
    "transient": "规划模型暂时无法响应。",
    "invalid_output": "规划模型返回的结果无法解析为有效的规划决定。",
    "unavailable": "规划模型不可用，请检查模型配置与访问权限。",
}


class PlanningError(RuntimeError):
    def __init__(self, kind: PlanningErrorKind) -> None:
        self.kind = kind
        super().__init__(_ERROR_MESSAGES[kind])


_PROMPT = ChatPromptTemplate.from_messages([
    ("system", """你负责根据本次用户消息的实际意图制定步骤。本地时间和授权范围由应用提供。
根据用户意图和现有资料选择一种结果：
- `plan`：只填写 `draft`，给出目标、业务约束、节点和计划验收条件。
  如果用户只是问候、道谢、闲聊，或提出可以直接回答的问题，只生成一个文本回复节点。
  该节点引用本次请求原文（`request` 的 `text`），前置依赖和能力均为空。节点目标是由下游用贴合对话语境的方式自然回复用户。
  如果问候后包含明确任务，按实际任务规划。需要多步完成的任务继续按依赖拆分。
- `needs_input`：仅当用户已提出实际任务且缺少安排必要步骤的信息时，只填写 `question`，提出一条具体可回答的问题。

每个节点给出唯一 `node_id`、目标、直接前置节点 `depends_on`、输入、一个带类型和描述的产出、所需能力和节点验收条件。
输入引用的 `kind` 和 `ref` 对应如下：`request` 引用 `text`，`source` 引用授权资料源 ID，
`node_output` 引用已声明为直接前置依赖的节点 ID。依赖必须无环。
可分成整理、起草、核对等多个可分别验收阶段的任务，即使材料已内联在请求原文，也应拆成多个节点并声明依赖。
资料源和能力标识必须从应用提供的范围中选取；用户已提供的材料可直接引用请求原文。只规划步骤，实际读取和执行由下游完成。
如果范围列有 execute，且用户明确要求运行 Shell 命令，在对应节点的 capabilities 中填写 execute，并保留原始命令供执行层调用。需要人工审批时，执行层发起调用后暂停，规划阶段可以直接发布。
仅解释、起草或审阅命令时，不给节点添加执行能力。
如果给出了校验反馈，按反馈重新规划，继续使用原始目标和授权范围。

本地接收时间：{received_at_local}
授权范围：{scope}
校验反馈：{validation_feedback}"""),
    ("human", "{request_text}"),
])


def planning_prompt(context: PlanningContext) -> ChatPromptValue:
    prompt = _PROMPT.format_prompt(
        request_text=context.request.payload.text, received_at_local=context.received_at_local.isoformat(),
        scope=context.scope.model_dump_json(), validation_feedback=context.validation_feedback or "无",
    )
    if context.memory is None:
        return prompt
    if context.memory.text != context.request.payload.text:
        raise ValueError("规划上下文与请求原文不一致。")
    # 规划提示拥有固定职责。会话片段单独附加，最后一条消息始终是原文。
    system, request = prompt.messages
    return ChatPromptValue(messages=[system, *context.memory.model_messages()[1:-1], request])


def build_planner(model: BaseChatModel, *, method: str) -> Runnable[PlanningContext, PlanningDecision]:
    try:
        # 结构化输出方式由应用按供应商选择，模型只需返回规划决定的字段。
        structured = model.with_structured_output(PlanningDecision, method=method)
    except (NotImplementedError, OpenAIError, ValueError) as error:
        raise PlanningError("unavailable") from None

    def plan(context: PlanningContext, config: RunnableConfig) -> PlanningDecision:
        # 每次只调用一次规划链，额外调用的预算由创建入口管理。
        try:
            return PlanningDecision.model_validate(structured.invoke(planning_prompt(context), config=config))
        except ContextOverflowError:
            if context.memory is not None:
                raise
            raise PlanningError("unavailable") from None
        except (TimeoutError, httpx.TimeoutException, httpx.NetworkError, APIConnectionError):
            raise PlanningError("transient") from None
        except APIStatusError as error:
            status = error.status_code
            kind = "transient" if status in (408, 409, 429) or status >= 500 else "unavailable"
            raise PlanningError(kind) from None
        except (
            APIResponseValidationError,
            ContentFilterFinishReasonError,
            LengthFinishReasonError,
            ModelRefusalError,
            OutputParserException,
            ValueError,
        ):
            raise PlanningError("invalid_output") from None
        except OpenAIError:
            raise PlanningError("unavailable") from None

    return RunnableLambda(plan)

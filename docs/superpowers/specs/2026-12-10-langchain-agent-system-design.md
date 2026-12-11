# LangChain Agent 系统总体设计

状态为待评审。面向全新项目，以七层架构和各层主要功能作为设计输入。系统接收消息、定时信号和外部事件，将它们转为可执行、可验收的任务。各层通过明确的输入和输出协作，每类事实由其所属层维护。 [各层主要功能](../../../assistant2/architecture/architecture.md#各层主要功能)

## 1. 七层职责和交接

| 层 | 单一职责 | 接收 | 交付 |
| --- | --- | --- | --- |
| 感知层 | 把外部信号标准化。 | 消息、定时信号、外部事件。 | 携带来源、身份和输入的统一请求。 |
| Agent 定义层 | 提供可选择、可版本化的 Agent 配置。 | 统一请求或计划节点所需能力。 | 对请求填入 `agent_ref`，配置按版本引用读取。 |
| Task 与 Plan 层 | 定义任务目标和完成条件。 | 带 `agent_ref` 的统一请求，或计划变更提议。 | 包含目标、约束、步骤、依赖和验收标准的版本化计划。 |
| 编排协作层 | 推进计划直到验收或结束。 | 任务计划、可用 Agent 配置、执行结果及恢复信号。 | 节点派发、单 Agent 或多 Agent 的执行进度、验收结果及交付决定。 |
| Harness 内核 | 在一个 Run 内完成受控执行。 | 一个步骤的目标、Agent 配置、可用上下文和运行预算。 | 回复或工件引用、执行进度、暂停原因或执行失败。 |
| Tools | 执行获准的工具调用。 | 工具标识、参数和授权上下文。 | 可供 Harness 使用的结构化观察。Skills、MCP、API 与 RAG 经此接入。 |
| 输出与交付层 | 按渠道呈现已确认的进度与结果。 | 回复、运行进度、工件引用、验收和终态。 | 渠道可呈现的内容和状态。 |

**单一职责以写入权和变更范围验收。** 感知定义请求如何进入系统，Agent 定义层发布配置，Task 与 Plan 层发布计划，编排记录任务推进与验收，Harness 管理一次 Run 的状态，Tools 记录工具调用结果，输出与交付层维护渠道呈现。更换渠道时只替换对应适配器，更换模型时只调整模型配置与模型适配，更换工具后端时只调整该工具的适配。

## 2. 执行关系

```mermaid
flowchart LR
    P["感知"] -->|标准化请求| A["Agent 定义"]
    A -->|带 agent_ref 的统一请求| T["Task 与 Plan"]
    A -->|Agent 配置| O["编排协作"]
    T -->|版本化计划| O
    O -->|派发步骤| H["Harness"]
    H -->|授权调用| U["Tools"]
    U -->|结构化观察| H
    H -->|执行结果或暂停| O
    H -. 可见进度 .-> D["输出与交付"]
    O -->|验收与终态| D
```

**编排管理任务进度。** 编排检查计划依赖，为可执行步骤选择 Agent，并根据步骤结果与验收标准更新任务进度。独立步骤可分派给不同 Agent，后续步骤只使用计划要求的上游结果。接到暂停或恢复信号时，编排决定哪些步骤保持等待、哪些可以继续。

**Harness 管理单次运行。** 内部依次由 Agent 执行组装上下文并取得模型提议，运行控制检查预算和权限，再由工具调用层发起获准调用。工具结果回到当前运行，供下一轮决策使用。需要人工输入时保存运行状态并暂停，收到匹配的决定后继续。

## 3. LangChain 与 LangGraph 的分工

| 使用位置 | 选用能力 | 交接边界 |
| --- | --- | --- |
| Agent 定义 | LangChain `Runnable` 选择 Agent，`ChatPromptTemplate` 加载版本化系统提示词。 | 定义层版本化管理模型、提示词、工具和 Skill 配置，把选定的 `AgentRef` 填入统一请求，Harness 按引用装配。 [Agent 定义层 Spec](2026-12-10-agent-definition-layer-design.md) |
| Harness 的模型适配 | LangChain 聊天模型接口与消息类型。使用 `bind_tools` 取得动作提议，使用 `ToolMessage` 回传工具观察。 | 适配器将框架消息转换为模型提议与执行结果，跨层交接使用应用类型。 |
| 计划提议与结果提取 | LangChain 结构化输出。 | 模型产出符合 schema 的提议，Task 与 Plan 或编排分别校验业务条件并提交决定。 |
| Harness 控制流 | LangGraph `StateGraph`。节点分别负责上下文、模型调用、权限检查、工具调用与观察，条件边处理继续、暂停和结束。 | 图的状态范围为单次 Run。编排通过派发和结果接口驱动运行。 |
| 审批与续跑 | LangGraph 检查点、`interrupt()` 和恢复输入。 | Harness 保存运行位置，应用核验恢复决定的身份和范围，编排推进任务状态。 |
| 工具接入 | LangChain 工具 schema 与各类连接器。 | 模型看到可用工具描述，Tools 执行授权后的调用并返回观察。 |

[LangChain 模型](https://docs.langchain.com/oss/python/langchain/models) · [工具](https://docs.langchain.com/oss/python/langchain/tools) · [结构化输出](https://docs.langchain.com/oss/python/langchain/structured-output) · [LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api) · [审批与恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)

## 4. 总体验收

**首版交付是可交互的 CLI Agent。** 在同一进程启动 CLI。一次有效输入经过感知、Agent 定义、单步骤 Task/Plan、编排和 Harness，再由终端呈现模型回复。配置中的 Agent 版本通过 `IncomingRequest.agent_ref` 传递。Cron 作为后续来源，接入时沿用相同的请求和执行链路。

1. 消息、定时信号和外部事件可以通过同一请求契约进入系统。单步骤与多步骤任务共享计划、派发和验收接口。
2. 计划含依赖时，编排在前置结果满足要求后才派发后续步骤。拒绝或缺少规定证据时，输出反映对应的验收状态。
3. Harness 在每次工具调用前执行权限裁决。预算耗尽或需要人工决定时，运行返回可解释的状态，恢复使用已保存的进度。
4. 输出可呈现回复、进度、工件引用及最终状态。替换渠道、模型或工具时，各自的职责边界可用独立契约验证。

# LangChain 核心概念与 API 参考

LangChain Python 1.x 提供模型、消息、工具和预构建 Agent 接口。LangGraph 提供状态图、并行执行、检查点和中断恢复。LangSmith 提供调用追踪和评测。`assistant2` 可以用 LangChain 接入模型与工具，用 LangGraph 实现编排和 Harness，由应用管理任务、授权、工件与回执。 [LangChain 概览](https://docs.langchain.com/oss/python/langchain/overview) · [LangGraph 概览](https://docs.langchain.com/oss/python/langgraph/overview) · [项目架构](architecture.md)

## 模型、消息与固定调用链

| API | 输入与输出 | 使用边界 |
| --- | --- | --- |
| `init_chat_model(model, **kwargs)` | 以模型标识和参数创建聊天模型。可用 `provider:model` 显式指定供应商，安装对应集成包。 | 适配层统一调用接口。工具调用、结构化输出、多模态和 token 计数能力仍需按模型与供应商核对。 |
| `model.invoke(input)` / `model.ainvoke(input)` | 接收文本、消息列表或 PromptValue，返回一条 `AIMessage`。 | `content` 的具体结构随模型变化。读取标准文本、推理或工具等内容块时使用 `content_blocks`，读取动作提议时使用 `tool_calls`。 |
| `model.stream(input)` / `model.astream(input)` | 逐步产出 `AIMessageChunk`。 | 工具参数可能分片到达。执行前须组装完整提议，再校验参数和权限。 |
| `model.batch(inputs)` / `model.abatch(inputs)` | 对多份相互独立的输入执行调用，返回对应结果。 | 适用于批量的单次模型调用。任务节点的并发、依赖和预算仍由编排管理。 |
| `ChatPromptTemplate` / `MessagesPlaceholder` | 由模板变量与消息列表生成 PromptValue。 | 用于组装版本化指令和已授权的上下文。历史读取、裁剪及来源记录由应用控制。 |
| `prompt \| model \| parser` | 用 `\|` 连接 Runnable，上一步的输出成为下一步的输入。 | 适用于固定转换链。条件分支、人工等待或跨进程续跑用状态图表达。 |

[模型接口](https://docs.langchain.com/oss/python/langchain/models) · [消息类型](https://docs.langchain.com/oss/python/langchain/messages) · [提示词模板](https://reference.langchain.com/python/langchain-core/prompts/chat/ChatPromptTemplate) · [Runnable 接口](https://reference.langchain.com/python/langchain-core/runnables/base/Runnable)

消息类型决定信息的语义。`SystemMessage` 承载系统指令，`HumanMessage` 承载用户输入，`AIMessage` 承载模型输出，`ToolMessage` 承载工具执行结果。`AIMessage.tool_calls` 中每项包含工具名、参数和调用 ID。结果使用 `ToolMessage(content=..., tool_call_id=...)` 与原调用配对，保留原 `AIMessage`。一轮提出多个调用时，每个调用都应有对应结果，随后再把消息序列交回模型。 [消息类型](https://docs.langchain.com/oss/python/langchain/messages) · [LangGraph 工具循环](https://docs.langchain.com/oss/python/langgraph/quickstart)

`trim_messages` 可按消息数或 token 预算裁剪历史。调用前用模型或供应商支持的计数方式估算完整输入，计入系统提示词、历史、当前输入和工具 schema。调用后可从 `AIMessage.usage_metadata` 读取供应商返回的用量。裁剪时应保留任务约束与工件引用，并保持工具提议和结果成对。 [上下文窗口管理](https://docs.langchain.com/oss/python/langchain/short-term-memory) · [模型用量](https://docs.langchain.com/oss/python/langchain/models)

## 工具定义、提议与执行

| API | 行为 |
| --- | --- |
| `@tool` | 从 Python 函数构造工具，类型注解参与生成参数 schema，文档字符串提供描述。可用 `args_schema` 显式声明参数。 |
| `model.bind_tools(tools)` | 将工具描述绑定到模型。调用绑定后的模型得到消息及可能存在的工具调用提议。实际工具执行由应用或 Agent 循环发起。 |
| `tool.invoke(args)` / `tool.ainvoke(args)` | 直接执行工具并取得返回值。自定义循环可将结果封装为关联原调用 ID 的 `ToolMessage`。 |
| `ToolNode` | 在 LangGraph 中读取并执行消息里的工具调用，生成工具消息。适用于由受控工具集合和执行入口满足治理要求的场景。 |
| `ToolRuntime` | 框架执行工具时注入运行状态、上下文和其他运行信息。该参数从给模型看的工具 schema 中隐藏。 |

[Tools](https://docs.langchain.com/oss/python/langchain/tools) · [模型工具调用](https://docs.langchain.com/oss/python/langchain/models#tool-calling)

**工具 schema 约束输入形状，授权决定动作能否执行。** 应用从可信上下文取得身份、租户和任务范围，先筛选暴露给模型的工具，再对模型实际提出的每次调用校验参数、能力范围和审批状态。MCP、API 和 RAG 可作为工具后端，沿用同一授权入口。检索应在后端按权限过滤，结果保留来源或工件引用。 [工具运行上下文](https://docs.langchain.com/oss/python/langchain/tools#access-context) · [MCP](https://docs.langchain.com/oss/python/langchain/mcp) · [检索](https://docs.langchain.com/oss/python/deepagents/retrieval)

## Agent 入口与结构化输出

`create_agent(model, tools=..., system_prompt=..., middleware=..., response_format=..., checkpointer=...)` 返回一个可执行的 Agent 图。`agent.invoke({"messages": ...})` 接收含消息的状态，按模型提议执行工具并把观察送回模型，直到模型结束或运行控制中止。默认调用形式返回状态，同一输入的回复与工具轨迹可从 `result["messages"]` 读取。LangGraph 1.1 起支持显式传 `version="v2"`，通过 `.value` 读取状态，通过 `.interrupts` 读取中断。 [Agents](https://docs.langchain.com/oss/python/langchain/agents) · [流式与 v2 返回格式](https://docs.langchain.com/oss/python/langchain/streaming#v2-streaming-format)

| 场景 | API 与结果 |
| --- | --- |
| 一次模型调用返回类型化数据 | `model.with_structured_output(Schema).invoke(input)`。使用 Pydantic 模型时可取得校验后的实例。`include_raw=True` 可同时取回 `raw`、`parsed` 和 `parsing_error`。 |
| Agent 完成工具循环后返回类型化结果 | `create_agent(..., response_format=Schema)`，从最终状态的 `structured_response` 读取经过解析的结果。 |
| 明确指定输出机制 | `ProviderStrategy(Schema)` 使用供应商原生结构化输出，`ToolStrategy(Schema)` 使用工具调用表达结构化结果。直接传 schema 时由框架按模型能力选择。 |

结构化输出适合 `PlanPatch`、`ReviewVerdict` 等对象。字段校验通过后，领域服务仍应核对计划基础版本、依赖是否成环、证据是否存在、Reviewer 是否独立等业务约束。供应商对同时使用工具和结构化输出的支持需要单独确认。 [模型结构化输出](https://docs.langchain.com/oss/python/langchain/models#structured-output) · [Agent 结构化输出](https://docs.langchain.com/oss/python/langchain/structured-output)

`before_model`、`after_model` 可在模型调用前后检查和更新状态。`wrap_model_call`、`wrap_tool_call` 包裹单次调用，可选择放行或提前返回。使用预构建 Agent 时通过 `middleware` 注册这些钩子。`HumanInTheLoopMiddleware` 针对工具调用提供暂停及审阅能力，依赖持久化配置才能跨进程恢复。`assistant2` 若采用自定义 Harness，可将预算、授权、审批和外部执行分别表达为图节点。 [自定义中间件](https://docs.langchain.com/oss/python/langchain/middleware/custom) · [人工介入中间件](https://docs.langchain.com/oss/python/langchain/human-in-the-loop)

## LangGraph 状态、路由与并行

| API | 作用 |
| --- | --- |
| `StateGraph(State)` / `add_node(name, fn)` | 定义状态 schema 与处理步骤。节点通常只返回本次修改的字段。状态可以保存稳定 ID、预算计数和证据引用。 |
| `add_edge(source, target)` / `add_conditional_edges(source, route)` | 定义固定后继或根据状态选择后继。`START` 和 `END` 标记入口与结束。 |
| `Annotated[T, reducer]` | 为字段声明更新合并规则。并行节点同时写同一字段时，需配置符合业务语义的合并规则。消息历史可使用 `add_messages` 按消息 ID 合并。 |
| `Command(update=..., goto=...)` | 节点可以在一次返回中更新状态并决定下一步。使用 `goto` 时留意静态边仍可触发后继。 |
| `Send(node, arg)` | 从条件路由向同一 Worker 节点派发多份独立输入。应用仍需限制并发与预算，并按节点 ID 归集结果。 |
| `compile(checkpointer=...)` | 生成可运行的图。对编译结果调用 `invoke`、`stream` 或相应异步接口。 |

[Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api) · [工作流与 Agent](https://docs.langchain.com/oss/python/langgraph/workflows-agents)

**图的节点定义执行规则，`TaskPlan` 保存业务步骤和依赖。** 外循环用稳定的编排图读取某个计划版本，决定派发、验收、等待或重试。内循环按一个 `WorkOrder` 驱动一次 Run，循环执行预算检查、模型决策、授权、工具执行和结果观察。`ExecutionPlan` 记录实际派发及进度，继续绑定对应的 `TaskPlan` 版本。可将内循环作为独立运行单元，或按状态和检查点边界集成为子图。 [子图](https://docs.langchain.com/oss/python/langgraph/use-subgraphs) · [项目编排设计](architecture.md#34-编排协作层)

## 检查点、审批与恢复

| API 或机制 | 应掌握的语义 |
| --- | --- |
| `config={"configurable": {"thread_id": ...}}` | `thread_id` 是检查点序列的查找键。恢复使用原键。应用负责把键关联到相应的 Task 或 Run，并验证调用者权限。 |
| `InMemorySaver` / `PostgresSaver` | 前者用于进程内验证，后者可把检查点写入持久存储。跨进程恢复依赖持久化后端。 |
| `durability="sync"` | 下一步开始前同步提交当前检查点。需要在首次运行前就能确认接收或重试时，先持久化应用的请求或派发记录。 |
| `interrupt(payload)` | 保存中断并返回调用方，等待外部决定。`payload` 应可序列化并可关联到具体待审批事项。 |
| `graph.invoke(Command(resume=value), config=config)` | 续跑中断，`value` 成为节点内 `interrupt()` 的返回值。中断节点从开头重新执行，因此节点中断前的写入须可安全重做。 |
| `get_state(config)` / `get_state_history(config)` | 检查当前状态和历史检查点。恢复读取已持久化的状态。选取旧检查点进行重放时，后续节点可能再次执行。 |

[检查点与持久化模式](https://docs.langchain.com/oss/python/langgraph/checkpointers) · [中断](https://docs.langchain.com/oss/python/langgraph/interrupts) · [重放](https://docs.langchain.com/oss/python/langgraph/use-time-travel)

- **审批。** 应用持久化审批人、决策、动作参数和工件版本。恢复前校验身份与待审批记录，执行前重新检查授权及版本，把审批与外部提交放在不同的节点。 [中断恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)
- **外部 Effect。** 提交前写入稳定的业务幂等键和意图。请求发出后缺少回执时记为「结果未知」。先核对外部结果，只有确认未提交或供应商支持按同一业务键安全去重时，才按策略重试。 [重试与幂等](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency)
- **版本升级。** 已暂停的运行可能以新版图加载旧检查点。应用应记录计划、Agent 和提示词版本，并为图状态安排兼容迁移或按版本选择执行器。 [图版本兼容](https://docs.langchain.com/oss/python/langgraph/backward-compatibility)

## 流式输出、记忆与评测

| 能力 | 核心语法与边界 |
| --- | --- |
| 流式进度 | `stream(..., stream_mode=..., version="v2")` 用 `messages` 读取模型增量，用 `updates` 读取节点状态变化，用 `custom` 接收应用事件。v2 的数据放在 `chunk["data"]`，按 `chunk["type"]` 区分。渠道只消费允许展示的文本、进度和回执。任务终态取自编排确认的业务记录。 [Streaming](https://docs.langchain.com/oss/python/langchain/streaming) |
| 执行状态与记忆 | Checkpointer 保存线程内图状态。Store 可通过 `get(namespace, key)` 和 `put(namespace, key, value)` 等接口保存跨线程数据。业务会话、用户或项目记忆及资料检索各自遵守所属的访问策略、保留期和来源要求。 [Persistence](https://docs.langchain.com/oss/python/langgraph/persistence) · [Stores](https://docs.langchain.com/oss/python/langgraph/stores) |
| 运行追踪与评测 | LangSmith 记录模型和工具调用链路，支持用固定数据集与评估器对比候选配置。授权、幂等和状态转换用确定性断言验证，输出质量可加人工或模型评审。追踪需要按数据范围控制记录内容。 [Observability](https://docs.langchain.com/langsmith/observability) · [Evaluation](https://docs.langchain.com/langsmith/evaluation) · [敏感字段处理](https://docs.langchain.com/langsmith/mask-inputs-outputs) |

## assistant2 的接口归属

| 职责 | 框架接点 | 应用侧契约 |
| --- | --- | --- |
| 感知与 Agent 定义 | 模型配置、提示词模板及工具 schema | 可信 `IncomingRequest`、Agent 选择、版本化定义和能力声明 |
| Task 与 Plan | 结构化输出用于取得计划提案 | `TaskPlan` 版本、依赖校验、`PlanPatch` 提交和验收标准 |
| 编排协作 | `StateGraph`、条件路由、并行派发、持久化检查点 | `ExecutionPlan`、`WorkOrder`、独立验收及交付状态 |
| Harness 内核 | `bind_tools`、消息协议、自定义运行图、`interrupt` | `RunPolicy`、上下文预算与压缩、动作授权、审批和 RunJournal |
| Tools 与交付 | `@tool`、供应商与 MCP 集成、流式事件 | 参数和访问范围校验、Artifact 引用、Effect 意图与回执、渠道输出 |

[架构总览与各层职责](architecture.md) · [架构图](assets/architecture.svg)

Python v1 的 Agent 入口为 `langchain.agents.create_agent`，旧 `langgraph.prebuilt.create_react_agent` 已弃用。维护依赖时应一起固定 LangChain、LangGraph 和所选供应商集成版本，升级时验证消息形状、结构化输出、审批恢复和图状态兼容性。 [LangChain v1 迁移指南](https://docs.langchain.com/oss/python/migrate/langchain-v1) · [LangGraph 兼容性](https://docs.langchain.com/oss/python/langgraph/backward-compatibility)

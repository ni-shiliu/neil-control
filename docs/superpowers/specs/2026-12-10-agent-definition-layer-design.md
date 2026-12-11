# Agent 定义层设计

状态为待评审。Agent 定义层负责**为请求或执行步骤选择一个确定的 Agent 配置版本**。配置包括角色、模型、提示词、工具、Skill、知识范围，以及可选的中间件和结构化输出约定。首版交付完整的 CLI Agent，从终端输入、选择 Agent 到执行并显示回复。Agent 定义层用 LangChain `Runnable` 执行配置选择，用 `ChatPromptTemplate` 提供版本化的系统提示词。Cron 是待扩展来源。 [架构分层](../../../assistant2/architecture/architecture.md#各层主要功能) · [感知层 Spec](2026-12-10-perception-layer-design.md) · [总体设计](2026-12-10-langchain-agent-system-design.md)

## 1. 分层交接

| 参与者 | 职责 | 交接 |
| --- | --- | --- |
| 感知层 | 校验外部输入，构造统一请求。 | 提供 `IncomingRequest`，带可信来源、主体和输入内容，`agent_ref` 初始为 `None`。 |
| Agent 定义层 | 按规则选择 Agent 版本，并把版本绑定到请求。 | `submit(request)` 补齐 `agent_ref`，将 `IncomingRequest` 交给下游。支持按引用读取定义和提示词。 |
| Task 与 Plan | 建立任务、步骤和验收条件。 | 接收一个 `IncomingRequest`，从 `request.agent_ref` 读取所选版本，为首版 CLI 对话建立一个回复步骤。 |
| 编排协作层 | 为计划步骤选择执行者并派发。 | 需要为节点指定不同 Agent 时，通过定义层取得相应版本的配置。 |
| Harness | 根据执行配置运行一次任务步骤。 | 按 `AgentRef` 取得确切版本的模型、提示词、工具和 Skill 配置，再解析运行所需组件。 |

`IncomingRequest` 增加 `agent_ref: AgentRef | None = None`。它是跨层数据契约的一部分，值由 Agent 定义层写入。选择成功后，内部的 `bind_agent(request)` 用 `dataclasses.replace(request, agent_ref=ref)` 生成带版本引用的请求副本，沿用感知层生成的请求 ID、来源、主体、接收时间和负载。随后由 Agent 定义层入口将这个 `IncomingRequest` 交给下游，并返回接收结果。Task 与 Plan 的入口要求 `request.agent_ref` 已填写。请求主体表示「谁发起了请求」，Agent 角色表示「系统安排谁来处理」。后续执行中的身份校验与动作授权继续使用可信主体和任务范围。

启动装配时，将 Agent 定义层入口注入感知层，将 Task 与 Plan 的接收函数注入 Agent 定义层。定义层的契约测试可用测试接收函数。实际 CLI 使用完整链路，Task 与 Plan 接收请求，由编排派发单个回复步骤，Harness 执行，输出与交付把回复交回终端。

```mermaid
sequenceDiagram
    participant P as 感知层 input_dispatch
    participant A as Agent 定义层
    participant T as Task 与 Plan

    P->>A: submit(request)，agent_ref 为空
    Note over A: 内部选定 Agent 版本并填入 agent_ref
    alt 选择成功
        A->>T: submit(request)，携带 agent_ref
        Note over T: 启动单步骤任务，交由编排和 Harness 执行
        T-->>A: 单步骤执行结果或失败
        A-->>P: 返回给 CLI 呈现
    else 选择失败
        A-->>P: 返回选择错误
    end
```

## 2. Agent 定义与版本

| 字段 | 含义 |
| --- | --- |
| `agent_id`、`version` | Agent 的稳定标识与不可变版本标识。两者组成 `AgentRef`，用于派发、加载和回查。 |
| `role` | Agent 的角色及主要职责，供选择、任务派发和上下文组装使用。 |
| `model_config` | 模型供应商、模型标识及供应商支持的模型参数，包括按需配置的采样、输出 token、超时和模型调用重试。凭据由执行环境提供。 |
| `prompt_ref` | 指向一个确定版本的系统提示词，可按引用加载为 LangChain 提示词模板。 |
| `knowledge_scopes` | 声明该角色可申请访问的知识范围，例如某个受控知识库。读取时由知识服务校验当前主体和任务权限。 |
| `capabilities` | 该 Agent 允许申请的工具能力标识。Harness 解析工具对象，并结合当前权限、任务范围和审批结果裁决实际调用。 |
| `skill_refs` | 该 Agent 可加载的 Skill 列表。每项由 `skill_id` 和固定版本组成，空列表表示该版本未配置 Skill。 |
| `middleware_refs` | 可选的角色级中间件配置，按配置顺序引用已登记的组件。执行时由 Harness 组装实例并应用运行策略。 |
| `response_format_ref` | 可选的结构化输出约定，引用已登记的 schema 或输出策略。 |

一个 `(agent_id, version)` 对应一份固定配置。修改角色、模型、提示词、工具、Skill 或其他行为配置时发布新版本，并显式更新新请求使用的版本。已派发的工作携带原版本引用，后续按该引用读取同一配置。配置的启用状态供选择使用，执行资格由运行时治理决定。

首版建议由应用在启动时装配已发布的定义和提示词版本。提示词通过固定版本引用读取正文。登记 Agent 定义时检查引用可解析。版本切换时保留仍被引用的历史定义和提示词，重启时从同一版本记录读取。在线发布方式和历史版本清理期限在需要时另行确认。

## 3. 注册与选择

| 部件 | 单一职责 | 接口 |
| --- | --- | --- |
| 定义注册表 | 注册和读取已发布的 Agent 定义，保证引用唯一且可解析。 | 用 `AgentRef` 读取对应的 `AgentDefinition`。重复版本或无效配置应得到明确错误。 |
| Agent 选择器 | 根据可信来源选取已启用的 Agent 版本。 | LangChain `Runnable[str, AgentRef]` 接收 `source`，返回版本引用或可区分的选择失败。 |
| Agent 层接收入口 | 绑定已选版本并交付给下一层。 | `submit(request)` 调用内部 `bind_agent(request)`，再把补齐的请求交给注入的下游接收函数。 |
| 提示词目录 | 按确切版本读取系统指令，并提供 LangChain 模板。 | `load_prompt(prompt_ref)` 返回 `ChatPromptTemplate`。 |

首版建议由应用装配一个可用于 CLI 的默认 Agent 版本。选择器用 `RunnableLambda` 组合两个确定性步骤。第一步按 `source` 查询配置映射并得到候选 `AgentRef`，第二步从注册表确认该版本存在且可用于新请求，再返回引用。`bind_agent` 只将 `request.source` 交给选择器，取得引用后写入请求字段。缺少默认配置、引用不存在、定义未启用或渠道未配置时，绑定入口返回明确失败，原请求保留其标识以便核对。 [Runnable 与串行组合](https://reference.langchain.com/python/langchain-core/runnables/base/Runnable)

后续如果需要多个 Agent，可以加基于可信来源、请求类别或步骤要求的显式选择规则。模型辅助路由适用于确实需要理解自然语言才能区分角色的场景，将增加模型调用与错误处理。首版建议采用确定性的配置选择，首版角色和默认模型由使用场景确认。

## 4. LangChain 官方参数与配置归属

使用官方 Python `create_agent()` API 作为参数清单。本地 LangChain 1.5.3 的函数签名与下表一致。Agent 定义层保存可版本化的值或引用，执行层在构建运行时按需要解析成具体对象。 [create_agent 官方参考](https://reference.langchain.com/python/langchain/agents/factory/create_agent)

| 官方参数 | 用途 | 在本项目的归属 |
| --- | --- | --- |
| `model` | 选择聊天模型，接收模型标识或已构造的聊天模型。 | Agent 定义层保存 `model_config`。Harness 通过 `init_chat_model()` 解析供应商、模型和参数。 [模型接口](https://docs.langchain.com/oss/python/langchain/models) |
| `system_prompt` | 设置系统指令，接收字符串或 `SystemMessage`。 | Agent 定义层保存 `prompt_ref` 并提供模板，Harness 从指定版本取得系统消息。 |
| `tools` | 装配当前 Agent 可以调用的工具。 | Agent 定义层声明 `capabilities`，Tools 提供实际工具，Harness 按本次运行的治理结果组装工具集合。 |
| `middleware` | 装配模型或工具调用前后等位置的中间件。 | Agent 定义层可以通过 `middleware_refs` 声明角色配置，Harness 组装这些组件和通用运行控制。 [Middleware](https://docs.langchain.com/oss/python/langchain/middleware/overview) |
| `response_format` | 设置最终结构化输出的 schema 或策略。 | Agent 定义层可以保存 `response_format_ref`，Harness 在执行时解析。依赖具体任务的验收条件由 Task 与 Plan 定义。 [结构化输出](https://docs.langchain.com/oss/python/langchain/structured-output) |
| `name` | 为运行图指定名称。 | 由 `agent_id` 派生，作为执行层的运行标识。 |
| `state_schema`、`context_schema` | 定义运行状态和运行上下文的形状。 | 由 Harness 的运行契约管理。 |
| `checkpointer`、`store` | 提供图状态检查点和跨运行的应用存储。 | 由运行与持久化层装配相应实例。 |
| `interrupt_before`、`interrupt_after` | 在指定运行节点的前后中断。 | 由 Harness 根据图结构和运行控制要求设置。 |
| `debug`、`cache`、`transformers` | 控制调试、图节点缓存和事件流转换。 | 由 Harness 装配，读取相应运行环境的配置。 |

### Skill 配置

Skill 提供可复用的流程、参考资料和执行指引。Agent 定义层通过 `skill_refs` 声明这个 Agent 版本可以使用哪些 Skill 及其版本。Skill 正文由 Skill 提供方管理，Harness 从已选 Agent 版本读取列表并按需加载。Skill 所引用的工具仍按该 Agent 的 `capabilities` 和本次运行的授权处理。

LangChain 官方给出的接入方式是通过加载工具按需读取 Skill 指令。Deep Agents 提供 `create_deep_agent(skills=...)` 来配置 Skill 来源。两种方式都可以由执行层消费相同的 `skill_refs`，本阶段先确定 Agent 层的配置契约。 [LangChain Skills](https://docs.langchain.com/oss/python/langchain/multi-agent/skills) · [Deep Agents Skills](https://docs.langchain.com/oss/python/deepagents/skills#skill-availability)

### 执行交接

发布记录保存提示词正文及确切版本。首版系统指令为固定正文，提示词目录将它封装成 `SystemMessage`，再通过 `ChatPromptTemplate.from_messages(...)` 提供给执行层。静态正文中的花括号等字符按原样保留。若后续引入模板变量，登记时声明可用变量，执行时从相应的可信上下文传值。 [ChatPromptTemplate](https://reference.langchain.com/python/langchain-core/prompts/chat/ChatPromptTemplate)

Harness 按 `AgentRef` 读取定义，用 LangChain `init_chat_model()` 初始化模型，并从提示词模板取得系统指令。CLI 原文在执行层转成用户消息。执行路径若使用 `create_agent()`，将系统消息作为 `system_prompt`，用户消息作为调用输入，工具由治理流程授权后提供。 [模型接口](https://docs.langchain.com/oss/python/langchain/models#initialize-a-model) · [create_agent 接口](https://reference.langchain.com/python/langchain/agents/factory/create_agent)

## 5. CLI Agent 首版验收

1. 感知层对有效 CLI 请求调用 Agent 定义层的 `submit(request)`。测试下游只收到一个 `IncomingRequest`，其中 `agent_ref` 等于配置中的确切引用，其余字段与感知层输入一致。通过该引用可以读取模型、提示词版本、候选工具能力和 Skill 引用。下游接收结果沿调用链返回感知层。
2. 启用同一 Agent 的新版本并重新装配后，新请求解析到新版本。先前的引用仍可读取原配置及对应的提示词正文。
3. 对缺少默认 Agent、无效版本、未配置来源及停用定义，返回可区分的错误。提示词引用无法解析时拒绝登记定义。路由失败时下游接收次数为零。
4. 输入包含形似 `agent_id`、模型名或权限声明的文本时，选择结果由应用配置和可信来源决定。
5. 按固定版本读取的 `ChatPromptTemplate` 生成一条系统消息，正文与登记时一致，包括字面量花括号。选择与模板加载均可用本地测试配置验证。
6. 两个 Agent 版本可以配置各自的工具能力和 Skill 版本。通过旧 `AgentRef` 加载时得到旧配置，通过新引用加载时得到新配置。可选的中间件和输出格式与所属 Agent 版本一同读取。
7. 在 `assistant2/` 下用已配置的模型启动 `python3 main.py`。提交一条消息，验证感知层生成请求、Agent 定义层绑定 `AgentRef`、Task 与 Plan 建立单步骤任务、编排派发、Harness 按所选配置运行 LangChain Agent，终端显示模型回复。输入校验、Agent 选择和模型调用失败均应向 CLI 返回可识别的错误。

## 6. 评审确认项

- 首版是否采用一个 CLI 默认 Agent，还是首版就需要在多个角色之间选择。
- 首个角色的职责、默认模型、提示词，以及开放的工具、Skill 和知识范围。若角色有固定输出约定，一并确认对应 schema。

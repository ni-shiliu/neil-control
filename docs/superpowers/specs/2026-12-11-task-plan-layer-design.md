# Task 与 Plan 层设计

状态为待评审。首版在 `assistant2/task_plan/` 全新实现。它接收已绑定 Agent 的请求，用 LangChain Planner 将目标拆成可执行步骤，校验并发布计划 v1。后续计划变更通过 `PlanPatch` 发布新版本。CLI 首版验收到计划准备回执。 [总体设计](2026-12-10-langchain-agent-system-design.md) · [Task 与 Plan 层架构](../../../assistant2/architecture/architecture.md#33-task-与-plan-层)

## 1. 上下游交接

当前 CLI 把原文封装成 `IncomingRequest`，Agent 定义层补齐 `AgentRef`，再调用 `submit(request)`。Task 与 Plan 层接收同一种请求，在规划完成后返回补齐 `planning` 的 `IncomingRequest`。请求是不可变对象，本层使用 `dataclasses.replace(request, planning=result)` 生成副本，原始负载、主体、来源、请求 ID、接收时间和 Agent 引用随副本传递。 [请求契约](../../../assistant2/perception/inputs.py) · [Agent 接收入口](../../../assistant2/agents/entry.py) · [当前临时下游](../../../assistant2/agents/definitions/__init__.py)

```mermaid
flowchart LR
    Input["感知层<br/>生成 IncomingRequest"]
    Agent["Agent 定义层<br/>绑定 AgentRef"]
    subgraph TaskPlan["Task 与 Plan 层"]
        Planner["Planner<br/>生成目标、步骤和依赖"]
        Publish["应用校验<br/>发布版本化计划"]
        DB[("SQLite<br/>Task、TaskPlan、提交回执")]
        Planner -->|计划草案| Publish
        Publish -->|提交事务| DB
    end
    Orchestrator["编排<br/>按依赖派发步骤"]
    Harness["Harness<br/>读取资料、调用工具、执行步骤"]
    Input --> Agent
    Agent -->|已绑定请求| Planner
    Publish -->|IncomingRequest + PlanRef| Orchestrator
    Orchestrator -->|工作指令| Harness
    Harness -->|步骤结果| Orchestrator
```

编排从请求的 `planning` 字段取得确切的 `PlanRef`，以请求主体按引用读取计划，然后决定派发、重试、验收和交付。Harness 执行单个步骤并返回结果及证据。首版用接收端替身验证已补齐规划结果的统一请求。 [Agent 定义层交接设计](2026-12-10-agent-definition-layer-design.md#1-分层交接)

## 2. 计划如何生成

新的自由文本任务默认通过 Planner 生成计划。简单对话可以由 Planner 返回一个回复节点，复杂任务则返回多个节点。应用提供原始请求、任务约束、可信接收时间及应用时区。应用注入的范围解析器依据主体和已绑定的 `AgentRef` 返回允许使用的资料源与能力标识及描述。CLI 原文可以直接作为输入。单独提交补丁时，根据已保存 Task 的主体和 `AgentRef` 重新解析可用范围。实际读取发生在执行阶段。

Planner 使用 `ChatPromptTemplate | model.with_structured_output(PlanningDecision, method=...)`。规划提示词引导模型输出任务目标、约束和有明确产出的步骤。应用装配按供应商选择结构化输出方式。沿用当前的 DeepSeek Chat Completions 和 `ChatOpenAI` 时，明确指定 `method="function_calling"`，仅用它取得计划对象的字段。结构化输出负责字段形状，程序负责校验输入引用、依赖图和授权边界。 [LangChain 模型结构化输出](https://docs.langchain.com/oss/python/langchain/models#structured-output) · [ChatOpenAI 方法说明](https://reference.langchain.com/python/langchain-openai/langchain_openai/chat_models/base/ChatOpenAI/with_structured_output) · [DeepSeek Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/) · [LangGraph 报告规划示例](https://docs.langchain.com/oss/python/langgraph/workflows-agents#orchestrator-worker)

| Planner 结果 | 内容 | Task 与 Plan 层的处理 |
| --- | --- | --- |
| 计划草案 | 目标、约束、节点、依赖、预期产出及验收条件 | 检查来源引用、能力、整图及验收条件。通过后发布 v1。 |
| 需补充信息 | 一条可回答的问题及缺少的输入 | 把 `NeedsInput` 写入请求的 `planning` 字段，应用向 CLI 呈现问题。用户带原始任务和补充资料重新提交时再规划。 |

每个节点声明自己的输入、产出和完成条件。输入可以引用本次请求、应用提供的可信资料源，或前置节点的产出。计划提议中的工具或资料标识须来自应用提供的范围，实际读取与动作授权由执行层核验。

## 3. 层内调用与事务

首版提供两个可独立调用的 LangChain Runnable。创建入口为 `IncomingRequest → IncomingRequest`。修订入口接收可信提交上下文和 `PlanPatch`，返回已发布计划版本。`RunnableLambda` 串联校验、仓储和交接步骤。事务由 SQLite 仓储管理，规划模型调用在事务外进行。 [LangChain RunnableLambda](https://reference.langchain.com/python/langchain-core/runnables/base/RunnableLambda)

```mermaid
sequenceDiagram
    participant A as Agent 接收入口
    participant T as 创建任务 Runnable
    participant P as Planner 模型
    participant S as SQLite 仓储

    A->>T: submit(已绑定请求)
    T->>T: 校验主体、来源、负载、AgentRef 及空的 planning
    opt 已有数据库
        T->>S: 只读查询提交回执
    end
    alt 已提交相同请求
        S-->>T: 原 Task 和原 PlanRef
        T-->>A: IncomingRequest，planning 为原 PlanRef
    else 请求 ID 冲突
        T-->>A: 返回冲突
    else 已有库读取失败
        T-->>A: 返回存储读取错误
    else 无回执，开始规划
        T->>P: 原文、约束、可用资料源和能力描述
        P-->>T: 草案、补充问题或调用错误
        opt 首次遇到可恢复的问题
            T->>P: 在相同目标和授权范围内重试或修正
            P-->>T: 返回新的规划结果
        end
        alt 需要补充信息
            T-->>A: IncomingRequest，planning 为 NeedsInput
        else 计划草案通过业务校验
            T->>S: 首次发布时建库，在写事务内去重并发布
            alt 首次发布或相同提交已经发布
                S-->>T: 已发布的 Task 和确切计划版本
                T-->>A: IncomingRequest，planning 为 PlanRef
            else 并发提交的内容不同
                S-->>T: 请求冲突
                T-->>A: 返回冲突
            else 发布失败
                S-->>T: 存储发布错误
                T-->>A: 返回提交错误
            end
        else 无法恢复或修正后仍失败
            T-->>A: 返回最终的规划或计划校验错误
        end
    end
```

新请求先由 Planner 生成草案，再做业务校验，成功后才创建数据库或写入。已有数据库时，规划前可用只读连接查回执，同一请求重投直接复用原计划版本。数据库文件不存在时视为回执未命中，跳过 SQLite 连接。发布事务内再次查回执，即使并发重投同时生成了草案，也只有一份计划生效。

| 记录或交接对象 | 字段与所有者 |
| --- | --- |
| `Task` | 任务 ID 由应用生成。主体、来源、起始请求 ID、接收时间及 `AgentRef` 来自已绑定请求。目标和业务约束从通过校验的草案采纳，当前版本由仓储维护。 |
| `TaskPlan` | `PlanRef` 为 `(task_id, version)`。快照包含节点、计划级验收条件及创建时间。 |
| `PlanNode` | 节点 ID、目标、前置节点、输入引用、预期产出、所需能力（可空）、节点级验收条件。 |
| `IncomingRequest.planning` | 感知层创建时默认为 `None`。Agent 定义层补齐 `agent_ref` 后交给本层。计划发布成功补 `PlanRef`，需要资料时补 `NeedsInput(question)`。 |
| 提交回执 | `(principal_id, request_id)`、请求摘要、操作类型及其发布的 `PlanRef`。 |
| 变更记录 | 目标任务、基准版本、新版本、提交标识、主体、可选提议方及提交时间。 |

SQLite 保存任务目标、约束和计划定义。CLI 原文随请求传递，去重通过请求摘要校验。应用只把 `planning` 为 `PlanRef` 的请求交给编排接收端，并将 `NeedsInput` 的问题显示给用户。内部重投同一已绑定请求时，本层把原回执的 `PlanRef` 写入请求副本，即使 Task 的当前指针已经前进。接收端可按主体、请求 ID 和 `PlanRef` 去重。用户在 CLI 再输入同一句话时，感知层生成新的请求 ID。应用装配提供 Git 忽略目录内的数据路径，首次发布有效计划时按需初始化，自动化测试使用临时数据库。

## 4. 周报实例

输入是「写一下本周的周报」。假设应用提供了经授权的本周工作记录来源。Planner 可以提出以下草案，校验后发布为任务的计划 v1。

```mermaid
flowchart LR
    Source[("授权资料源<br/>本周工作记录")]
    Collect["1. 收集记录"]
    Summarize["2. 按项目汇总"]
    Draft["3. 起草周报"]
    Review["4. 核对事实"]
    Report["产出<br/>已核对的周报"]
    Source --> Collect
    Collect -->|记录和出处| Summarize
    Summarize -->|成果、阻塞、下一步| Draft
    Draft -->|周报草稿| Review
    Collect -->|原始记录和出处| Review
    Review --> Report
```

`Task` 的目标是交付一份有事实依据的本周周报。`TaskPlan` 保存图中的节点和依赖。例如，「核对事实」会同时依赖「起草周报」和「收集记录」，验收条件是关键结论可追溯到来源，不确定事项已标明。如果规划时缺少可用资料源且用户也未提供材料，Planner 返回补充问题，例如「本周工作记录在哪里，或可以直接贴给我吗？」如果已有可用资料源，计划可以先发布，读不到记录是执行阶段的观察，由编排决定等待补充或提出计划变更。

这个例子中的图是计划数据。编排读取它来决定派发顺序，执行结果和重试进度由编排及 Harness 维护。 [LangGraph 工作流与状态持久化](https://docs.langchain.com/oss/python/langgraph/persistence)

## 5. PlanPatch 如何发布新版

首版允许可信应用调用方提交 `PlanPatch`。提交上下文提供已验证的主体、补丁请求标识、目标 `task_id`、`base_version` 和可选提议 Agent。补丁描述有序的计划修改。Planner 可提出操作，应用负责绑定可信提交上下文。

| 操作 | 规则 |
| --- | --- |
| `add_node` | 新增完整节点，节点 ID 在暂存图内应为新 ID。 |
| `update_node` | 替换现有节点定义，并沿用节点 ID。 |
| `remove_node` | 移除已有节点，最终图中的引用须在同批操作中清理。 |
| `set_acceptance_criteria` | 替换计划级验收条件。节点级验收通过 `update_node` 修改。 |

仓储在一个写事务内检查回执、访问权和当前版本，再按顺序将操作应用到副本，校验最终图及引用范围并发布 `base_version + 1`。空补丁或内容未变化的补丁被拒绝。新版本、当前指针、变更记录和回执一起提交。旧版计划按原引用读取，已派发的工作继续用派发时的版本。

```mermaid
flowchart LR
    V1["TaskPlan v1<br/>已发布快照"]
    Patch["PlanPatch<br/>base_version = 1"]
    subgraph Write["SQLite 写事务"]
        Receipt["检查访问权和提交回执"]
        Check["核对当前版本<br/>应用操作并校验整图"]
        Commit["发布 v2<br/>更新指针、变更记录和回执"]
        Receipt -->|首次提交| Check
        Check -->|有效| Commit
    end
    V2["TaskPlan v2<br/>后续编排可选用"]
    Replay["返回原发布版本"]
    Reject["返回冲突或校验错误"]
    Run["已有执行继续引用 v1"]
    V1 --> Check
    Patch --> Receipt
    Receipt -->|同一提交重投| Replay
    Receipt -->|越权或请求冲突| Reject
    Check -->|过期或无效| Reject
    Commit --> V2
    V1 --> Run
```

## 6. 校验与失败行为

**优先在本层恢复。** 模型短暂失败、结构化解析失败和草案校验失败，共享一次额外的 Planner 调用预算。临时网络错误用原上下文重试，草案问题提供脱敏的校验原因，让 Planner 在原目标、约束和授权范围内重新生成。修正后的结果再次走完整校验，通过即正常发布，CLI 只呈现最终结果。用户需要补充资料时直接返回问题。

SQLite 的临时锁冲突可在对应阶段内部重试一次。发布重试复用同一份已校验草案和请求 ID，先确认前一事务已回滚。提交结果不明时先只读查回执，查到已提交结果则复用原版本。接收端交接失败时保留已发布记录，后续使用同一请求 ID 重投。

| 阶段 | 场景 | 对外行为和落盘结果 |
| --- | --- | --- |
| 入口校验 | 缺少 `AgentRef`、请求标识或可信主体，来源或负载不符，或入口已有 `planning` | 返回请求校验错误。跳过 Planner 和 SQLite。 |
| 回执预查 | 同一主体、同一请求 ID、相同输入 | 直接补上原 `PlanRef`。创建比对来源、绑定版本和实际输入。重复调用复用已有计划。 |
| 回执预查或发布 | 同一主体、同一请求 ID、内容或操作类型有变 | 返回请求冲突，保留原计划及回执。 |
| 规划 | 缺少完成目标所需的资料 | 返回 `planning=NeedsInput(...)` 的请求，让用户补充。跳过建库、写入和下游交接。 |
| 规划 | 模型超时、临时连接失败或结构化输出无法解析 | 在预算内内部重试或修正。失败仍存在时返回规划错误，跳过建库、写入和下游交接。模型认证、配置和权限问题直接反馈。 |
| 计划校验 | 草案能解析，但图为空、依赖成环、验收条件缺失、资料源越权或产出引用无效 | 给 Planner 校验原因，在预算内修正草案。允许 Planner 在现有授权范围内重新规划或提出补充问题。仍未通过时返回计划校验错误，跳过建库和发布。 |
| SQLite 读取 | 已有库无法打开或无法读取 | 临时锁冲突重试一次。磁盘权限、损坏或重试仍失败时返回存储读取错误。文件尚不存在按回执未命中进入规划。 |
| SQLite 写入 | 建库、写锁、写入或提交失败 | 临时锁冲突在已回滚后可重试一次。确认已提交则返回原版本；无法确认或恢复时返回存储发布失败，跳过交接。 |
| 发布后交接 | 已保存 `PlanRef`，编排接收端反馈失败 | 返回交接失败并保留已发布记录。重投同一请求时复用原 `PlanRef` 并重新交接。 |
| 用户中断 | CLI 收到 Ctrl-C | 沿现有 CLI 入口以退出码 `130` 结束。已提交的记录保留，未提交的事务回滚。 |
| 补丁与读取 | 查询或修订他人任务，或任务目标不存在 | 返回同一种任务不可访问结果。 |
| 补丁 | 基准过期，或两条不同补丁竞争同一基准 | 返回当前版本，由调用方决定是否重新提议。相同补丁重投优先返回其原发布版本。 |

## 7. 首版验收

1. 从真实 CLI 提交包含示例工作记录的周报任务，验证配置的 Planner 模型能返回结构化多步骤计划，CLI 显示计划准备回执。自动化验收使用可重复的模型替身，检查接收端收到 `planning` 为计划 v1 引用的 `IncomingRequest`，其余字段与输入一致，计划可用该引用读取。
2. 给 Planner 注入不同的可用资料源，验证请求中包含实际的资料源描述。分别验证有数据时发布计划、缺资料时返回补充问题，以及引用不存在的资料源时拒绝发布。
3. 用假模型验证结构化输出被正确转为计划对象，依赖和预期产出在交接中保留。验证简单问答可以发布一个回复节点的计划。
4. 测试首次超时后重试成功、首次计划图无效后修正成功，断言只发布一次且 CLI 只显示最终结果。测试两类可修复错误接连发生仍共享同一次额外调用。以尚无数据库的路径测试资料不全和恢复耗尽，断言没有创建数据库。另测临时锁恢复、已提交回执确认及不可恢复的读写故障。
5. 覆盖相同请求重投、冲突请求、并发重投和重开临时数据库后重投。确认重投命中回执时复用原计划且无需再次规划。
6. 通过修订 Runnable 将 v1 发布成 v2，检查版本指针、新旧快照和变更记录。重投创建请求时，交接仍使用 v1 的 `PlanRef`。验证重复补丁返回原结果，独立的过期或越权补丁被拒绝，并发变更最多发布一个新版。
7. 模拟发布完成后接收端失败，重投仍交接原 `PlanRef`。编排接入时再验收节点派发、工具调用和周报正文交付。

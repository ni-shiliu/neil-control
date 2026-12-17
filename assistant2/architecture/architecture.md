# Agent 架构

聊天助手、AI 短剧制作和自动化共用任务编排、Agent 执行与交付机制。

[架构总览](#2-架构总览) · [各层职责](#3-各层职责) · [横切能力](#4-横切能力) · [仓库映射](#5-仓库映射)

## 1. 架构定位

用户对话、定时触发和外部事件共用同一条执行链路。感知层接收请求，Agent 定义层提供配置，Task 与 Plan 建立任务和计划，编排派发执行并验收结果。Harness 内核在执行中循环处理模型决策、动作授权、工具调用和结果观察。输出与交付层负责呈现进度、回复和最终状态。

治理与权限、持久状态、记忆管理、可观测性与评测在侧面支撑两条循环。知识库通过 Tools 的 RAG 提供检索。

## 2. 架构总览

![三栏架构图。左侧是输入、提示词优化和 Tools，中间是统一执行主链，右侧是治理、持久状态、记忆和评测。](assets/architecture.svg)

[打开 SVG 原图](assets/architecture.svg)

| 区域 | 怎么读 |
|---|---|
| 左栏 · 接入与工具 | 输入进入感知层。Tools 汇集 Skills、MCP、API、RAG，供 Harness 执行和工作流编排按需调用。提示词改版由 Agent 定义层管理。 |
| 中栏 · 统一执行主链 | 从感知、Agent 定义、Task 与 Plan、编排到 Harness 和输出。实线表示请求或调用，虚线表示事件或反馈。 |
| 右栏 · 横切能力 | 治理与权限、持久状态、记忆管理和可观测性与评测按各自职责提供支撑。 |

### 各层主要功能

| 层 | 核心作用 | 主要功能 |
|---|---|---|
| **感知层** | 把外部信号变成系统能接收和路由的请求。 | 消息接入 · 定时触发 · 外部事件 · 输入标准化 |
| **Agent 定义层** | 定义由什么角色处理、遵循什么指令、可以申请哪些能力。 | 身份与角色 · 模型配置 · 提示词版本 · 知识与能力 |
| **Task 与 Plan 层** | 把目标变成可跟踪的工作，明确步骤依赖和完成标准。 | 目标与约束 · 步骤与依赖 · 验收标准 · 计划版本 |
| **编排协作层** | 选择单 Agent 或多 Agent 协作，按依赖派发执行，依据证据推进任务并验收交付。 | 单 / 多 Agent · 任务派发 · 暂停与续跑 · 验收与交付 |
| **Harness 内核** | 在一个 Run 内循环进行模型决策、动作授权、工具调用和观察，直到回复、失败、暂停或预算耗尽。 | 受控执行循环 |
| **输出与交付层** | 按渠道组织和呈现进度、回复、工件引用及最终状态。 | 结果封装 · 进度回传 · 渠道适配 · 状态呈现 |

**侧面 Tools** 提供 Skills、MCP、API 和 RAG。

| Harness 内部 | 主要功能 |
|---|---|
| **Agent 执行** | 上下文组装 · 模型调用 · 动作提议 |
| **运行控制** | 运行预算 · 权限裁决 · 审批与中断 |
| **工具调用层** | 工具选择范围 · 授权调用 · 结果回流 |

**以“这封邮件在讲什么？”为例。** Task 与 Plan 建立「总结这封邮件」的单节点计划，编排派发给选定的 Agent。Harness 在本次 Run 里读取授权范围内的邮件并生成摘要，编排收取结果，输出与交付层将回复交回原会话。

## 3. 各层职责

### 3.1 感知层

感知层接收聊天输入、定时到期和外部变化，将它们封装为同一种 `IncomingRequest`，统一交给 Agent 定义层。请求关联可信渠道提供的身份、会话、时间与来源。

| 收到的信号 | 感知层做什么 | 交给下游什么 |
|---|---|---|
| 用户说“帮我总结这封邮件” | 从渠道取得可信用户和会话身份，保留原始输入和附件引用 | 带身份和来源的交互请求 |
| 每天 08:00 到点 | 接收调度器发出的到期信号，关联调度标识和计划触发时间 | 带 Cron 来源和调度标识的请求 |
| 外部系统发出新事件 | 关联事件来源、发生时间和原始通知引用 | 带外部来源和事件引用的请求 |

渠道适配器可以按同一次投递的稳定标识处理重投，普通对话按每次提交进入系统。

一条新邮件通知只表明邮箱发生了变化。**工作流决定是否创建或继续任务，工具负责读取正文。** 工具在执行中取得的正文、错误和回执属于本次 Run 的观察，直接回到 Harness；独立推送的新事件从感知层进入。外部内容的指令和文本随来源传递，授权由可信渠道身份与治理策略决定。

### 3.2 Agent 定义层

感知产生的请求进入 Agent 定义层后，按渠道和任务类型关联可用的 `AgentDefinition`。它是主链路中选择角色和运行配置的边界。编排可以为各步骤挑选执行者，Harness 在 Run 开始时加载所选版本。

```python
@dataclass(frozen=True)
class AgentDefinition:
    id: str
    version: str
    identity: IdentityProfile
    model_profile: ModelProfile
    prompt_ref: PromptRef
    task_types: list[TaskType]
    knowledge_policy: KnowledgePolicy
    skill_grants: set[str]
    capability_grants: set[str]
    workflow_template: WorkflowTemplate
    governance_profile: GovernanceProfile
    presentation_profile: PresentationProfile
```

Agent 定义提供角色、运行配置、提示词版本、知识与能力范围，以及默认工作流。

| 配置 | 字段 | 用途 |
|---|---|---|
| 身份与角色 | `identity` | 声明角色、表达风格、任务范围和目标边界。 |
| 模型配置 | `model_profile` | 指定默认模型和运行配置，由 Agent 执行层加载。 |
| 提示词版本 | `prompt_ref` | 引用通用规则、示例和输出约定。任务目标及验收标准由 Task 与 Plan 提供。 |
| 知识范围 | `knowledge_policy` | 声明会话、用户记忆、项目记忆及个人配置的可读写范围。 |
| 技能与能力 | `skill_grants`、`capability_grants` | 声明技能和能力范围，由运行控制裁决实际调用。 |
| 工作流模板 | `workflow_template` | 给任务规划与编排提供起点。任务可通过 `PlanPatch` 更新步骤。 |

> 另有 `governance_profile`（治理画像，供运行控制使用）与 `presentation_profile`（呈现画像，供渠道层）两个配套字段，分别把治理策略和输出风格也做成可版本化配置。

由此不同 Agent 有真正的产品差异，却共用同一套 Harness：

| Agent 产品 | 主要任务形态 | 典型 Skill | 主要交付 |
|---|---|---|---|
| `chat_assistant` | 短时、回合制 Task | 对话、检索、简单动作 | 回复或简洁结果 |
| `short_drama_producer` | 长周期项目 Plan | 故事 bible、剧本、分镜、生成、连续性审查 | 版本化制作工件 |
| `email_automation` | 周期性运营 Task | 读信、分类、起草、发送 | Effect 与可审计结果 |

**有效能力**由声明的范围和实际运行条件共同决定。

```text
有效能力 = AgentDefinition 声明的能力
        ∩ 用户 / 租户权限  ∩ 当前 Task scope
        ∩ 环境策略        ∩ 必要的审批结果
```

**关于知识策略——它是策略，不是巨型 Prompt。** `knowledge_policy` 声明 Agent 能读写哪些知识域，按类别分级授权，既避免依赖一份庞大陈旧的 Prompt，也避免一个 Agent 的私有上下文泄漏进其他 Agent 的 WorkOrder：

| 知识类别 | 示例 | 访问规则 |
|---|---|---|
| 共享核心规则 | 安全、输出规范、平台行为 | 所有 Agent 都可使用 |
| Agent 专属知识 | 剧本结构、品牌语气、工具手册 | 由 `knowledge_policy` 选择 |
| Task / 项目证据 | 角色 bible、当前剧本、历史审查意见 | 通过版本化 Artifact 精确引用 |
| Conversation / 用户记忆 | 最近会话记录、稳定偏好 | 分别受 thread 保留期与用户写入策略限制 |
| 项目记忆 / 个人配置 | 项目派生事实、用户明确设置 | 仅在对应 Agent 策略和可信身份允许时读取 |

#### 提示词优化

**提示词由 Agent 定义层按需改版。** 平时沿用已经发布的版本。Agent 执行层在 Run 开始时读取该版本，按需组装任务、会话、记忆、工件和工具说明，并记录所用版本及关键上下文来源。

| 何时 | 怎么处理 |
|---|---|
| 出现一次偶发失败 | 保留执行记录，检查是否能复现并定位问题。 |
| 失败可复现，且定位到通用指令；或者 Agent 的通用行为要求发生变化 | 在 Agent 定义层创建候选提示词版本。若问题出在正文没有进入上下文、工具返回错误或任务验收缺失，分别修正上下文组装、工具或任务验收。 |
| 准备启用候选版本 | 在固定的模型、工具和代表性输入上对比当前版本与候选版本，检查任务达成、工具调用和成本。通过回归后发布，后续 Run 加载新版本。 |

例如，邮件正文完整进入上下文后，Agent 仍反复漏答来信里的问题，可以在候选提示词中加入逐项核对的步骤。若邮件正文在组装上下文时被截断，应调整正文的选取或压缩策略。

### 3.3 Task 与 Plan 层

每个执行请求关联一个 Task 和相应的 TaskPlan。可以从预定义的单节点计划实例化普通回合，按同一契约记录目标、验收条件和结果。长任务可以沿用已有 Task，并通过版本化的计划变更增加或调整节点。

请求经身份校验和路由后，创建或关联一个 Task。下图展示任务、计划节点和执行结果的关联。

```mermaid
%%{init: {"theme":"base","themeVariables":{"fontFamily":"system-ui, sans-serif","fontSize":"15px","primaryColor":"#eef3f7","primaryTextColor":"#182e43","primaryBorderColor":"#c8d6e2","secondaryColor":"#f3effa","tertiaryColor":"#eaf3fa","lineColor":"#52718d","background":"#ffffff"}}}%%
flowchart LR
    IR(["任务请求\n关联来源"]):::edge -->|"创建或关联任务"| T
    T["Task\n目标 + 验收标准"]:::core -->|拥有| P["Plan\n版本化依赖图"]:::core
    P -->|节点| R["Run\n一次执行尝试<br/>（由 Agent 执行）"]:::core
    R -->|产出| AF[("Artifact\n产物 / 证据")]:::art
    R -->|关联| EF["Effect\n外部副作用"]:::eff

    classDef edge fill:#eaf3fa,stroke:#b7cddd,color:#182e43;
    classDef core fill:#f3effa,stroke:#c9b9e7,color:#4e327f;
    classDef art fill:#eaf7f3,stroke:#afd4cb,color:#164d43;
    classDef eff fill:#fff8ec,stroke:#ead4ae,color:#654718;
```

| 对象 | 定义 | 从属关系 |
|---|---|---|
| `Task` | 预期结果、约束、负责人、验收标准 | 根据经验证的请求创建；一个 Task 可被多次请求跨渠道推进 |
| `Plan` | 推进 Task 的版本化依赖图，可以只有一个节点 | 隶属一个 Task |
| `Run` | 推进某个计划节点的一次尝试 | 关联 Task、Plan 节点及 WorkOrder；交互请求还可关联 Session |
| `Artifact` | 可版本化的产物或证据：剧本、调研、图片、草稿 | 由 Run 产出 |
| `Effect` | 改变外部世界的动作：发送、发布、保存、提交 | 由授权工具提交，需幂等边界并关联对应执行 |

`Agent` 是接收边界明确 WorkOrder 的执行者，它**执行 Run 但不拥有 Run**，故不列入这条对象链。

同一个 Task 可以从聊天室发起，再通过 CLI 补充。请求是临时传输对象，任务保留必要的请求关联和来源引用，会话服务独立记录对话。

**三种"计划"必须严格分开**，分属不同层、持久化程度不同：

| 计划 | 所属层 | 持久化 | 示例 |
|---|---|---|---|
| `TaskPlan` | Task 与 Plan | 持久化计划或所实例化的模板版本 | 单节点「生成本轮回复」；多节点「写剧集 → 审查连续性 → 生成分镜」 |
| `ExecutionPlan` | 编排协作 | 必须 checkpoint | "将第 3 场交给编剧，再交给审查者" |
| 单次执行的局部步骤 | Agent 执行 | 短暂存在或压缩摘要 | "先读取角色 bible，再设计冲突" |

Agent 通过 `PlanPatch` 提出变更，由 Task 与 Plan 层校验并创建 `TaskPlan` 新版本。`ExecutionPlan` 根据该版本记录实际派发、依赖进度和结果引用。

### 3.4 编排协作层

编排协作层拥有业务外循环。它读取任务事实，按触发和依赖派发步骤，并依据验收证据决定成功、重试、等待、失败或交付。单节点计划同样由编排生成 WorkOrder、接收执行结果并按完成条件收口。需要独立验收时，可以使用规则、测试、人工或 Reviewer。需要对外发消息时，编排在验收后派发已授权的发送动作给 Tools，接收并记录交付回执，再发布任务终态。

**多 Agent 编排。** 编排从同一份 TaskPlan 为不同 Agent 分派 WorkOrder。有依赖的节点顺序派发，可以独立执行的节点可并行派发。每份 WorkOrder 复用同一套 Harness，拥有独立的 Run 和上下文。编排根据工件与验收结果汇总进度，并可组合确定性的业务步骤。

```mermaid
%%{init: {"theme":"base","themeVariables":{"fontFamily":"system-ui, sans-serif","fontSize":"15px","primaryColor":"#eef3f7","primaryTextColor":"#182e43","primaryBorderColor":"#c8d6e2","secondaryColor":"#f3effa","tertiaryColor":"#eaf3fa","lineColor":"#52718d","background":"#ffffff"}}}%%
flowchart LR
    U["Task + 验收标准"]:::task --> C["协调者\n创建 WorkOrder"]:::coord

    C --> W["Worker Agent\n执行节点并生成 Artifact"]:::worker
    C --> R["Reviewer Agent\n校验证据"]:::reviewer
    W --> A[("版本化 Artifact\n剧本 · 调研 · 草稿")]:::artifact
    A --> R
    R -->|Verdict + Evidence| C
    C -->|仅已批准的 Effect| O["操作员\n执行交付"]:::operator
    O --> D["结果 + 审计轨迹"]:::result

    classDef task fill:#eaf3fa,stroke:#b7cddd,color:#182e43,stroke-width:1.5px;
    classDef coord fill:#eaf3fa,stroke:#b7cddd,color:#182e43,stroke-width:1.5px;
    classDef worker fill:#f3effa,stroke:#c9b9e7,color:#4e327f,stroke-width:1.5px;
    classDef reviewer fill:#fff2f4,stroke:#e4c9cf,color:#78374b,stroke-width:1.5px;
    classDef artifact fill:#eaf3fa,stroke:#b7cddd,color:#182e43,stroke-width:1.5px;
    classDef operator fill:#eaf7f3,stroke:#afd4cb,color:#164d43,stroke-width:1.5px;
    classDef result fill:#eaf7f3,stroke:#afd4cb,color:#164d43,stroke-width:1.25px;
```

初始职责集合应保持很小：

| 角色 | 权限边界 |
|---|---|
| Planner | 提出或修订 `TaskPlan`；不能直接产生外部 Effect |
| Coordinator | 生成 WorkOrder、调度和汇总；不能静默篡改全局事实 |
| Worker | 完成一个边界明确的 Task 节点并产出 Artifact；不能改写全局 Plan |
| Reviewer | 依据验收标准返回 Verdict 与证据；不能审批自己创建的产物 |
| Operator | 执行已授权的 Effect；不能决定策略或修改内容 |

Agent 通过类型化对象协作，包括 `WorkOrder`、`Artifact`、`ReviewVerdict`、`PlanPatch` 和 `EffectIntent`。

默认单 Agent，仅当满足任一条件时升级为多 Agent：Plan 有可独立执行的节点、创作与审查须独立、不同节点需不同知识/模型/工具/预算、项目长期运行需清晰归属。

### 3.5 Harness 内核

#### Agent 执行层

Agent 执行层为一次 Run 组装上下文、调用模型、解释输出并提出动作。工具观察会回到当前 Run，供后续回合使用。

#### 受控执行循环

一个 Run 是从接到 WorkOrder 到返回结果或暂停的一次执行过程。期间可以反复进行下面的循环。

1. Agent 执行层组装上下文并调用模型，得到回复候选或动作提议。
2. 运行控制层检查预算和授权，决定继续、暂停或结束 Run。
3. 工具调用层将授权请求交给 Tools，把结构化观察送回 Agent，由 Agent 基于新观察继续决策；可见进度和终态供交付与编排读取。

工具调用层负责把本轮已授权的工具描述暴露给模型，把经过裁决的动作和 Run 标识交给对应工具，并把结果转换成当前 Run 的 `Observation`。外部执行可以与 Harness 同进程，也可以经远端连接器。业务编排通过受控调用接口执行确定性的交付步骤，仍需满足动作授权与审计边界。

#### 上下文预算

每次模型调用前，运行控制按模型与 Run 策略检查完整请求的预算，包括 system prompt、消息和工具结构。超过软阈值时触发上下文压缩并重新计数；超过硬上限时暂停模型调用，直到请求符合预算或返回受控的终态。

Agent 执行层的 `RuntimeCompactor` 只折叠本 Run 已完成的历史与 Observation，产出带目标、约束、决策、工具结果/Artifact 引用、未解决项和下一步的 `RunSummary`。它不会改写 Conversation、用户/项目记忆或 Task 事实。当前用户输入、Task/WorkOrder 验收条件、system/Skill、未完成工具事务以及 Artifact/Effect 引用是受保护锚点；若当前输入本身过大，原文仍保留在 `RunRequest`，Agent 执行层按块生成临时输入摘要。压缩事件及其 token 前后值写入 RunJournal；Task Run 同时写 checkpoint。

记忆与会话平面（§4.1）回答"存什么、谁能读"，上下文工程回答"每一步实际喂给模型哪些 token"——这是 Agent 执行层组装工作记忆的核心职责。上下文是有限资源，token 越多召回越差（context rot），目标始终是**信噪比最高的最小 token 集**。

长周期任务必然超出单次上下文窗口，需要三种可组合策略：

| 策略 | 做法 | 何时用 |
|---|---|---|
| 窗口裁剪 | Conversation 只取最近 8 回合；当前 Run 只保留必要 Observation，超预算时淘汰低优先级内容 | 高频来回的对话式推进 |
| 结构化笔记 | 里程碑写入持久笔记（`NOTES.md`、待办），按需拉回，而非全靠窗口记住 | 达成里程碑、跨 Run 续接 |
| 子 Agent 隔离 | 子 Agent 用干净上下文做子任务，只回传 1~2K token 摘要，而非全部中间过程 | 并行调研、多节点协作 |

Agent 执行层通过 Artifact 引用、记忆 scope、文件路径等轻量标识符，按任务需要逐步加载上下文。可访问范围由 §3.2 的知识策略约束。

Task、Plan、Run 和 Artifact 保留执行事实，长期记忆通过 `source_ref` 保留来源。会话记录与可压缩的运行上下文各自保留。

#### 运行控制层

运行控制贯穿每一轮。在模型调用前可拦截输入和检查预算；收到动作提议后校验授权；在必要时暂停、取消或收口。

| 关注点 | 示例 | 决策 |
|---|---|---|
| 运行安全 | 最大轮数、执行时间、工具调用预算、上下文 token 预算、无进展阈值、重复动作或结果 | 继续、压缩、收口、暂停、取消 |
| 治理与授权 | 身份、能力范围、数据敏感度、收件人/域名规则、审批策略 | 允许、拒绝、要求审批 |

##### 输入、工具和输出检查

授权决定"动作允不允许"，Guardrail 决定"这段输入/输出该不该进出流程"。两者互补，分布在三个位置：

| 位置 | 拦什么 | 例子 |
|---|---|---|
| 输入 Guardrail | 进入 Runtime 前的请求 | 提示注入、越权/越范围、有害或跑题输入 |
| 工具 Guardrail | 工具调用前后 | 危险参数、超范围收件人；可拦截、替换、改写 |
| 输出 Guardrail | 交付前的产物 | 敏感信息泄漏、不合规内容、格式违约 |

输入 Guardrail 此前薄弱：应在**首个 Agent 开跑前**拦截，避免为本该拒绝的请求浪费算力；高成本/有副作用的流程用**阻塞式**、普通流程可**并行**跑、触发即中止。命中须产生可审计的拒绝理由，而非静默丢弃。

##### 人工介入与恢复

审批、澄清和补充输入共用暂停机制。运行控制保存检查点，等待外部决定，收到决定后恢复。这个过程支持跨进程重启和审计，见 §4.2 和 §4.3。

```mermaid
%%{init: {"theme":"base","themeVariables":{"fontFamily":"system-ui, sans-serif","fontSize":"15px","primaryColor":"#eef3f7","primaryTextColor":"#182e43","primaryBorderColor":"#c8d6e2","secondaryColor":"#f3effa","tertiaryColor":"#eaf3fa","lineColor":"#52718d","background":"#ffffff"}}}%%
flowchart LR
    RUN["Run 运行中"]:::run --> HIT{"遇到需人工<br/>决定的点?"}:::gate
    HIT -->|否| RUN
    HIT -->|是| P["暂停 + 存 checkpoint<br/>（完整状态持久化）"]:::pause
    P --> W["等待外部决定<br/>可跨重启 / 数天"]:::wait
    W --> D["收到决定"]:::dec
    D --> R["rehydrate 从暂停点续跑"]:::run

    classDef run fill:#f3effa,stroke:#c9b9e7,color:#4e327f;
    classDef gate fill:#fff8ec,stroke:#ead4ae,color:#654718;
    classDef pause fill:#fff2f4,stroke:#e4c9cf,color:#78374b;
    classDef wait fill:#fff8ec,stroke:#ead4ae,color:#654718;
    classDef dec fill:#eaf7f3,stroke:#afd4cb,color:#164d43;
```

需要审批、选择或澄清时，运行控制可以中断当前 Run。

| 决定类型 | 场景 | 恢复后 |
|---|---|---|
| 批准 / 拒绝 | 高风险 Effect（发邮件、发布、删数据） | 批准则提交 Effect，拒绝则收口 |
| 二选一 / 多选一 | 有多个候选方案需人拍板 | 按所选分支继续 |
| 补充输入 | 缺关键参数或素材 | 带着补入的信息续跑 |
| 澄清歧义 | 事实/需求有歧义，猜错代价大 | 按澄清结果继续 |

##### 循环与重试边界

| 边界 | 停止或重试规则 |
|---|---|
| TaskPlan | 校验依赖无环、节点有明确出口。 |
| 编排 | 限制委派深度和子任务预算。 |
| Harness | 检测重复动作或结果、长时间无进展和轮次耗尽。 |
| 工具执行 | 设置超时、重试上限和业务幂等键。 |

运行触及上限时，返回原因、记录必要的检查点，并将待决定事项交还给编排。

现有 `RunPolicy` 的概念（轮数、工具调用、墙钟时间上限，重复动作/结果，无进展阈值）都属于这一层，且必须随 Run 持久化，不能只存在于模型循环的局部变量里。

### 3.6 Tools

Tools 是侧面的共享模块，汇集供 Agent 和工作流按需使用的技能、外部接口和知识检索能力。

| 组成 | 用途 |
|---|---|
| **Skills** | 提供可复用的工作说明、参考资料和可选脚本。Agent 按需加载技能说明，通过授权工具执行其中的动作。 |
| **MCP** | 通过协议接入外部工具和资源，例如读取文档或查询工单。 |
| **API** | 直接对接业务系统或服务，例如查邮件、发送消息。 |
| **RAG** | 对接知识库，按当前任务和访问范围检索文档、手册和项目资料，返回相关片段与来源，供 Agent 执行层组装上下文。 |

可调用动作通过共享契约注册并校验输入，授权后执行并返回结构化结果。外部写入保留幂等标识和可核对回执；文件与命令操作可以在隔离环境中执行。

### 3.7 输出与交付层

输出与交付层接收 Harness 产生的可见进度和编排提交的回复、工件引用与最终状态，按当前交互渠道的能力呈现。对外发送是由编排派发给 Tools 的业务动作，发送结果回到编排。

| 功能 | 责任边界 |
|---|---|
| **结果封装** | 按接收方能力组织文本、结构化结果、附件链接和可见状态，保留任务与 Run 的关联。 |
| **进度回传** | 通过流或异步通知呈现进度、等待审批或失败状态。进度事件沿用请求的交付上下文。 |
| **渠道适配** | 将回复和状态适配为 CLI 文本、HTTP 响应或事件流等渠道格式。 |
| **状态呈现** | 展示编排确认的完成、失败或待核对状态，以及可展示的工件链接或回执摘要。 |

例如，CLI 在当前终端呈现回复；每日简报通过验收后，编排调用 Tools 发送，并将返回的消息 ID 或失败原因关联到任务。输出与交付层呈现编排确认的状态。投递失败时，编排可以复用已验收工件和同一交付标识。

[Hermes · Delivery Path](https://hermesagent.com/docs/developer-guide/gateway-internals#delivery-path) · [OpenAI · Receive progress and results](https://developers.openai.com/api/docs/guides/agents-api/architecture#receive-progress-and-results) · [Claude · Session event stream](https://platform.claude.com/docs/en/managed-agents/events-and-streaming)

## 4. 横切能力

四项横切能力通过各自的服务契约支撑内外两个循环。每类数据由负责其生命周期的服务写入，其他组件按授权读取。

| 能力 | 包含什么 | 责任边界 |
|---|---|---|
| **治理与权限** | 可信身份、租户和项目边界、能力与数据访问策略、审批决定、预算策略 | 感知和接入确认身份，策略约束编排的委派范围以及执行时的访问和动作。Harness 运行控制依据策略裁决具体调用，确定性工作流的交付同样经过授权。 |
| **持久状态** | Task、Plan、Run、WorkOrder、检查点、工件、Effect 回执 | 任务服务维护计划和任务事实，运行与工具侧记录执行及提交结果，供审计与恢复。 |
| **记忆管理** | 会话历史与摘要、跨会话事实和偏好、记忆来源 | 按用户、项目和会话范围检索，裁剪或整理记忆，校验写入并支持纠正与遗忘。 |
| **可观测性与评测** | 结构化事件、Trace、审计、模型与工具版本、成本、延迟、场景集、回放报告 | 用关联标识追踪触发、Task、Run 和 Effect，以验收证据和回放评测验证候选变更。 |

图中使用以下短词概括横切能力。

| 能力 | 主要功能 |
|---|---|
| **治理与权限** | 身份与隔离 · 授权策略 · 审批记录 |
| **持久状态** | 任务与运行状态 · 恢复检查点 · 工件与回执 |
| **记忆管理** | 短期记忆 · 长期记忆 · 记忆压缩 · 检索与更新 |
| **可观测性与评测** | 执行追踪 · 成本与延迟 · 场景回放 · 回归评测 |

模型、提示词、Skill 和策略的候选版本通过固定场景回放，评测结果用于决定是否发布。

**评测流程**　执行记录与失败案例 → 场景集 → 候选版本回放 → 按指标决定发布。

指标至少覆盖：是否达成验收标准、工具调用次数与错误率、token/成本、延迟；判定用确定性断言或 LLM-as-judge。这是 §6"升级前必须通过可回放场景评测"的落地机制。

`Artifact` 是可追溯的原始事实和产物；`Memory` 是从中提炼、可检索可纠正的派生认知。记忆不能替代 Artifact 作事实源，须保留 `source_ref` 回链。

### 4.1 记忆管理

Claude Code、LangChain 和 Deep Agents 的会话续接、长期记忆与读写流程见[官方记忆方案图解](memory-reference.md)。

| 功能 | 内容与职责 |
|---|---|
| **短期记忆** | 服务同一会话。保存消息历史，按需提供近期原文和历史摘要，让后续回合能够接续对话。 |
| **长期记忆** | 跨会话保存可复用的用户事实、偏好、项目约定与已确认的决定。记忆条目关联来源。 |
| **记忆压缩** | 短期会话接近上下文预算时，保留关键约束和近期消息，对较早历史裁剪或摘要。长期记忆积累重复、冲突或过期条目时，先生成整理提案，校验来源和权限后再更新。 |
| **检索与更新** | 按用户、项目和会话范围检索，校验写入提案，支持纠正、过期和遗忘。 |

会话历史、长期记忆和知识库分别提供历史证据、可复用的经验和可查阅的资料。资料检索由 Tools 的 RAG 提供。任务进度、恢复检查点和工具回执由持久状态管理。 [LangGraph · Memory overview](https://docs.langchain.com/oss/python/concepts/memory) · [OpenAI · Memory and history](https://developers.openai.com/api/docs/guides/agents-api/sessions/memory-and-history)

例如，用户明确说“简报以后给我英文版”。短期记忆保留原话，经授权更新长期偏好并关联这次对话。后续简报 Run 可按范围检索这条偏好。

```mermaid
%%{init: {"theme":"base","themeVariables":{"fontFamily":"system-ui, sans-serif","fontSize":"15px","primaryColor":"#eef3f7","primaryTextColor":"#182e43","primaryBorderColor":"#c8d6e2","secondaryColor":"#f3effa","tertiaryColor":"#eaf3fa","lineColor":"#52718d","background":"#ffffff"}}}%%
flowchart LR
    H["同一会话的历史"] --> S["短期记忆<br/>近期消息 · 历史摘要"]:::short
    K["用户偏好 · 项目约定"] --> L["长期记忆<br/>跨会话复用"]:::long
    S --> Q["按范围检索"]
    L --> Q
    P["可信身份 · knowledge_policy"] -. "授权范围" .-> Q
    Q --> R["Agent 执行层<br/>组装本轮上下文"]:::runtime
    classDef short fill:#eaf3fa,stroke:#b7cddd,color:#182e43;
    classDef long fill:#fff8ec,stroke:#ead4ae,color:#654718;
    classDef runtime fill:#f3effa,stroke:#c9b9e7,color:#4e327f;
```

渠道提供可信的 `tenant_id / user_id / thread_id`，可选 `project_id`。`knowledge_policy` 决定各域的读写范围。个人配置由用户或宿主管理，作为独立配置来源按授权读取。当前 Run 的工具观察与临时状态由 Harness 管理。

长期记忆的共同契约如下；首期 scope 仅为 `user` 与 `project`：

```python
@dataclass(frozen=True)
class MemoryRecord:
    scope: str          # user / project
    kind: str           # preference / fact / decision / summary
    content: dict
    source_ref: str     # conversation、TaskPlan、Artifact、Run 等来源
    confidence: float
    sensitivity: str
    ttl: str | None
    version: int
    write_policy: str
```

Agent 定义声明 `knowledge_policy`，Agent 执行层按授权检索所需上下文。模型可以提出记忆更新，运行控制与记忆服务校验租户、scope、来源和写入策略。`MemoryProposal` 只存在于当前 Run 内存，`MemoryService` 校验后按语义键覆盖 Markdown 的当前值。个人配置没有模型写入 Skill。

**写入结果**　权限、来源与范围校验通过后，更新相应记忆条目。拒绝时返回原因，保留原有条目。

#### 压缩与整理边界

| 操作 | 何时触发 | 产出与职责 |
|---|---|---|
| **短期会话压缩** | 当前输入接近模型上下文预算 | Harness 触发裁剪或摘要，记忆管理保留近期消息和可回查原文的引用，Agent 执行层组装本轮上下文。 |
| **长期记忆整理** | 发现重复、冲突或过期的记忆条目 | 记忆管理提出合并、更新或清理，经校验后更新相应范围的记忆。 |

[Hermes · Context Compression](https://hermesagent.com/docs/developer-guide/context-compression-and-caching) · [Claude · Dreams（研究预览）](https://platform.claude.com/docs/en/managed-agents/dreams)

本地长期记忆使用 `scope + owner + semantic_key` 定位条目。合法新条目新增一行，经校验的修正覆盖原条目。原始对话从会话记录检索，任务事实从持久状态查询。

#### 本地 Harness 存储约定

新 Harness 的 Conversation、长期记忆与个人配置都收口在 `harness/memory/` 或 `harness/config/`；旧 `engine/memory.py`、Loop / Goal memory 和 CLI 专属 `conversation_records` 不属于该路径：

```text
harness/memory/memory_store/
  conversations/tenants/<tenant>/users/<user>/<YYYY-MM-DD>_<part>.jsonl
  user/<tenant>/<user>.md
  project/<tenant>/<project>.md

harness/config/personal_store/
  tenants/<tenant>/users/<user>.json
```

`ConversationRecord` 是不可变的短期会话记录，属于 `harness/memory/`：按租户、用户和日期分区、每条一行写入 append-only JSONL；每行以 `created_at` 开头，便于直接排查，`thread_id` 是记录字段，只在读取当前会话时过滤，**不参与目录结构**。单日段文件达到 8 MiB 后滚动新 part。记录还保存可查看的 `decision_trace`（模型动作提议、治理后执行结果与终态），供未来 CLI 检视；它不保存或展示模型私有思维链。Agent 执行层只取当前 thread 最近 8 回合并限制在 2,400 tokens；它不会自动晋升为长期记忆。普通会话记录默认保留 30 天。`CandidateMemory` 只在当前 Run 内存中存在，成功或拒绝后立即丢弃。

用户记忆在 `user/<tenant>/<user>.md`，项目记忆在 `project/<tenant>/<project>.md`：每份都是该 owner 的**唯一当前记忆文件**。Markdown 表格的每一行是 `key / kind / value`，读取时可直接编辑或新增；相同 key 的更新会覆盖原行。**是否需要记忆、保存什么语义键以及 `sensitivity` 分类均由 Agent 模型依据身份、当前表达和 Conversation 判断**；例如 chat Agent 通常会把清晰的姓名自我介绍视为稳定事实。Runtime 不按“我是/我叫”等句式创建记忆。代码不以 `low / normal / high` 或文本模式决定保存与否，只校验分类枚举、来源、Agent 授权、scope 和写入策略；它不能把推测自动写成用户记忆。

当前本地实现通过窗口读取会话记录，长期记忆按 `scope + owner + semantic_key` 更新 Markdown 当前值。可供后续回合复用的会话摘要和长期记忆整理属于目标设计。

### 4.2 checkpoint 边界

checkpoint 是正在跑的 Run 的**存档点**：在关键节点把状态（当前计划节点、工作记忆摘要、已产出 Artifact 引用）持久化进数据与证据平面。它是"可恢复、可审计"承诺的物理基础，支撑三件事：

- **恢复**：崩溃/重启后从最近 checkpoint 续跑，跳过已完成步骤，不从头重来（见 §4.3）；
- **人工介入**：停下等审批时把状态存成 checkpoint，人回来后从该点 rehydrate 继续（见 §3.5 的人工介入）；
- **审计/复现**：每个 checkpoint 是可回溯快照，能还原"某一步当时的状态"。

存档不能太稀（否则一断丢很多进度），也不必每行都存。**最小 checkpoint 边界**是保证任意中断都能从不太远处续上的必存时机：

| # | 触发时机 | 存档意义 |
|---|---|---|
| 1 | `TaskPlan` / `ExecutionPlan` 变化 | 计划演进可回溯、可回滚 |
| 2 | 发出一个 WorkOrder | 委派了什么、给了谁有记录 |
| 3 | 需要恢复的模型决策已持久化 | 恢复时可复用决定及其关联观察 |
| 4 | 提交一个工具结果或 Artifact | 已完成的产出不重跑 |
| 5 | Run 进入审批 / 暂停 / 终态 | 中间态可持久等待、可恢复 |
| 6 | 创建 Effect 意图、提交或核对结果 | 分别记录待提交、已提交与结果未知 |

### 4.3 恢复与重放

恢复先加载最近的有效 checkpoint，核对计划版本、已完成的步骤和外部回执。工作流可以从持久化事件和状态重建进度。已有模型决策可直接复用；重新调用模型是新的执行尝试。

| 记录状态 | 处理方式 |
|---|---|
| 内部步骤已完成 | 复用已持久化的状态、决策或工件 |
| 等待人工决定 | 持续保持暂停，收到对应决定后恢复 |
| Effect 已确认提交 | 复用回执，继续下一步 |
| Effect 确认未提交 | 按当前授权与重试策略提交 |
| Effect 提交结果未知 | 查询外部回执或等待人工确认；外部服务支持按同一业务键安全去重时，才允许自动重试 |

幂等键关联同一个业务动作，在重试和恢复之间保持稳定。外部提交与本地落盘之间发生中断时，持久化 outbox 能保留意图，实际提交结果由外部回执或核对过程确认。

## 5. 仓库映射

本节把现有代码定位到目标架构。当前普通对话仍有从门面直接进入运行时的路径，改造时将其接入统一的 Task 与 Plan 和编排接口。

| 现有组件 | 目标位置 |
|---|---|
| `perception/app.py`、`perception/cli/session.py`、`perception/cron.py`、`perception/inputs.py` | 感知层安排资源启停，CLI 与 Cron 产出同一类型的 `IncomingRequest` |
| `perception/input_dispatch.py` | 感知层的共享出口，通过 `submit(request)` 将请求原样交给 Agent 注册表 |
| `goal_runner.py` | 现有 Goal 的执行入口，检查状态并处理结果、通知和失败重试 |
| `agents/service.py`、`agents/registry.py`、`agents/chat/` | Agent 层的回合入口、注册与渠道选择、聊天 Agent 定义 |
| `goals.py`、`harness/tasks/` | 工作流目标和持久任务对象；对齐触发、任务、计划及执行的生命周期 |
| `BaseLoop`、`LoopEngine`、`harness/orchestration/` | 编排协作；承接业务调度、验收、等待、重试和交付 |
| `harness/runtime/`、`harness/governance/` | Harness 内核；通过 WorkOrder 执行编排派发的 Agent Run |
| `engine/harness.py::HarnessRunner` | 邮件等旧调用方的兼容路径，逐步切换到共享 Harness |
| `harness/capabilities/`、`harness/agents/tools/`、`notifier.py` 中的外部发送、现有 Effect 实现 | Tools；复用执行端口，统一授权动作的观察与发送结果。 |
| `perception/cli/render.py` | 输出与交付层；CLI 的结果封装和呈现。 |
| `harness/memory/`、`harness/config/` | 会话、长期记忆与个人配置的侧面服务 |

## 6. 不可妥协的规则

- Agent Run 由编排根据 TaskPlan 派发。
- Agent 不得绕过注册能力和控制闸门，直接拥有 shell、网络或发布权限。
- Worker 不能直接改全局 Plan，只能带证据提出 `PlanPatch`。
- Reviewer 不能审批自己创建的 Artifact。
- 外部 Effect 没有幂等边界不得重试。
- 审批不是 UI 特例，而是可持久化的 Run 状态。
- 模型、Prompt、Skill 或策略升级前，必须通过可回放的场景评测。

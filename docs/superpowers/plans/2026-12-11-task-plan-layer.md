# Task 与 Plan 层实施计划

> **For agentic workers:** Use superpowers:executing-plans or superpowers:subagent-driven-development when implementing this plan. Work through the checkboxes in order.

**目标**：让 `assistant2` 把已绑定 Agent 的 CLI 请求拆成可执行步骤，保存并交接计划 v1，同时提供可并发校验的 `PlanPatch` 发布入口。

**架构**：应用复用 Agent 定义层的接收接口，将绑定后的请求交给 LangChain 创建 Runnable。Task 与 Plan 层调用 Planner、校验计划并提交 SQLite，返回补齐 `planning` 的同类型请求。修订走独立的同步入口。

**技术栈**：Python 3.11+、LangChain 1.5.3、Deep Agents 0.7.48、`langchain-openai` 1.8.8、Pydantic 2、标准库 `sqlite3`、pytest。

**规格**：[Task 与 Plan 层设计](../specs/2026-12-11-task-plan-layer-design.md) · [Agent 定义层交接](../specs/2026-12-10-agent-definition-layer-design.md#1-分层交接)

## 全局约束

- 在 `assistant2/task_plan/` 从零实现。跨层继续使用现有 `IncomingRequest` 与 `AgentRef`，工具、调度和运行时的接线由下游阶段负责。
- 自由文本默认通过 LangChain Planner 生成计划。周报示例应能产出可检验的多步骤依赖图，简单对话可产出一个节点。Planner 只接收应用提供的资料源和能力描述。
- 创建入口的输入与输出均为 `IncomingRequest`。需要补充资料时写入 `planning=NeedsInput(...)`，创建成功时写入 `planning=PlanRef(...)`。首版 CLI 的执行终点为计划准备回执。自动触发重规划、派发、工具读取、结果验收和最终周报由编排与 Harness 接入。
- 新请求先调用 Planner 并校验计划，再建库和开启 SQLite 写事务。已有数据库时只读预查回执，去重键为 `(principal_id, request_id)`。创建和修订共享该命名空间，并核对操作类型及输入摘要。
- 每个新建请求最多调用 Planner 两次。一次临时故障重试或草案修正共享额外调用预算。内部恢复成功时，CLI 显示最终结果。
- 发布对象按 `PlanRef(task_id, version)` 读取。回执永久引用该次提交的精确版本，已发布快照只追加新版本。Agent 版本继续由 `agents.json` 定义。
- 测试用临时库、合成资料和模型替身。终端启动、EOF、Ctrl-C 的现有行为保留。改动留在工作区供评审。

## 上下层交接

```mermaid
flowchart LR
    CLI["感知层<br/>原文、主体、request_id"]
    Agent["Agent 定义层<br/>依据来源绑定 AgentRef"]
    subgraph Layer["Task 与 Plan 层"]
        Submit["创建 Runnable"]
        Planner["LangChain Planner<br/>目标、步骤、依赖、验收条件"]
        Publish["校验范围与计划图<br/>SQLite 原子发布"]
        Change["修订 Runnable<br/>显式 PlanPatch"]
        Submit -->|新请求| Planner
        Planner -->|计划草案| Publish
        Change --> Publish
    end
    Prompt["CLI 显示补充问题"]
    Receiver["应用接收端<br/>首版回执 / 后续编排"]
    Execution["Harness 执行步骤"]
    Caller["可信应用调用方<br/>后续可由编排触发"]
    CLI --> Agent
    Agent -->|IncomingRequest + AgentRef| Submit
    Submit -->|IncomingRequest + NeedsInput| Prompt
    Publish -->|IncomingRequest + PlanRef| Receiver
    Receiver -. 后续派发 .-> Execution
    Caller --> Change
    Publish -->|已发布的 TaskPlan| Caller
```

| 边界 | 合同 | 所有者 |
| --- | --- | --- |
| 感知 → Agent 定义 | 原始负载、来源、主体、请求 ID、UTC 接收时间。 | 感知层组装。 |
| Agent 定义 → Task 与 Plan | 同一 `IncomingRequest[object]`，仅补齐 `agent_ref`。 | 使用现有 `build_agent_entry(..., submit=...)`，Task 层读取版本引用。 |
| Task 与 Plan → 编排接收端 | 只补齐 `planning` 的 `IncomingRequest`。下游以 `request.planning` 中的 `PlanRef` 派发，按 `get_plan(request.principal_id, ref)` 读取计划。 | 应用在数据库提交成功后调用接收端，后续编排复用 Task 与 Plan 层的只读查询接口。 |
| 编排或其他可信调用方 → 补丁 | `PatchSubmission` 含主体、补丁请求 ID、可选提议方和 `PlanPatch`。 | 调用方决定是否重规划并构造补丁；Task 层负责检查与发布。 |
| 编排 → Harness | 用计划节点的目标、输入引用和验收条件构造工作指令。 | 本期停在接收端，后续编排实现派发与去重。 |

本期应用接收端显示「任务 <任务 ID> 的计划 v<版本> 已准备。」后续编排接收端以 `(principal_id, request_id, PlanRef)` 去重。接收端在提交后失败时，重投同一已绑定请求取得原版本并再次交接。简单补充资料可以供原计划执行时读取，只有节点、依赖或计划验收需要改变时才提交补丁。

## 内部事务边界

```mermaid
sequenceDiagram
    participant A as 应用
    participant T as 创建 Runnable
    participant M as Planner 模型
    participant R as SQLite 仓储
    participant C as 编排接收端

    A->>T: 交付绑定请求
    opt 已有数据库
        T->>R: 只读查询回执
    end
    alt 回执匹配
        R-->>T: 原计划快照
        T-->>A: IncomingRequest，planning 为原 PlanRef
    else 请求 ID 冲突
        R-->>T: 返回冲突
        T-->>A: 提交错误
    else 已有库读取失败
        T-->>A: 存储读取错误
    else 无回执，开始规划
        T->>M: 请求原文、时间、可信范围
        M-->>T: 草案、补充问题或调用错误
        opt 首次遇到可恢复的问题
            T->>M: 同一请求和范围，必要时附脱敏校验原因
            M-->>T: 重试或修正结果
        end
        alt 需要补充
            T-->>A: IncomingRequest，planning 为 NeedsInput
        else 草案通过领域校验
            T->>R: 首次发布时建库，在写事务中去重并发布
            alt 首次发布或相同请求已提交
                R-->>T: 确切计划版本
                T-->>A: IncomingRequest，planning 为 PlanRef
            else 请求 ID 冲突
                R-->>T: 返回冲突
                T-->>A: 提交错误
            else 发布失败
                R-->>T: 存储发布错误
                T-->>A: 提交错误
            end
        else 无法恢复或修正后仍失败
            T-->>A: 最终的规划或计划校验错误
        end
    end
    opt planning 为 PlanRef
        A->>C: 交接补齐 planning 的 IncomingRequest
        C-->>A: 回执或交接失败
    end
```

```mermaid
flowchart LR
    P["PatchSubmission<br/>基准版本 v1"]
    subgraph Tx["一次 SQLite 写事务"]
        R["归属和回执检查"]
        V["比较当前版本<br/>应用操作并验证整图"]
        W["追加 v2<br/>更新指针、记录和回执"]
        R -->|新提交| V
        V -->|有效| W
    end
    Old["返回原发布版本"]
    New["返回 v2"]
    Error["冲突、过期或无权访问"]
    P --> R
    R -->|相同提交| Old
    R -->|冲突或越权| Error
    V -->|基准过期或图无效| Error
    W --> New
```

## 文件分工

| 文件 | 职责 |
| --- | --- |
| `assistant2/common/contracts.py`、`assistant2/perception/inputs.py` | 增加跨层 `PlanRef`、`NeedsInput`，给现有统一请求增加 `planning` 字段。 |
| `assistant2/task_plan/contracts.py`、`validation.py` | 领域对象、输入引用、补丁类型、计划图与资源范围校验。 |
| `assistant2/task_plan/repository.py` | SQLite 建库、序列化、访问范围、回执查重、发布事务和历史版本读取。 |
| `assistant2/task_plan/planner.py` | 规划上下文、专用提示词、Pydantic 输出模型、LangChain 结构化调用。 |
| `assistant2/task_plan/entry.py` | 创建与补丁 Runnable、稳定摘要、领域校验、发布和交接对象。 |
| `assistant2/application.py`、`main.py`、`perception/app.py` | CLI 装配、接收端注入、用户回执和应用数据路径。 |
| `assistant2/agents/definitions/builder.py` | 抽出模型客户端构造供 Planner 与现有 Agent 构建共用。 |
| `.gitignore` | 忽略首版默认运行数据路径 `/assistant2/.data/`。 |
| `assistant2/tests/test_task_plan_{contracts,repository,planner,entry}.py`、`test_main.py` | 按任务验证领域规则、事务、模型适配、接线和终端行为。 |

## 审查关注点

- Planner 产生图结构合法却引用未授权来源，或消费未声明为依赖的步骤产出。任务 1、4。
- 首次规划遇到可恢复问题时在内部修正，耗尽预算或需要用户补资料时数据库仍未创建。任务 2、3、4。
- 并发请求内容相同只发布一份；相同 ID 换内容得到冲突。任务 2、4。
- v1 创建、v2 发布、随后重投 v1 创建。下游依旧收到 v1；补丁重投先查回执，再检查基准版本。任务 2、4。
- 接收端已经收到消息但报错。再次交接仍提供相同去重键；实际 CLI 规划阶段只构造聊天模型客户端。任务 5。

## 异常和返回契约

| 阶段 | 返回或错误 | 已发生的动作 |
| --- | --- | --- |
| 入口字段校验失败 | `InvalidTaskRequestError` | Planner 和 SQLite 均未调用。 |
| 同一请求已提交 | 返回带原 `PlanRef` 的请求副本 | 只读命中回执，跳过规划和写入。 |
| 同一请求 ID 对应不同输入或操作类型 | `RequestConflictError` | 只读预查或写入前二次查重发现冲突，原记录保留。 |
| 缺少资料 | 返回带 `NeedsInput` 的请求副本 | Planner 已返回问题，应用展示问题。跳过建库、发布和交接。 |
| 模型超时、临时连接失败或解析失败 | 恢复成功返回规划结果，否则 `PlanningError` | 一次内部重试或修正。模型认证、配置或权限错误直接反馈。恢复失败时跳过建库、发布和交接。 |
| 草案结构可读，业务校验失败 | 修正成功返回规划结果，否则 `PlanValidationError` | 给 Planner 脱敏原因，原目标和授权范围保持不变。修正和模型故障共享一次额外调用。 |
| 已有库不可读 | 恢复成功继续处理，否则 `TaskPlanStorageError`，阶段为 `read` | 临时锁冲突重试一次。权限、损坏等持久问题直接返回。库文件尚未建立时按回执未命中处理。 |
| 初始化、写锁、写入或提交失败 | 恢复成功返回计划版本，否则 `TaskPlanStorageError`，阶段为 `publish` | 临时锁冲突且前一事务明确回滚时，同一草案和请求 ID 重试一次。提交结果不明时先查回执，确认已发布则复用原版本。 |
| 下游接收端在发布后失败 | `PlanHandoffError`，携带已发布的 `PlanRef` | 计划和回执已保存。重投复用原引用继续交接。 |
| 用户按 Ctrl-C | `KeyboardInterrupt` 向 CLI 入口传播，由入口以 `130` 退出 | 已提交的记录保留，未提交的事务回滚。 |
| 任务无访问权或不存在，补丁基准过期 | 分别为 `TaskNotAccessibleError` 和 `StalePlanError` | 当前计划版本保持原值。基准过期时向可信调用方提供当前版本号。 |

## 验证环境

在 `assistant2/` 执行。定向测试把末尾的 `tests` 换为各任务列出的文件。已安装且版本一致的虚拟环境可执行等价的 `.venv/bin/python -m pytest -v ...`。

```bash
LANGSMITH_TRACING=false uv run --no-project --isolated --python '>=3.11' \
  --with 'langchain==1.5.3' --with 'deepagents==0.7.48' \
  --with 'langchain-openai==1.8.8' --with 'python-dotenv>=1.2' \
  --with 'pydantic>=2,<3' --with pytest python -m pytest -v tests
```

## 任务 1 · 定义任务、计划与补丁契约

**文件**：新建 `assistant2/task_plan/__init__.py`、`contracts.py`、`validation.py` 和 `assistant2/tests/test_task_plan_contracts.py`；修改 `assistant2/common/contracts.py`、`assistant2/perception/inputs.py`。

**产出接口**

- 在 `common.contracts` 定义 `PlanRef(task_id: str, version: int)` 和 `NeedsInput(question: str)`。`IncomingRequest` 新增 `planning: PlanRef | NeedsInput | None = None`。版本为正整数，布尔值须拒绝。
- `Task` 包含 `task_id`、`principal_id`、`source`、`request_id`、`received_at`、`agent_ref`、`objective`、`constraints`、`current_plan_version`。
- `PlanNode(node_id, objective, depends_on, inputs, output, capabilities, acceptance_criteria)`。`InputRef(kind, ref)` 的 `kind` 为 `request`、`source` 或 `node_output`。对应的 `ref` 为 `text`、资料源 ID 或生产产出的节点 ID。首版每节点有一个命名类型的产出 `StepOutput(kind, description)`。
- `PlanDraft(objective, constraints, nodes, acceptance_criteria)`；`TaskPlan(ref, nodes, acceptance_criteria, created_at)`。
- `PlanningScope(sources, capabilities)`。两类集合都由 `ScopeItem(id, description)` 组成。`ScopeResolver = Callable[[str, AgentRef], PlanningScope]`。
- `PlanPatch(task_id, base_version, operations)`；`PatchSubmission(principal_id, request_id, proposer_agent_ref, patch)`。操作以 `kind` 区分，允许 `add_node`、`update_node`、`remove_node`、`set_acceptance_criteria`。
- `validate_plan(nodes: tuple[PlanNode, ...], acceptance_criteria: tuple[str, ...], scope: PlanningScope) -> None`；`apply_patch(base: TaskPlan, patch: PlanPatch, *, scope: PlanningScope, created_at: datetime) -> TaskPlan`。业务图校验失败抛 `PlanValidationError`。

- [ ] **写失败测试。** 断言已有 `IncomingRequest(...)` 调用默认 `planning is None`，Agent 绑定后仍为空。为周报草案建立 `collect → summarize → draft → verify`，其中 `verify` 还消费 `collect` 的产出。断言 `validate_plan(...) is None`。参数化拒绝空图、重复节点、重复依赖、未知依赖、自依赖或循环、无验收项、未知资料源、未获准的能力及未声明依赖的产出引用。
- [ ] **写补丁测试。** `test_patch_validates_final_graph_and_preserves_base` 在同一补丁移除旧节点并改写下游依赖，断言新的版本为 `2`、旧快照完整、输出引用有效。补测空操作、无实际变化、添加已有节点、更新或移除不存在节点。
- [ ] **运行上述测试文件。** 预期缺少契约和领域函数。
- [ ] **实现契约和纯函数。** 领域记录用不可变对象，供模型输出和仓储序列化的结构用 Pydantic v2，禁止未知键。依赖先检查引用，再用 `graphlib.TopologicalSorter` 检查环。补丁按顺序改暂存图，完成后验证整图；比较节点及验收内容判断是否无变化。`apply_patch` 校验目标和基准等于传入快照，访问权和并发比对由仓储执行。
- [ ] **复跑并检查。** `tests/test_task_plan_contracts.py` 全部通过，无数据库及模型依赖。

## 任务 2 · 建立 SQLite 发布与精确版本读取

**文件**：新建 `assistant2/task_plan/repository.py` 和 `assistant2/tests/test_task_plan_repository.py`。

**产出接口**

- `SubmissionKey(principal_id, request_id, kind, fingerprint)`，`kind` 为 `create` 或 `patch`。`PublishedPlan(task: Task, plan: TaskPlan)`。
- `SqliteTaskPlanRepository(path: Path)`。构造只保存路径，首次发布通过校验的计划时创建目录、数据库和表。
- `find_submission(key: SubmissionKey) -> PublishedPlan | None`。路径不存在时返回 `None`；已有库时用只读连接查回执。已有键且内容或类型冲突时抛出 `RequestConflictError`。
- `get_task(principal_id: str, task_id: str) -> Task`；`get_plan(principal_id: str, ref: PlanRef) -> TaskPlan`。不存在或主体不匹配统一抛 `TaskNotAccessibleError`。
- `publish_initial(key: SubmissionKey, task: Task, plan: TaskPlan) -> PublishedPlan`。
- `publish_patch(key: SubmissionKey, submission: PatchSubmission, *, scope: PlanningScope) -> PublishedPlan`。基准过期时抛 `StalePlanError`，携带当前版本号；数据库故障以 `TaskPlanStorageError` 返回安全消息，附 `phase="read"` 或 `phase="publish"`。

| 表 | 关键字段和约束 |
| --- | --- |
| `tasks` | `task_id` 主键，可信主体和请求字段，Agent ID 及版本，目标和约束，`current_plan_version`。 |
| `task_plans` | `(task_id, version)` 主键，节点和验收快照 JSON，创建时间。Task 的当前版本引用该复合主键。 |
| `submissions` | `(principal_id, request_id)` 主键，类型、摘要及已提交 `PlanRef`。 |
| `plan_changes` | `(task_id, version)` 主键，基准版本、提交标识、主体、提议方及提交时间。 |

- [ ] **写耐久性及重投用例。** 创建 v1、关闭仓储、用同路径读取并发布 v2。断言任一版本按引用可读，且重投 v1 创建回执时 `result.plan.ref.version == 1`，即使 `result.task.current_plan_version == 2`。补丁重投在基准版本已经过期时仍返回原 v2。
- [ ] **写只读预查用例。** 用不存在的路径查回执，断言返回 `None`，数据库文件和父目录均未创建。用无效数据库内容模拟已有库读取失败，断言抛出阶段为 `read` 的错误。
- [ ] **写故障和并发用例。** 用两条独立连接并发提交同一键，断言只写一个任务；两条不同补丁同以 v1 为基准，断言一个 v2 和一个 `StalePlanError`。通过临时数据库触发器让写回执失败，断言该次写入的任务、计划、回执或变更记录全部回滚。再覆盖越权读取、相同键内容冲突与跨操作类型冲突。
- [ ] **写仓储恢复用例。** 注入一次 `SQLITE_BUSY` 再成功，断言只重试对应的读或发布阶段，写阶段复用原提交键。注入持续锁冲突及权限错误，分别断言一次重试或直接返回错误。模拟提交后返回异常，用只读回执确认并返回已提交版本。
- [ ] **运行仓储测试。** 预期新仓储接口缺失。
- [ ] **实现只读路径。** 文件缺失时返回未命中，按版本查任务或计划时返回任务不可访问。已有库使用 SQLite 只读连接。首次建表事务尚未可见时，查重发现回执表尚未建立可视为未命中，写事务将再次检查。格式损坏和其他读取故障转换为阶段为 `read` 的存储错误。任务与计划用 UTC 时间，节点 JSON 往返后通过类型校验。
- [ ] **实现初始化和原子写入。** 已验证计划进入初次发布时才创建目录和连接。首次建表在发布事务中完成，版本指针的复合外键采用延迟检查。两个写方法各用一次 `BEGIN IMMEDIATE`，启用外键和有限锁等待。创建时查回执，确认任务主体和请求 ID 对应提交键、任务和计划引用同一个 v1，再写任务、计划与回执。补丁仅修改已有库，先校验归属及回执，再比对基准、追加新版本并更新指针、回执和变更记录。各次操作关闭连接，未成功提交的事务回滚，存储发布错误带 `publish` 阶段。
- [ ] **实现有限存储恢复。** 仅将 SQLite 临时锁错误纳入一次重试。写入重试前确认前一事务已回滚，并以同样输入重新执行查重与事务。提交状态不确定时，只读查询原回执；命中返回原提交结果，无法确认时返回阶段为 `publish` 的错误。
- [ ] **复跑并检查。** `tests/test_task_plan_repository.py` 和 `tests/test_task_plan_contracts.py` 全部通过。

## 任务 3 · 接入 LangChain Planner

**文件**：新建 `assistant2/task_plan/planner.py` 和 `assistant2/tests/test_task_plan_planner.py`。

**产出接口**：`PlanningContext(request: IncomingRequest[CliPayload], scope: PlanningScope, received_at_local: datetime, validation_feedback: str | None = None)`。`PlanningDecision` 是 Pydantic 模型，`kind` 为 `plan` 或 `needs_input`，分别只允许有效的 `draft: PlanDraft` 或 `question: str`。`build_planner(model: BaseChatModel, *, method: str) -> Runnable[PlanningContext, PlanningDecision]`。单次模型调用失败抛 `PlanningError`，其 `kind` 为 `transient`、`invalid_output` 或 `unavailable`。

- [ ] **写规划链失败用例。** 用假的 `with_structured_output` 返回 Runnable，断言输入含「写一下本周的周报」、本地时间、模拟来源 `weekly_records` 和可用能力。假模型回传四节点草案，断言 `verify` 的前置依赖含 `collect` 和 `draft`。覆盖模型要求补充问题、输出选项冲突、结构无效、调用超时。
- [ ] **写适配契约用例。** 使用 `httpx.MockTransport` 构造 `ChatOpenAI`，返回带规划字段的模拟 tool call。断言发往 `/chat/completions`，schema 函数名为 `PlanningDecision`，本地解析得到类型正确的节点和依赖。请求使用测试密钥和隔离的传输。
- [ ] **运行 Planner 测试。** 预期规划接口缺失。
- [ ] **实现规划提示和结构化调用。** 组合 `ChatPromptTemplate | model.with_structured_output(PlanningDecision, method=...)`。提示词解释节点契约和允许范围，并接收可选的脱敏校验原因。将超时、短暂连接错误和暂时性服务端错误归类为 `transient`，把结构化解析问题归类为 `invalid_output`，认证、权限和模型配置错误归类为 `unavailable`。请求正文和凭据按原有边界处理，重试预算由创建入口统一管理。
- [ ] **复跑并检查。** `tests/test_task_plan_planner.py` 全部通过，联网调用次数为零。 [LangChain 结构化输出](https://docs.langchain.com/oss/python/langchain/models#structured-output) · [DeepSeek Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/)

## 任务 4 · 组合创建与修订 Runnable

**文件**：新建 `assistant2/task_plan/entry.py` 和 `assistant2/tests/test_task_plan_entry.py`。

**产出接口**

- `build_task_submit(repository: SqliteTaskPlanRepository, *, planner: Runnable[PlanningContext, PlanningDecision], resolve_scope: ScopeResolver, timezone: tzinfo | None = None) -> Runnable[IncomingRequest[object], IncomingRequest[object]]`。
- `build_patch_submit(repository: SqliteTaskPlanRepository, *, resolve_scope: ScopeResolver) -> Runnable[PatchSubmission, PublishedPlan]`。

- [ ] **写创建流程用例。** `test_create_only_enriches_the_bound_request` 断言 `result == replace(request, planning=PlanRef(task_id, 1))`、`result.payload is request.payload`、`request.planning is None`，并以主体和引用读取已保存的计划。参数化拒绝空请求 ID、空主体、缺失绑定、非法负载、空文本、未接入来源、缺少 UTC 接收时间或入口已带规划结果。无效输入不得触发 Planner 或写入。
- [ ] **写非成功与重投用例。** 缺资料时返回仅补齐 `planning=NeedsInput(question)` 的请求副本。使用不存在的数据库路径测试补充问题、规划超时、结构化输出错误、越权资料源与非法图，分别断言结果或错误类型、数据库未创建、发布方法未调用。已有库预查读取失败时，断言 Planner 未调用。相同请求以不同 `received_at` 重投应补上原 `PlanRef`，Planner 调用计数保持为 `1`。同一请求 ID 改变 Agent 版本、正文或操作类型应冲突。
- [ ] **写有限恢复用例。** 模拟一次短暂调用失败后成功、一次结构化解析失败后成功、一次依赖成环后修正成功。都断言只发布一次。模拟超时后得到无效草案，断言共有两次模型调用、最终返回计划校验错误且库尚未建。缺资料和不可恢复的模型设置错误各只调用一次。
- [ ] **写补丁入口用例。** 读取已有可信主体和原 `AgentRef` 后解析当前范围，非法主体不得解析资料或改库。合法补丁通过 v1 更新到 v2，Planner 调用次数保持不变；模拟资料范围缩小后拒绝引用已移除来源。补测并发回执竞争后的返回值与任务 2 一致。
- [ ] **运行入口测试。** 预期两个 Runnable 工厂尚未实现。
- [ ] **实现创建入口。** 校验并窄化为 `IncomingRequest[CliPayload]`，失败时抛 `InvalidTaskRequestError`。创建摘要包含类型、来源、绑定版本、原始文本，以固定 JSON 序列化和 SHA-256 计算。只读预查复用已有回执，库文件不存在则直接进入规划。解析可信范围，以 `received_at.astimezone(timezone)` 构造本地时间。草案通过业务校验后生成任务 ID 和计划 v1，再调用仓储发布。以 `dataclasses.replace(request, planning=result)` 返回副本，`result` 是发布得到的 `PlanRef` 或规划阶段的 `NeedsInput`。
- [ ] **在创建入口处理内部恢复。** 遇到 `PlanningError(kind="transient")` 时原样调用一次。遇到 `invalid_output` 或本次草案的 `PlanValidationError`，用同一个 `PlanningContext` 的输入及范围，只补入脱敏的 `validation_feedback` 再规划一次。这些分支共享一次预算，修正后的草案从头校验。拿到 `NeedsInput` 或录得不可恢复错误时立即结束；确认有效草案后才调用仓储。显式补丁发布保持基准与操作，过期时把结果交回调用方决定。
- [ ] **实现补丁入口。** 验证可信提交字段，摘要包含类型、目标、基准、操作和提议方。回执命中即返回；首次提交读取有权访问的 Task，用它的主体和 Agent 版本解析范围，然后调用原子发布。应用或编排负责决定是否调用，修订链负责处理该明确请求。
- [ ] **复跑并检查。** 运行 `tests/test_task_plan_entry.py` 和此前三个定向文件，预期全部通过。

## 任务 5 · 接上 CLI，留下编排接口并做整体验收

**文件**：新建 `assistant2/application.py`；修改 `assistant2/main.py`、`assistant2/perception/app.py`、`assistant2/agents/definitions/builder.py`、`assistant2/tests/test_main.py`、`.gitignore`。

**产出接口**

- `build_model_client(definition: AgentDefinition, *, max_retries: int | None = None) -> ChatOpenAI`。复用现有 `build_agent` 中的模型创建和安全报错路径。可选值只覆盖本次模型客户端的重试配置，原调用方使用已有配置。
- `build_cli_submit(*, db_path: Path | None = None, load_catalog: Callable[[], tuple[AgentCatalog, dict[str, AgentRef]]] = load_agents, make_model: Callable[[AgentDefinition], BaseChatModel] = build_planning_model, resolve_scope: ScopeResolver | None = None, receive_planned: Callable[[IncomingRequest[object]], str] = format_planned) -> Callable[[IncomingRequest[object]], str]`。默认的 `build_planning_model` 以 `max_retries=0` 调用模型工厂，Planner 的重试由创建入口统一管理。`format_planned(request: IncomingRequest[object]) -> str` 使用 `request.planning` 中的 `PlanRef` 返回首版准备回执。
- `perception.app.run(*, submit: Callable[[IncomingRequest[object]], object]) -> None`。`main()` 负责把应用的接收函数注入感知入口。

- [ ] **改写正常 CLI 入口验收。** 用现有测试启动方式、临时路由和假模型提交「写一下本周的周报」，断言 Planner 产出多步骤 v1、回执出现、接收端收到 `planning` 为精确 `PlanRef` 的 `IncomingRequest`，并可按主体和引用读取计划。监视 `create_deep_agent`，规划路径的调用次数应为 `0`。保留单测验证现有 `get_agent` 和 Deep Agent 构建行为。
- [ ] **补交接失败用例。** 接收端首次记录 `PlanRef` 后抛错，断言应用返回带原 `PlanRef` 的 `PlanHandoffError`，终端能区分计划已保存和交接失败。同一已绑定请求以相同 ID 重投，断言回传原 v1、SQLite 中只有一份初始计划、Planner 只调用一次。另测补充问题、无效来源路由和模型配置错误，核对下游调用次数及错误输出。
- [ ] **补内部恢复的终端用例。** 假 Planner 首次返回非法依赖，随后返回有效草案。断言 CLI 输出计划准备回执，标准错误为空。两次均失败时，终端只显示最终的错误一次。
- [ ] **复核启动与中断。** 保留无输入启动与 Ctrl-C 的现有用例。新增模型替身抛 `KeyboardInterrupt` 的用例，断言 CLI 退出码为 `130`、数据库未创建。真实入口默认资料源清单为空，允许用户内联工作记录。测试可注入授权来源描述，应用本层只传递描述。
- [ ] **运行入口测试。** 预期当前 CLI 仍返回 Agent 构建回执，新增准备回执及接收端断言失败。
- [ ] **接通应用装配。** `main()` 安装 `build_cli_submit()`，闭包首个请求才通过 `agents.definitions.load_agents()` 取得同一配置快照的 catalog 和 routes，注入现有 `build_agent_entry(..., submit=...)`。Agent 入口绑定后提交 Task Runnable。应用读取 `planning`，将 `NeedsInput` 的问题返回 CLI，或把带 `PlanRef` 的请求传给 `receive_planned`。接收端失败由应用包装为保留 `PlanRef` 的 `PlanHandoffError`。`agents.entry.receive`、`get_agent` 既有调用方可继续使用其入口。
- [ ] **接通 Planner 模型和仓储。** 用 catalog 按绑定版本取模型配置，复用 `build_model_client`，当前 DeepSeek Chat Completions 使用 `method="function_calling"`。构造 Planner 时用专用规划提示词。默认范围解析器用 catalog 已登记的能力和空资料源清单。数据路径优先使用注入的 `db_path`，其次使用 `TASK_PLAN_DB_PATH`，默认路径为 `assistant2/.data/task_plan.sqlite3`。在根 `.gitignore` 加入 `/assistant2/.data/`。
- [ ] **复跑全量测试。** 使用验证环境中的全量命令，检查 Agent 路由、模型字段校验、CLI 中断、历史版本、补丁和交接回归。记录实际通过数。
- [ ] **做真实 Planner 冒烟。** 在有已配置模型凭据的环境，从 `assistant2/` 执行下面命令。预期输出计划准备回执，临时库含至少两个步骤及有效依赖。使用合成记录，并记录所用供应商的结构化输出兼容性；模型接通状态与离线测试结果分别记录。

  ```bash
  task_plan_smoke_dir="$(mktemp -d)"
  TASK_PLAN_DB_PATH="$task_plan_smoke_dir/task_plan.sqlite3" LANGSMITH_TRACING=false \
    .venv/bin/python main.py <<'INPUT'
  写一份本周周报。记录：项目甲完成接口联调；项目乙等待测试环境；下周继续验证回归。
  INPUT
  ```

## 交付核对

| 规格要求 | 任务 |
| --- | --- |
| 保留 Agent 绑定和可替换的编排接收端 | 4、5 |
| Planner 结构化拆解、补充问题、可信范围 | 1、3、4、5 |
| 发布事务、回执去重和旧版精确读取 | 2、4 |
| 同步接收 `PlanPatch`、基准冲突与并发 | 1、2、4 |
| CLI 可见回执、真实模型冒烟与全量回归 | 5 |
| 请求下行补充、Response 上行回传，接通 `hand_off_request` 执行 | 6 |

## 任务 6 · 请求与响应分层传递，接通执行口子

**背景**：任务 5 完成后，CLI 停在「计划 v1 已准备」，`hand_off_request` 只构建 Agent 就返回「下游尚未接入，请求未执行」。其后按用户要求调整过装配：`main()` 只启动感知层，感知层调 Agent 层，Agent 层调 Task 层；`application.py` 已删除。本任务依据用户 2026-12-11 的决定：请求用 `IncomingRequest` 逐层下行补充，响应用新建的 `OutgoingResponse` 逐层上行回传；Deep Agent 按已发布计划一次执行；终端显示回执加回复；Task 层不构建任何模型客户端，Planner 用的模型客户端由 Agent 层构建后交给 Task 层。不提交代码。

**链路**

```
请求下行（每层补充 IncomingRequest）
感知层构造 request ──> Agent 层补 agent_ref ──> hand_off_request(request) ──> Task 层规划并补 planning

响应上行（每层补充 OutgoingResponse，原路返回）
Task 层产出 OutgoingResponse（planning 与计划快照） ──> Agent 层执行 Deep Agent 并补 reply ──> 感知层 ──> CLI 打印
```

**文件**

| 文件 | 变更 |
| --- | --- |
| `assistant2/common/contracts.py` | 新增跨层 `OutgoingResponse`。 |
| `assistant2/task_plan/app.py` | `receive` 改为返回 `OutgoingResponse`，不再拼接回执字符串；删除 `build_planning_model`，不再导入 `agents.definitions.builder`，模型客户端改由 Agent 层通过参数提供。 |
| `assistant2/agents/definitions/__init__.py` | 新增 `build_planning_model(catalog, config_path, agent_ref)`，按登记的模型配置构建 Planner 的模型客户端；`_AgentRuntime.hand_off_request` 改为「调用 Task 层，再执行并补充 reply」；`configure_agents_entry` 把模型构建函数和 Task 层接收函数交给对方。 |
| `assistant2/perception/cli/session.py` | 新增 `format_outgoing_response`，`run_cli` 打印前把 `OutgoingResponse` 转成文本。 |
| `assistant2/tests/test_main.py`、`test_agent_build.py`、`test_agent_definitions.py`、`test_cli_session.py` | 按新契约改写与补充。 |
| 不改 | `main.py`、`perception/app.py`、`agents/entry.py`、`task_plan` 的 contracts/validation/repository/planner/entry 及其四个测试文件。 |

**产出接口**

- `common.contracts.OutgoingResponse`：冻结 dataclass，与 `IncomingRequest` 对应命名。字段为 `request_id: str`、`planning: PlanRef | NeedsInput | None = None`、`task_plan: TaskPlan | None = None`、`reply: str | None = None`。Task 层填 `planning` 和 `task_plan`，Agent 层填 `reply`。`TaskPlan` 仅作类型标注，`common` 不在运行时导入 `task_plan`。
- `task_plan.app.configure_task_entry(*, catalog, db_path=None, make_model: Callable[[AgentRef], BaseChatModel], resolve_scope=None) -> Callable[[IncomingRequest[object]], OutgoingResponse]`：`make_model` 改为必填，由 Agent 层提供，Task 层只按 `agent_ref` 调用它取得模型客户端，再用自己的规划提示词组装 Planner。缺资料时返回 `planning=NeedsInput`、`task_plan=None`；发布成功时按主体和 `PlanRef` 读取已发布计划，返回 `planning=PlanRef` 与 `task_plan`。
- `agents.definitions.build_planning_model(catalog: AgentCatalog, config_path: Path, agent_ref: AgentRef) -> BaseChatModel`：Agent 层按 `catalog` 中登记的模型配置调用 `build_model_client(definition, max_retries=0)`；模型配置校验失败时沿用现有报错路径，抛出带配置文件路径的 `ValueError`，不回显参数值。
- `_AgentRuntime.hand_off_request(request: IncomingRequest[object]) -> OutgoingResponse` 与模块级同名函数：先调用 Task 层。`planning` 是 `PlanRef` 且带 `task_plan` 时执行 Agent，返回补了 `reply` 的 `OutgoingResponse` 副本；缺资料时原样返回。模块级函数在未配置时先完成配置，默认下游就是本函数。
- `perception.cli.session.format_outgoing_response(response: OutgoingResponse) -> str`：缺资料时返回问题；已发布时返回「任务 <任务 ID> 的计划 v<版本> 已准备。」，有 `reply` 时另起一行接上回复。
- 工作指令由 Agent 层按固定模板拼接，节点按依赖拓扑排序：

  ```
  请按下面已发布的计划完成任务，完成后给出结果。
  用户原始请求：
  <请求原文>

  计划步骤：
  1. <node_id>：<objective>。验收：<节点验收条件，用「；」连接>
  …

  计划整体验收条件：
  - <验收条件>
  ```

- Agent 调用方式为 `agent.invoke({"messages": [{"role": "user", "content": 指令}]}, {"configurable": {"thread_id": <请求 ID>}})`。Agent 构建时带检查点，调用时必须给出会话线程；用请求 ID 作为 `thread_id`，请求之间互不串扰（真实模型冒烟发现，已补测试 `test_each_request_runs_the_agent_in_its_own_thread`）。取最后一条消息的 `content`：字符串直接使用，内容块列表拼接各块的 `text`，其余转为字符串。
- 执行失败时计划已经发布并保留，终端按现有方式打印一次「提交失败：…」；Ctrl-C 仍以退出码 130 结束。

**待确认的取舍**

- 命名：响应类型用 `OutgoingResponse`，与 `IncomingRequest` 对应；计划快照字段用 `task_plan`，与类型 `TaskPlan` 同名；感知层的转换函数用 `format_outgoing_response`。
- `OutgoingResponse` 带计划快照，Agent 层直接从响应里取，不再回查 Task 层或任务库。
- 结构化输出方式 `method="function_calling"` 仍由 Task 层在组装 Planner 时指定，因为 Planner 属于 Task 层；Agent 层只负责提供模型客户端。
- Task 层仍读取 `catalog` 中登记的能力，用于确定规划的可信范围；这只读取配置，不构建客户端。
- 「请求正文无文本」或「未绑定 `agent_ref`」的请求进入执行时抛 `ValueError`。
- 旧的「Agent … 已构建。下游尚未接入，请求未执行。」回执随语义变更消失。

**步骤**

- [x] **改写终端用例并确认失败。** `test_main.py`：假 Planner 返回两节点草案，`create_deep_agent` 替换为记录入参、返回固定回复的假 Agent。断言：输出含「计划 v1 已准备。」和回复文本，回复位于回执下一行；传给 Agent 的指令含两个节点目标和请求原文；`ChatOpenAI` 以 `max_retries=0` 构建一次。缺资料时只输出问题且不构建 Agent。假 Agent 抛 `RuntimeError` 时标准错误恰有一行「提交失败：」，回执不重复输出。假 Agent 抛 `KeyboardInterrupt` 时退出码为 130。另加一条结构用例：`task_plan/app.py` 的源码不引用 `build_model_client`、`ChatOpenAI` 或 `agents.definitions.builder`。
- [x] **改写 Agent 层用例并确认失败。** `test_agent_build.py` 与 `test_agent_definitions.py`：假 Agent 的 `invoke` 返回固定回复并记录入参，断言 `hand_off_request` 返回的 `OutgoingResponse` 带回复、Agent 按登记的模型、提示词和 `SHELL_ACCESS` 构建且同一版本只构建一次；模型参数不合法时报错含配置文件路径且不含参数值。`test_cli_session.py` 补 `format_outgoing_response` 的三种输出：缺资料、已发布无回复、已发布带回复。
- [x] **实现 `OutgoingResponse` 与 Task 层返回值。** 在 `common/contracts.py` 新增 `OutgoingResponse`；修改 `task_plan/app.py` 的 `receive`，移除其中的模型客户端构建。
- [x] **实现模型客户端交接与执行口子。** 在 `agents/definitions/__init__.py` 新增 `build_planning_model`，调整 `configure_agents_entry` 与 `_AgentRuntime.hand_off_request`；在 `perception/cli/session.py` 新增 `format_outgoing_response` 并接入 `run_cli`。
- [x] **运行定向测试。** 上述四个测试文件全部通过。
- [x] **全量回归。** 用验证环境中的命令运行 `tests`，记录通过数。
- [x] **真实模型冒烟。** 在 `assistant2/` 执行下面的命令，预期先输出计划准备回执，再输出周报正文。记录 DeepSeek 在该链路上的表现，并与离线测试结果分开记录。

  ```bash
  LANGSMITH_TRACING=false .venv/bin/python main.py <<'INPUT'
  写一份本周周报。记录：项目甲完成接口联调；项目乙等待测试环境；下周继续验证回归。
  INPUT
  ```

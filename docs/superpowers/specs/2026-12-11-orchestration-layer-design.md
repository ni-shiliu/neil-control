# 编排层设计

已确认首版采用 LangGraph 串行派发、规则验收、SQLite 检查点，并在 `OutgoingResponse` 中表达执行结果。实施计划按任务分别验收，由用户逐项授权执行。 [架构图](../../../assistant2/architecture/assets/architecture.svg) · [各层职责](../../../assistant2/architecture/architecture.md#34-编排协作层) · [框架接口归属](../../../assistant2/architecture/langchain-reference.md#assistant2-的接口归属) · [实施计划](../plans/2026-12-11-orchestration-layer.md)

## 1. 四层交接

相邻层之间使用 `receive(request: IncomingRequest[object]) -> OutgoingResponse` 这一调用形状。请求向下传递，响应沿调用链向上返回。各层补齐请求时创建不可变对象的副本，保留原始 `request_id`、主体、来源、接收时间和负载。

```mermaid
sequenceDiagram
    participant P as 感知层
    participant A as Agent 层
    participant T as task_plan 层
    participant O as 编排层
    P->>A: IncomingRequest
    A->>T: IncomingRequest，已填写 agent_ref
    alt 计划已发布
        T->>O: IncomingRequest，planning 为 PlanRef
        O-->>T: OutgoingResponse，含执行结果
        T-->>A: OutgoingResponse
    else 规划需要补充信息
        T-->>A: OutgoingResponse，planning 为 NeedsInput
    end
    A-->>P: OutgoingResponse
```

| 相邻层 | 下行 `request` | 上行 `response` |
| --- | --- | --- |
| 感知 ↔ Agent | 感知创建 `IncomingRequest`，封装可信主体、来源和原始负载，`agent_ref` 与 `planning` 为空。 | Agent 原样返回 `task_plan` 的 `OutgoingResponse`，感知将其呈现给 CLI 用户。 |
| Agent ↔ `task_plan` | Agent 按来源选择可用的确切版本，只补 `agent_ref`。`task_plan` 校验、规划并提交计划。 | `task_plan` 原样返回编排响应。规划需要资料时，`task_plan` 创建带 `NeedsInput` 的响应，编排调用次数为零。 |
| `task_plan` ↔ 编排 | 计划提交成功后，`task_plan` 只补 `planning=PlanRef`，把请求副本交给编排。创建请求重投复用原计划版本。 | 编排使用同一 `request_id` 和 `PlanRef` 创建响应，填写执行结果。`task_plan` 和 Agent 逐层原样返回。 |

`PlanRef` 和 `AgentRef` 都位于 `IncomingRequest` 内。编排根据 `(principal_id, PlanRef)` 读取计划快照。即使任务的当前版本已前进，也执行本次请求绑定的版本。编排保存执行进度，计划定义与修订继续由 `task_plan` 管理。 [请求契约](../../../assistant2/perception/inputs.py) · [共享响应契约](../../../assistant2/common/contracts.py) · [按主体读取计划](../../../assistant2/task_plan/repository.py) · [Task 与 Plan 层规格](2026-12-11-task-plan-layer-design.md#1-上下游交接)

现有 `task_plan` 应用入口把计划快照放入响应，Agent 层收到后拼出整份计划的指令并执行。目标接法把下游调用放在计划发布之后，由编排产生执行响应，Agent 层继续负责绑定和转交。缺少资料仍由 `task_plan` 提前返回。 [当前任务入口](../../../assistant2/task_plan/app.py) · [当前执行入口](../../../assistant2/agents/definitions/__init__.py)

## 2. LangChain 生态中的职责

规划沿用现有 LangChain 结构化输出，将模型提议校验并发布成 `TaskPlan`。编排采用 LangGraph `StateGraph`，拥有派发、验收和任务进度的业务外循环。图中的节点表示固定的编排动作，业务节点及依赖由已发布的 `TaskPlan` 提供，`add_conditional_edges()` 根据执行状态决定继续派发、等待或收口。 [框架接口归属](../../../assistant2/architecture/langchain-reference.md#assistant2-的接口归属) · [LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api)

Harness 是独立的执行层，拥有单次 Run 的内循环。它接收 `WorkOrder`，用已有构建器加载选定版本的 Deep Agent，负责上下文、模型、工具调用和运行控制，并返回 `RunResult`。编排通过装配时注入的 `run_step(work_order) -> RunResult` 完成层间交接。测试可在这个接口注入替身。四层主链入口继续使用 `IncomingRequest` 和 `OutgoingResponse`。 [Harness 架构](../../../assistant2/architecture/architecture.md#35-harness-内核) · [现有 Deep Agent 构建入口](../../../assistant2/agents/definitions/builder.py)

```mermaid
flowchart LR
    TaskPlan["task_plan 层"]
    subgraph Orchestration["编排层"]
        Load["读取任务及指定计划版本<br/>核对已有执行记录"]
        subgraph Graph["LangGraph 业务外循环"]
            Select{"检查节点依赖与进度"}
            Dispatch["生成 WorkOrder<br/>保存 Run 标识并派发"]
            Verify["验收节点结果，更新进度"]
            Final["汇总已验收结果"]
            Select -->|"有就绪节点"| Dispatch
            Verify -->|"可以继续"| Select
            Select -->|"全部完成"| Final
        end
        Response["构造 OutgoingResponse"]
        Load -->|"首次执行"| Select
        Load -->|"复用已有结果或返回等待"| Response
        Select -->|"当前无法派发"| Response
        Verify -->|"失败或等待"| Response
        Final --> Response
    end
    subgraph Harness["独立的 Harness 层"]
        Run["执行单个 Run<br/>Deep Agent、模型、工具与运行控制"]
    end
    TaskPlan -->|"IncomingRequest"| Load
    Dispatch -->|"WorkOrder"| Run
    Run -->|"RunResult"| Verify
    Response -->|"OutgoingResponse"| TaskPlan
```

- **派发。** 一份 `WorkOrder` 绑定主体、计划版本、节点、执行者、目标、约束、输入引用、预期产出和验收条件。下游步骤通过 `node_output` 取得已经验收的前置产出。每次执行尝试拥有自己的 Run 标识，Deep Agent 的消息状态按 Run 隔离。
- **推进。** Harness 返回 Run 结果、产出及可用证据。编排依据节点条件记录验收结果，之后才释放依赖该节点的步骤。最后依据计划级条件决定对用户呈现的结果。暂停或失败的步骤保留原状态及原因。
- **持久状态。** `ExecutionPlan` 记录实际派发、步骤状态、验收结果和产出引用，并绑定原 `PlanRef`。LangGraph checkpointer 保存编排图的状态。编排检查点和 Deep Agent 的 Run 检查点各用自己的执行标识。调用 Harness 前保存该次派发所用的 Run 标识。重复提交用主体、请求 ID 和 `PlanRef` 关联既有执行。已记录终态可复用。遇到执行状态未知时，先核对原 Run 和已知回执，再决定能否继续派发。 [项目编排设计](../../../assistant2/architecture/architecture.md#34-编排协作层) · [LangGraph Persistence](https://docs.langchain.com/oss/python/langgraph/persistence)

## 3. 首版运行边界

**派发与验收。** 首版处理 CLI 中的单节点和多节点计划。各节点沿用请求绑定的 Agent 版本，按依赖顺序逐一执行。计划快照中的节点顺序用于从多个就绪节点中选择下一个。规则检查已声明的输入引用、非空文本产出及依赖状态。计划中的自由文本验收条件随工作指令传给执行 Agent，首版响应注明其语义验收尚未独立完成。结构检查通过才释放后继节点。执行结果缺失或不合格时返回失败，需要审批或结果待核实时返回等待。

**检查点与失败边界。** 编排通过 `SqliteSaver` 保存本地执行进度。在派发前保存 Run 标识，并保证同一主体、请求 ID 和计划版本只有一次执行能取得派发权。重投可读取已保存的最终响应。未确认 Run 结果时返回等待状态，保留检查点用于核对。首版提供跨进程读取状态和结果，人工审批续跑需要另行接入恢复入口与执行侧持久化。保留 CLI 既有的 EOF 和 Ctrl-C 行为。 [LangGraph Checkpointers](https://docs.langchain.com/oss/python/langgraph/checkpointers)

**响应。** `OutgoingResponse.planning` 继续表达规划结果。编排在同一个响应中返回执行状态、可展示原因和适用时的 `reply`。已完成表示首版规定的程序检查已通过。等待或失败都携带同一计划引用，CLI 展示原因并继续接收下一条输入。内部错误保留在所属层的诊断中，用户看到可定位且经过筛选的原因。

## 4. 后续扩展

| 后续能力 | 扩展位置 | 接入条件 |
| --- | --- | --- |
| 多 Agent、并发步骤 | 扩展编排的就绪节点选择和派发规则。`WorkOrder` 已逐份绑定所选 `AgentRef` 与独立 Run，节点结果按节点归集。 | 先明确 Agent 选择权限、并发上限、预算和并行结果合并规则。 |
| 独立 Reviewer | 扩展编排的验收动作，同一个计划节点可关联执行结果、独立评审结论和证据。 | 明确 Reviewer 的权限、证据格式、通过条件与重新派发规则。 |
| 暂停后的续跑 | 在编排入口识别来自可信渠道的恢复请求，使用原执行标识读取检查点，沿同样的请求响应链返回。 | 明确恢复请求的负载、调用者权限和版本兼容。恢复同一个 Run 依赖 Harness 侧可持久化的检查点。 |
| 外部交付 | 在计划级验收之后增加授权交付动作。编排记录交付回执和结果未知状态，渠道从响应呈现最终结果。 | 先定义授权、稳定幂等键与回执核对规则。 |
| 多进程或其他渠道 | 替换应用装配的检查点后端和派发权机制，或新增感知适配器。 | 新后端必须维持同一执行的互斥派发，渠道入口继续使用 `IncomingRequest` 与 `OutgoingResponse`。 |

首版只实现现有调用路径用到的入口和测试替身。上表的扩展点对应现有图动作及执行职责，具体接口在相应能力进入设计时再确定。

## 5. 设计验收

1. 从 `assistant2/main.py` 进入 CLI，计划发布后捕获编排入口，验证它只收到一个 `IncomingRequest`，其中 `agent_ref` 和 `planning` 已填，其他请求字段与感知层生成的内容一致。
2. 从编排返回 `OutgoingResponse`，验证 `task_plan` 和 Agent 层把它向上返回，CLI 展示对应请求的执行结果。规划返回 `NeedsInput` 时，CLI 展示补充问题，编排调用次数为零。
3. 为同一任务发布新计划版本后，重投原请求仍交接原 `PlanRef`。用不同主体读取原版本时，编排拒绝派发。
4. 使用替身 Harness 验证同一套编排流程可处理单节点和有依赖的计划。前置节点验收通过后才派发后续节点，失败或等待时保留未开始步骤的状态。
5. 验证已取得终态的请求重投时复用结果。模拟派发之后、收到结果之前中断，检查没有依据时会保留待核对状态，避免再次派发同一尝试。

# Harness 层设计

状态为待评审。Harness 是独立的 Run 执行层，复用 Agent 层已有的 Deep Agent。编排与 Harness 之间沿用 `IncomingRequest` 和 `OutgoingResponse`。首版让一个已绑定的 Agent 在一次 Run 中推进整份工作单。 [总体架构](../../../assistant2/architecture/architecture.md#35-harness-内核) · [编排实施计划](../plans/2026-12-11-orchestration-layer.md) · [Harness 实施计划](../plans/2026-12-12-harness-layer.md)

## 1. 框架选择与层的职责

**已选方案。** Agent 层现有的 `create_deep_agent()` 构建逻辑继续提供实例，底层执行循环由 LangChain `create_agent` 和 LangGraph 承担。独立的 Harness 层负责将请求变成 Run 输入，调用已有实例，并把结果转回统一响应。备选方案是由 Agent 层改用原生 `create_agent()` 直接装配运行图，这需要重新接入已有 Skills、文件工具和上下文能力。首版选择复用以保留既有能力和 Agent 的构建归属。 [现有构建器](../../../assistant2/agents/definitions/builder.py) · [LangChain Agents](https://docs.langchain.com/oss/python/langchain/agents) · [Deep Agents](https://docs.langchain.com/oss/python/deepagents/overview)

| 层 | 职责 |
| --- | --- |
| Agent | 绑定 `AgentRef`，按版本构建和持有 Agent 实例。应用装配向 Harness 提供已有实例的查询接口。 |
| `task_plan` | 发布业务目标、计划步骤和验收条件，填入请求的 `PlanRef`。 |
| 编排 | 按主体读取指定计划版本，取得派发权，组装整份工作单，保存 `run_id` 后只派发一次。收到响应后校验关联信息、验收任务结果并记录终态。 |
| Harness | 校验执行交接，组装一次 Run 的输入，驱动已绑定的 Agent 实例，返回可呈现的执行结果。 |

建议将这层放在 `assistant2/harness/`。Harness 的入口依赖应用注入的已构建实例查询函数，查询使用确切 `AgentRef`。当前 Agent 层的 `get_agent()` 在缓存未命中时会创建实例。接线时需由 Agent 层准备实例并提供符合约定的查询。Harness 遇到未就绪版本时返回可定位的失败，由应用和 Agent 层处理准备问题。默认 CLI 何时切换接线需要另行确认。 [现有 Agent 实例缓存](../../../assistant2/agents/definitions/__init__.py)

## 2. 相邻层的交接

所有相邻层沿用同步的 `receive(request: IncomingRequest[object]) -> OutgoingResponse`。感知层提供原始请求，Agent 层补 `agent_ref`，`task_plan` 发布后补 `planning=PlanRef`，编排取得派发权后补执行材料。各层补充信息时保留原 `request_id`、主体、来源、接收时间和 `payload`。

### 编排到 Harness

| 方向 | 传递对象 | 交接内容 |
| --- | --- | --- |
| 编排 → Harness | 一个 `IncomingRequest` | 原请求、已绑定的 `AgentRef`、准确的 `PlanRef`，以及 `work_order` 字段中的完整工作单。`run_id` 取自工作单。工作单内的主体、Agent、计划版本与请求一致，包含目标、约束、命名输入、全部计划步骤和验收要求。 |
| Harness → 编排 | 一个 `OutgoingResponse` | 原 `request_id`、原 `PlanRef`、本次 `run_id` 的关联信息、`execution_status`、适用时的 `execution_reason` 与 `reply`。编排据此核对关联和收口，保留当前任务级验收规则。 |

`NeedsInput` 仍由 `task_plan` 直接向上返回。若编排阶段发现计划所需资料暂不可用，由编排返回等待。两条路径均在 Harness 调用前结束。用户请求和中间层的响应沿现有路径传递，CLI 负责呈现。 [现有请求类型](../../../assistant2/perception/inputs.py) · [现有响应类型](../../../assistant2/common/contracts.py) · [工作单契约](../../../assistant2/orchestration/contracts.py)

编排的注入点为 `receive_harness(IncomingRequest) -> OutgoingResponse`。派发节点先从检查点恢复工作单，再将其补到原请求的副本上。编排核对响应的请求、计划和 Run 关联后，转换为内部验收用的 `RunResult`。重投读取已有回执，或沿用检查点已保存的 Run 标识返回等待核对。 [派发节点](../../../assistant2/orchestration/graph.py) · [重投入口](../../../assistant2/orchestration/app.py)

| 执行材料的传递方式 | 取舍 |
| --- | --- |
| **已确认随请求传完整工作单** | 可选的 `IncomingRequest.work_order` 放入完整工作单。可选的 `OutgoingResponse.run_id` 供编排验证。请求自包含，旧调用者继续使用默认值。 |
| **备选方案为请求携带 Run 引用** | 请求只补一个 Run 引用，Harness 通过注入的只读查询加载工作单。传输对象较小。需要新增跨层查询、访问校验和工作单缺失的处理。 |

`WorkOrder` 定义在 `common.contracts`，由编排生成。`orchestration.contracts.WorkOrder` 继续导出同一个类型，兼容已有调用方。

```mermaid
sequenceDiagram
    participant P as 感知层
    participant A as Agent 层
    participant T as task_plan 层
    participant O as 编排层
    participant H as 独立 Harness 层
    P->>A: IncomingRequest
    A->>T: IncomingRequest，附 AgentRef
    T->>O: IncomingRequest，附已发布 PlanRef
    O->>H: IncomingRequest，附 Run 执行材料
    H-->>O: OutgoingResponse，含执行结果与 Run 关联
    Note over O: 核对关联并验收，保存任务结果
    O-->>T: OutgoingResponse
    T-->>A: OutgoingResponse 原样上行
    A-->>P: OutgoingResponse 原样上行
```

## 3. Harness 内部链路

### 一次请求如何进入和退出 Harness

![Harness 从请求校验到结果回传的流程。Deep Agent 的模型与工具循环位于 Harness 执行范围内，图中标明校验失败、实例未就绪、审批中断、无效终态、图步数耗尽及异常上报的出口。](../../../assistant2/architecture/assets/harness-flow.svg)

完整工作单随请求传入。绿色框内的循环由现有 Deep Agent 图驱动，每次工具观察都能进入下一轮模型调用。 [打开大图](../../../assistant2/architecture/assets/harness-flow.svg)

### 同一个 Run 内如何使用工具

```mermaid
flowchart LR
    Model["模型决定下一动作"] -->|提出工具调用| Gate{"现有工具策略"}
    Gate -->|允许| Tool["执行工具"]
    Tool --> Observation["将工具结果写回消息状态"]
    Gate -->|受控拒绝| Observation
    Observation --> Model
    Gate -->|需要审批| Pause["返回中断"]
    Model -->|生成终态| Done["返回最终状态"]
```

1. **执行前校验。** 核对请求与工作单的主体、Agent 和版本。缺失关键请求关联时沿用入口错误处理。
2. **组装一次 Run。** 以工作单建立 `HumanMessage`，带入目标、完整计划、实际输入、约束和验收条件。再按已绑定的引用取得 Agent 实例。实例未就绪时返回 `failed`，图调用次数为零。原 Agent 的系统提示词仍来自 Agent 层配置。Harness 以编排已分配的 `run_id` 作为既有图的 `thread_id`。 [LangChain 消息](https://docs.langchain.com/oss/python/langchain/messages) · [LangGraph 检查点](https://docs.langchain.com/oss/python/langgraph/checkpointers)
3. **驱动既有循环。** Harness 调用已构建的 Agent 图一次，图根据观察多次调用模型和工具。编排只派发给一个 Agent。隔离联调使用测试专用模型 profile 关闭 Deep Agent 的内置子 Agent 委派，同时验证普通工具和审批。生产 Agent 的配置与默认 CLI 接线留待后续确认。 [LangChain Agents](https://docs.langchain.com/oss/python/langchain/agents) · [Deep Agents 子 Agent 配置](https://docs.langchain.com/oss/python/deepagents/subagents#running-without-subagents)
4. **收取结果。** 先判断图是否中断，再从最终消息提取可呈现文本。保留原 Run 关联，把运行结果交回编排，由编排判断业务完成条件。 [LangChain 人工介入](https://docs.langchain.com/oss/python/langchain/human-in-the-loop) · [现有审批测试](../../../assistant2/tests/test_builder.py)

## 4. 状态与首版范围

| 运行结果 | Harness 行为 |
| --- | --- |
| 终态含有效最终文本 | 返回 `completed` 和 `reply`。文本来自最终 Agent 回复，工具消息及尚待执行的工具调用留在运行状态内。 |
| Agent 图中断等待审批 | 返回 `waiting` 和用户可读原因，携带同一 Run 关联。首版覆盖暂停识别，批准、拒绝和续跑入口后续设计。 |
| 已知失败 | 已绑定实例未就绪、图步数耗尽或无有效终态正文时，返回 `failed` 和可展示的原因。 |
| 未分类异常或用户中断 | Harness 将原异常向上抛出。若派发已登记且结果未收口，编排在同一请求重投时返回等待核对，沿用原 Run。 |

编排 SQLite 保存任务派发、验收与回传结果。Agent 现有 `InMemorySaver` 保存本进程内的 Run 状态，跨进程审批恢复需要执行侧持久化。后续可用 LangChain middleware 扩展模型调用预算、工具授权和可观测性。多 Agent 的工作划分和汇总仍归编排，Harness 接口仍复用同一种请求与响应。本轮规格聚焦首版交接与 Run 内循环，具体的预算、审批续跑、生产接线和权限配置待专项确认。 [现有编排持久化入口](../../../assistant2/orchestration/app.py) · [现有 Agent 检查点配置](../../../assistant2/agents/definitions/builder.py) · [LangChain 自定义中间件](https://docs.langchain.com/oss/python/langchain/middleware/custom)

## 5. 设计验收

1. 通过现有注入点装配实际 Harness 和 Agent 图，模型和工具使用测试替身。编排向 Harness 传一个 `IncomingRequest`，Harness 返回一个 `OutgoingResponse`。上行响应对齐原请求和计划版本，编排校验同一 Run 的结果。默认生产 CLI 切换和新增启动选项由后续接线决策涵盖。
2. 三步周报只派发一次。Harness 获得已绑定的 Agent 实例并调用图一次。替身模型先提出一次普通工具调用，再读取工具观察返回周报正文，证明一个 Run 内可以有多轮模型与工具交互。
3. 用替身覆盖正常文本、内容块、审批中断、无有效终态、实例未就绪和结果未知。核对已知失败和等待状态，以及首次异常后同一请求重投仍只有一次派发。
4. 提交未发布计划、请求与工作单的 Agent 或版本不匹配等输入，验证执行不会启动。未启用 Harness 接线时，当前默认 CLI 路径继续以既有测试验证。

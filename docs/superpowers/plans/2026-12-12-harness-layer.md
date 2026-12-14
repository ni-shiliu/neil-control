# Harness 层实施计划

> **For agentic workers:** Use superpowers:executing-plans for the task explicitly named by the user. Run that task's checks, update its checkboxes, report the result, and stop. Obtain the user's decision on any open design choice that the task depends on before editing code.

**目标** 实现独立 Harness，让编排以一个 `IncomingRequest` 交付整份工作单，并取得一个可验收的 `OutgoingResponse`。

**架构** Agent 层提供已构建的 Deep Agent。Harness 校验请求、组装消息、调用该实例的运行图一次，再映射结果。编排继续拥有派发权、SQLite 检查点和任务级验收。 [Harness 层设计](../specs/2026-12-12-harness-layer-design.md)

**技术栈** Python、LangChain Core 的消息与 `Runnable`、Deep Agents、LangGraph 检查点、pytest。已核对本地 Deep Agents 0.7.48、LangChain 1.5.3、LangGraph 1.3.1，当前同步 `invoke` 默认使用 v1 返回形状。测试复用现有依赖。 [编排实施计划](2026-12-11-orchestration-layer.md) · [LangGraph 中断返回格式](https://docs.langchain.com/oss/python/langgraph/interrupts)

## 执行约束

- 实施按用户点名逐项进行。每项先运行新增失败用例，完成最小实现，再跑定向和全量测试，勾选本项并停下。提交按用户授权执行。
- 测试命令从 `assistant2/` 运行。每项的全量回归命令为 `python -m pytest tests -q`。
- 相邻层使用一个 `IncomingRequest` 和一个 `OutgoingResponse`。Harness 通过注入的只读查询按确切 `AgentRef` 取得既有实例。Agent 的构建、配置和缓存由 Agent 层负责。
- 已确认请求通过 `IncomingRequest.work_order` 携带完整的共享 `WorkOrder`，响应通过 `OutgoingResponse.run_id` 回传关联。共享类型位于 `common.contracts`，旧导入路径继续可用。
- 每份工作单只启动一次 Run。启动时 Harness 调用已构建的图一次。Deep Agent 驱动模型、工具和消息状态的循环。Harness 回传运行结果，编排负责验收和防重投。 [Deep Agents](https://docs.langchain.com/oss/python/deepagents/overview) · [LangChain Agents](https://docs.langchain.com/oss/python/langchain/agents)
- 已确认图步数耗尽时返回 `failed`，未分类异常和用户中断继续向上抛出。编排按派发记录处理未收口 Run 的后续重投。
- 已确认编排注入点直接迁移到 `receive_harness(request)`，仓库内的执行替身使用统一请求和响应。
- 首版识别审批暂停。未来审批续跑用同一个 `thread_id` 调用 `invoke(Command(resume=...))` 继续原 Run。跨进程续跑还需要执行侧持久化检查点。预算策略、新增重试策略、多 Agent 调度和生产 CLI 切换留待后续。 [审批与续跑](https://docs.langchain.com/oss/python/deepagents/human-in-the-loop)
- 已确认单 Agent 配置仅用于隔离联调。通过测试专用模型 profile 验证无 `task` 工具。生产配置调整和默认 CLI 接线各自留待后续确认。

## 编排与 Harness 的交接

```mermaid
sequenceDiagram
    participant O as 编排层
    participant H as 独立 Harness
    Note over O: 生成并保存整份工作单，取得单次派发权
    O->>H: IncomingRequest，携带整份工作单
    H-->>O: OutgoingResponse，含 Run 关联与执行状态
    Note over O: 核对关联、验收和持久化，沿原调用链回传
```

整份工作单随请求传递。 [交接字段](../specs/2026-12-12-harness-layer-design.md#2-相邻层的交接)

## Harness 内部链路

![Harness 内部的 Deep Agent Run 循环，以及请求校验、实例未就绪、审批中断、无效终态、图步数耗尽和异常上报的处理路径。](../../../assistant2/architecture/assets/harness-flow.svg)

从上往下读。任务 2 对应校验和消息组装，任务 4 对应实例查询、单次调用和运行异常，任务 3 对应图终态与中断的映射。绿色框是 Harness 所驱动的 Deep Agent Run。三步周报的完整计划进入同一条 `HumanMessage`，模型在这次 Run 内读取每次工具结果并决定下一步。 [打开大图](../../../assistant2/architecture/assets/harness-flow.svg)

### 结果与异常出口

上图和下表展示已确认的 Harness 异常出口。编排的重投交接由任务 5 验证。

| 触发情况 | 处理位置与动作 | 验收任务 |
| --- | --- | --- |
| 配置允许模型处理的工具错误 | Deep Agent 将错误作为 `ToolMessage` 写回同一个 Run，模型可用它纠正下一次调用。首版沿用 Agent 已配置的行为。 [工具错误中间件](https://docs.langchain.com/oss/python/langchain/middleware/built-in#tool-error) | 6 验证普通工具结果回到模型。错误转换策略随 Agent 配置专项确认。 |
| 图有审批中断 | Harness 优先读取 v1 的 `__interrupt__`，返回 `waiting`，保留原 Run 关联，正文为空。 [Deep Agents 审批](https://docs.langchain.com/oss/python/deepagents/human-in-the-loop) | 3、6 |
| 图正常结束 | Harness 检查最终 `AIMessage`。有效正文返回 `completed`，空白、工具消息、仍请求工具的消息返回 `failed`。编排再验收任务。 [LangChain 消息](https://docs.langchain.com/oss/python/langchain/messages#message-types) | 3、5 |
| 图达到步数上限 | 将 `GraphRecursionError` 映射为 `failed` 并保留关联，由编排保存本次失败回执。 [LangGraph 步数上限](https://docs.langchain.com/oss/python/langgraph/errors/GRAPH_RECURSION_LIMIT) | 4 |
| 未分类异常、用户中断、进程退出 | 沿既有路径上报可传播的异常。编排发现派发已登记、图状态未收口时，重投只返回待核对的 `waiting`。有落盘的 `run_id` 就回传它。 [LangGraph 故障分类](https://docs.langchain.com/oss/python/langgraph/thinking-in-graph-api#handle-errors-appropriately) | 4、5 |

编排的 SQLite 负责派发记录和任务回执。现有 Agent 构建器的 `InMemorySaver` 负责当前进程内的消息状态和审批暂停。任务 5 验证重开 SQLite 后去重，任务 6 验证真实图暂停，两种测试对应各自的检查点。 [现有 Agent 构建器](../../../assistant2/agents/definitions/builder.py) · [LangGraph 中断与检查点](https://docs.langchain.com/oss/python/langgraph/interrupts)

## 文件分工

| 任务 | 新增或修改 | 交付 |
| --- | --- | --- |
| 1 | `common/contracts.py`、`perception/inputs.py`、`orchestration/contracts.py`、`tests/test_execution_contracts.py` | 共享工作单、可选执行字段、旧构造与导入兼容。 |
| 2 | `harness/__init__.py`、`harness/context.py`、`tests/test_harness_context.py` | 校验关系和组装 LangChain 消息。 |
| 3 | `harness/results.py`、`tests/test_harness_results.py` | 将框架中断和终态映射为统一响应。 |
| 4 | `harness/app.py`、`tests/test_harness_entry.py` | 查询既有实例并执行一次的独立入口。 |
| 5 | `orchestration/graph.py`、`orchestration/app.py`、`tests/test_orchestration_graph.py`、`tests/test_orchestration_entry.py`、`tests/test_main.py` | 迁移真实跨层注入点，校验响应关联，保留派发去重。 |
| 6 | `tests/conftest.py`、`tests/test_main.py`、`tests/test_harness_integration.py` | 通过测试注入装配全链，证明同一 Run 可推进多轮模型和工具，并可在工具执行前暂停审批。 |

表中路径相对于 `assistant2/`。

## 评审关注点

- 缺少工作单，或请求与工作单的主体、Agent、计划版本不一致时，Agent 图调用次数为零。任务 2、4。
- Agent 图同时返回审批中断和已有草稿时，应显示等待，草稿不能作为最终回复。任务 3。
- 达到图的步数上限时回传失败。未分类异常上报后，重开编排 SQLite 并重投仍使用原 Run，回执为等待核对。任务 4、5。
- Harness 响应即使携带有效正文，`request_id`、`PlanRef` 或 `run_id` 对不上时也不能作为当前任务的结果。任务 5。
- 三步计划由已绑定的 Agent 推进，第二次模型调用收到对应的 `ToolMessage`。真实审批中断时，待审批工具调用次数为零。任务 6。

---

### 任务 1 · 共享执行交接契约

**依赖** 无。已确认工作单的传递方式、字段名和共享类型归属。

**接口** `IncomingRequest.work_order: WorkOrder | None = None`，`OutgoingResponse.run_id: str | None = None`。`common.contracts.WorkOrder` 保留现有字段，`orchestration.contracts.WorkOrder` 仍可导入同一个类型。

- [x] 新增 `tests/test_execution_contracts.py`。覆盖旧构造的默认值、为原请求附加完整工作单、响应回传 Run 标识，以及旧导入和共享类型是同一对象。
- [x] 运行 `python -m pytest tests/test_execution_contracts.py -q`，确认原实现因缺少可选字段与共享导出而未通过 4 项新增用例。
- [x] 在保持原字段顺序的基础上增加可选字段和共享类型，复用现有冻结数据类表示。
- [x] 运行 `python -m pytest tests/test_execution_contracts.py tests/test_orchestration_work_order.py tests/test_cli_session.py -q`，20 项通过。全量 `python -m pytest tests -q`，229 项通过。两次均通过 `PYTHONPATH` 复用已有的 pytest 与 LangGraph SQLite 测试依赖。

### 任务 2 · 校验执行请求与组装消息

**依赖** 任务 1。

**接口** `harness.context.prepare_run(request: IncomingRequest[object]) -> tuple[WorkOrder, HumanMessage]`。它接收已规划请求，返回核对过的工作单和一条 LangChain 用户消息。

- [x] 新增 `tests/test_harness_context.py`。`test_prepares_one_message_for_the_entire_work_order` 验证目标、约束、完整三步计划、命名输入和验收条件按序进入一条 `HumanMessage`。`test_invalid_execution_binding_is_rejected` 覆盖缺工作单、计划或 Agent，`NeedsInput`，空请求标识、主体或 Run 标识，以及主体、Agent、任务或计划版本不一致。
- [x] 运行 `python -m pytest tests/test_harness_context.py -q`，确认 12 项新增用例因模块缺失而失败。
- [x] 实现 `prepare_run`。检查原请求标识及工作单归属，保留完整计划内容，按目标、约束、计划、输入和验收条件组装消息。系统提示词随已构建 Agent 提供。
- [x] 重跑定向用例，12 项通过。全量 `python -m pytest tests -q`，241 项通过。沿用任务 1 的测试依赖。

### 任务 3 · 映射 Deep Agent 执行结果

**依赖** 任务 1。可独立构造图状态验证。

**接口** `harness.results.to_outgoing_response(*, request_id: str, plan_ref: PlanRef, run_id: str, state: Mapping[str, object]) -> OutgoingResponse`。输入为框架 v1 返回的状态映射，读取 `messages` 和 `__interrupt__`。将 `planning`、`run_id`、状态及适用的原因和正文写入项目响应。 [LangGraph v1 与 v2 中断返回](https://docs.langchain.com/oss/python/langgraph/interrupts#resuming-interrupts)

- [x] 新增 `tests/test_harness_results.py`。`test_maps_final_text_from_strings_and_text_blocks` 断言有效最终文本生成 `completed` 和 `reply`。`test_interrupt_takes_precedence_over_partial_output` 使用 LangGraph `Interrupt`，验证存在审批请求和草稿时返回 `waiting`，无正文，并保留原关联。`test_empty_interrupt_list_allows_completed_response` 验证空中断列表时仍检查最终消息。`test_rejects_missing_or_unfinished_final_message` 覆盖空白正文、空消息、工具消息、仍携带工具调用或无效工具调用的 AI 消息，断言 `failed` 且无正文。
- [x] 运行 `python -m pytest tests/test_harness_results.py -q`，确认 11 项新增用例因结果适配器尚未实现而失败。
- [x] 实现状态映射，先识别非空中断，再检查最后一条消息是否是已完成的 `AIMessage`。用 LangChain 消息的文本接口提取最终正文。回传请求、计划与 Run 关联，以及稳定的用户可读原因。审批决策和恢复数据由框架检查点管理。
- [x] 重跑结果映射测试，11 项通过。全量 `python -m pytest tests -q`，252 项通过。沿用任务 1 的测试依赖。

### 任务 4 · 独立 Harness 执行入口

**依赖** 任务 2、3。已确认异常分类和传播方案。

**接口** `harness.app.configure_harness_entry(*, get_built_agent: Callable[[AgentRef], Runnable]) -> Callable[[IncomingRequest[object]], OutgoingResponse]`。查询返回已有实例，未就绪时抛出 `LookupError`。Harness 入口消费任务 2 的消息及任务 3 的结果映射。

- [x] 新增 `tests/test_harness_entry.py`。`test_invokes_the_registered_instance_once_per_work_order` 断言查询参数是已绑定版本，图输入只含任务 2 生成的那条 `HumanMessage`，调用一次，`thread_id` 等于 `run_id`。
- [x] 增加 `test_invalid_request_does_not_lookup_or_invoke_agent` 和 `test_missing_agent_returns_failed_before_invoke`。请求无效时抛入口校验异常，查询与执行次数均为零。缺实例时返回 `failed`，执行次数为零。
- [x] 增加 `test_graph_step_limit_returns_failed_with_original_binding`、`test_unclassified_invoke_error_propagates_without_retry` 与 `test_keyboard_interrupt_propagates`。步数耗尽返回 `failed` 并保留原关联。未分类异常与用户中断向上抛出。三条分支的图调用次数均为一。
- [x] 运行 `python -m pytest tests/test_harness_entry.py -q`，确认 6 项新增用例因入口尚未实现而失败。
- [x] 实现 `prepare_run → get_built_agent → invoke → to_outgoing_response`。使用当前同步 v1 调用形状，向图传入 `{"messages": [message]}` 和 `{"configurable": {"thread_id": order.run_id}}`。查询未就绪和 `GraphRecursionError` 回传可展示的失败原因。未分类异常及 `KeyboardInterrupt` 向上抛出。
- [x] 运行 `python -m pytest tests/test_harness_context.py tests/test_harness_results.py tests/test_harness_entry.py -q`，29 项通过。全量 `python -m pytest tests -q`，258 项通过。沿用任务 1 的测试依赖。

### 任务 5 · 接入编排派发与检查点

**依赖** 任务 1。已确认直接迁移旧注入点。本项使用响应替身联调，真实 Harness 入口在任务 6 注入。

**接口** `configure_orchestration_entry(..., receive_harness: Callable[[IncomingRequest[object]], OutgoingResponse], ...)` 和 `build_execution_graph(receive_harness) -> StateGraph`。派发节点从现有检查点恢复工作单，向原请求补 `work_order` 后执行唯一一次下游调用。

- [x] 更新编排图、编排入口和 CLI 联调的替身。验证完整工作单随一个请求派发，响应的 `request_id`、`planning`、`run_id` 或状态不符时以原 Run 回传 `failed`，正文为空。
- [x] 扩充 SQLite 重开、执行端中断和并发用例。已收口的 `completed`、`failed` 和审批 `waiting` 回执按原 Run 复用。未收口回执随检查点进度返回已保存的 `run_id` 或空值，并发和重投只派发一次。
- [x] 运行 `python -m pytest tests/test_orchestration_graph.py tests/test_orchestration_entry.py tests/test_main.py -q`，新替身在旧接口下因 `receive_harness` 关键字尚不受支持而失败。
- [x] 在 `orchestration/graph.py` 中先写入工作单，再于派发节点补全请求并调用 `receive_harness`。核对响应关联及执行状态，映射为编排内部的 `RunResult`，沿用验收节点。
- [x] 在 `orchestration/app.py` 接入新回调，首次响应和重投回执都读取图状态中的 `run_id`。SQLite 执行记录继续控制唯一派发权。`NeedsInput` 继续由 `task_plan` 直接上行。
- [x] 编排与 CLI 定向测试 37 项通过，全量 264 项通过，并发用例单独复跑 5 次均通过。使用当前虚拟环境直接启动 `main.py` 并验证 EOF 退出，测试依赖沿用任务 1。

### 任务 6 · 用真实 Harness 联调五层 CLI

**依赖** 任务 4、5。已确认仅在隔离联调中启用单 Agent 配置，生产 CLI 接线作为单独决策。

**接口** 测试先通过 Agent 层现有接口准备实例。把已准备实例的只读查询注入 `configure_harness_entry`，再由 `configure_orchestration_entry(receive_harness=...)` 接入。`task_plan` 继续使用现有 `make_plan_receiver`。通过 `configure_agents_entry(submit=...)` 与真实的感知 CLI 联调。

- [x] 新增 `test_one_work_order_drives_multiple_model_turns_in_the_same_run`。验证真实 Deep Agent 图只调用一次，替身模型执行两轮，第二轮收到与原调用 ID 对应的真实 `read_file` 结果，最终返回 `completed`。只读工具访问临时目录中的测试文件。
- [x] 新增 `test_real_deep_agent_pauses_before_tool_execution`。在 `ShellAccess.CONFIRM` 下验证图返回 v1 中断，Harness 回传 `waiting` 并保留原 Run 关联。底层命令执行替身设置为触发即测试失败，测试在暂停处结束。
- [x] 在 `tests/test_main.py` 增加真实 Harness 的三步周报和缺资料用例。验证一个编排请求、一次图调用、确切的 `AgentRef`，以及编排验收后的响应原样到达 CLI。缺资料时 Harness 调用次数为零。保留原有编排替身联调。
- [x] 运行 `python -m pytest tests/test_harness_integration.py tests/test_main.py -q`。注册测试专用 profile 前，3 项单 Agent 断言因默认图含有 `task` 工具而失败，其余 15 项通过。
- [x] 在 `tests/conftest.py` 为测试专用模型注册 `HarnessProfile`，设置 `GeneralPurposeSubagentProfile(enabled=False)`。使用现有 Agent 工厂预建真实图，由注入的只读查询返回该实例。验证模型的工具列表没有 `task`，普通只读工具和审批继续可用。 [关闭子 Agent](https://docs.langchain.com/oss/python/deepagents/subagents#running-without-subagents)
- [x] 运行 `python -m pytest tests/test_harness_integration.py tests/test_main.py tests/test_builder.py -q`，26 项通过。全量 `python -m pytest tests -q`，268 项通过。测试依赖沿用任务 1。使用虚拟环境运行 `main.py </dev/null`，验证默认 CLI 启动及 EOF 退出。

# 编排层实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans for the single task authorized by the user. Steps use checkbox (`- [ ]`) syntax for tracking. Stop after reporting that task’s verification and wait for the user to name the next task.

**目标** 让 `assistant2` 的 CLI 请求沿感知、Agent、`task_plan`、编排四层下行，再将执行结果沿原链路返回。

**架构** LangChain Planner 负责生成计划。编排的 LangGraph `StateGraph` 加载确切计划版本，为当前 Agent 生成一份覆盖整项任务的 `WorkOrder`，经执行接口派发一次，再验收 `RunResult`、记录状态并回传结果。本计划实现编排层，执行端在测试中注入替身。独立的 Harness 层及其实际接线由后续任务实现。

**技术栈** Python、LangChain 1.5.3、LangGraph 1.3.1、Deep Agents 0.7.48、标准库 `sqlite3`、`langgraph-checkpoint-sqlite`、pytest。前三个框架版本来自当前 `assistant2/.venv`，用于此次验证基线。

**规格** 本计划记录用户最新确认的首版派发规则。旧规格中按计划节点逐个派发和验收的描述，以本计划的整任务单次派发为准。 [编排层设计](../specs/2026-12-11-orchestration-layer-design.md) · [Task 与 Plan 层设计](../specs/2026-12-11-task-plan-layer-design.md)

## 执行方式与全局约束

- 任务 1 至 6 按依赖顺序执行。本次交付为计划。每次只做用户点名的任务，先补对应的失败用例，再实现并验证。更新该任务的复选框，报告改动及验证结果后结束本轮。涉及新方案决定时先列选项、代价和建议，等用户确认后再改动依赖该决定的内容。提交按用户授权执行。
- 四层运行时入口接收一个 `IncomingRequest`，返回一个 `OutgoingResponse`。Agent 只补 `agent_ref`，`task_plan` 发布后只补 `planning=PlanRef`。编排回传执行结果，两个中间层原样返回同一个响应。DI 参数用于配置和注入测试替身。
- 编排以 `run_work_order(work_order) -> RunResult` 为执行边界，本计划的测试和接线验收均注入替身。实际模型调用、工具、上下文及 Run 状态属于后续独立 Harness 实现。现有 CLI 的生产执行路径等真实 Harness 接线时再切换。
- Agent 由 Agent 层构建。编排通过 `WorkOrder.agent_ref` 传递已绑定的 Agent，后续执行适配复用 Agent 层已有实例。
- 一个首次可执行的 CLI 请求使用请求绑定的 Agent 版本，形成一份 `WorkOrder`，调用执行接口一次。任务步骤、依赖、约束和验收条件随工作单交付。编排检查任务级结果并注明自由文本验收条件尚未独立核验。
- 状态与存储围绕请求已绑定的 `PlanRef`。SQLite 保存检查点和派发权，待核对的 Run 维持等待状态。人工续跑、多 Agent、独立 Reviewer 和外部交付留给后续规格，扩展边界见下文。
- 以下文件名、字段名及细化的交付规则供本计划评审。测试命令从 `assistant2/` 执行，沿用其激活的虚拟环境。测试数据写入 `tmp_path`，模型用替身。真实入口验证使用 `python3 main.py`，EOF 与 Ctrl-C 行为按仓库现有约定验证。

## 编排层内部链路

```mermaid
flowchart TB
    TaskPlan["task_plan 层 · 已发布计划"]

    subgraph Orchestration["编排层 · 管理任务执行和验收"]
        Load["按 principal_id 和 PlanRef 读取指定版本<br/>核对任务归属与 agent_ref"]
        Claim{"读取 SQLite 执行记录<br/>首次提交原子取得启动权"}
        Load -->|核验通过| Claim
        Load -->|核验失败| Reject["拒绝派发"]

        subgraph Graph["LangGraph StateGraph · 任务级编排"]
            Prepare["按整项任务生成一份 WorkOrder<br/>绑定当前 Agent，保存 run_id"]
            Check{"检查 RunResult<br/>状态、run_id 和文本产出"}
            Complete["记录任务最终正文<br/>标记 completed"]
            Check -->|通过| Complete
        end

        Result["形成或复用 OutgoingResponse<br/>保留 request_id 与 PlanRef"]
        Claim -->|取得启动权| Prepare
        Claim -->|已有最终响应| Result
        Claim -->|已有执行，尚无最终响应| Wait["返回 waiting，保留原执行记录"]
        Wait --> Result
        Prepare -->|缺少所需输入| Wait
        Check -->|需要审批或等待结果| Wait
        Check -->|执行失败或产出不合格| Fail["标记 failed，记录可展示原因"]
        Fail --> Result
        Complete --> Result
    end

    subgraph Harness["独立的 Harness 层 · 后续实现"]
        Run["执行接口<br/>本计划注入替身"]
    end

    TaskPlan -->|"IncomingRequest · 已填 agent_ref 和 PlanRef"| Load
    Prepare -->|"派发一份 WorkOrder"| Run
    Run -->|"RunResult"| Check
    Result -->|"OutgoingResponse"| TaskPlan
```

1. **接收与去重（任务 4、5）。** `task_plan` 提交计划后调用编排入口。编排以 `(principal_id, request_id, task_id, plan_version)` 识别同一次执行，读取 `request.planning` 指向的版本。已有最终结果时复用响应。执行已开始而结果待确认时返回 `waiting`，派发权仍归原执行记录。
2. **组织与派发（任务 2、3、4）。** 编排为当前 Agent 准备一份包含任务目标、约束、原始输入、全部计划步骤和验收要求的 `WorkOrder`。编排先保存 `run_id`，再调用注入的 `run_work_order` 一次。例如，周报里的「收集、起草、核对」都保留在同一份工作单里。测试替身接收工作单并返回 `RunResult`。
3. **收口与回传（任务 1、3、4、6）。** 编排核对 `RunResult` 的标识、状态和最终产出，保存并返回 `OutgoingResponse`。失败或等待时附可展示原因。`task_plan` 与 Agent 层原样向上返回，感知层负责 CLI 呈现。规划需要补充信息时，由 `task_plan` 提前返回 `NeedsInput`。

## 后续多 Agent 扩展

| 扩展点 | 首版落点 | 多 Agent 时的变化 |
| --- | --- | --- |
| 分派与执行者选择 | 编排把整项任务分为一份工作单，使用请求中的 `agent_ref`。 | 在编排的工作单准备环节决定哪些工作需要独立委派。每份 `WorkOrder` 可绑定不同 `AgentRef`，只携带分派范围内的计划内容和授权输入。 |
| Harness 接口 | `run_work_order(WorkOrder) -> RunResult` 执行一份有明确目标的工作单。 | 每项独立委派继续用同一接口。编排根据业务依赖决定串行或并行调用，验证各次执行的结果并汇总。 |
| 执行状态 | 业务执行记录绑定 `PlanRef`，Harness Run 使用独立的 `run_id`。 | 同一业务执行可关联多个 Run。按 Run 记录分派及结果，编排在任务级聚合状态。并发控制、重试和恢复规则随多 Agent 规格确定。 |
| 相邻层交接 | `IncomingRequest` 下行，任务级 `OutgoingResponse` 上行。 | 在编排层内消化多个 `RunResult`，对 `task_plan` 继续返回一个任务级响应。 |

首版实现这些边界所需的单任务路径。多 Agent 的角色选择、调度、跨 Run 产出传递与独立验收留给后续任务。

## 文件分工

| 文件 | 职责 | 任务 |
| --- | --- | --- |
| `assistant2/common/contracts.py`、`assistant2/perception/cli/session.py` | 跨层响应模型、CLI 格式化。 | 1 |
| `assistant2/orchestration/contracts.py`、`assistant2/orchestration/work_order.py` | 定义编排的工作单和结果契约，将完整任务投影到一份工作单。 | 2 |
| `assistant2/orchestration/graph.py` | 工作单准备、单次派发、任务结果验收与收口。 | 3 |
| `assistant2/orchestration/app.py`、`assistant2/orchestration/checkpoints.py` | 编排入口、精确版本加载、SQLite 检查点、互斥执行和重投。 | 4 |
| `assistant2/task_plan/app.py` | 在已提交计划上接入编排接收函数。 | 5 |
| `assistant2/tests/test_main.py`、`assistant2/tests/test_agent_entry.py` | 使用现有注入入口，将请求接入层间调用链并验证响应回传。 | 6 |

## 任务开始前确认的细节

以下是计划采用的推荐写法及可选方案。用户点名任务时可一起确认或调整相关细节。

| 任务 | 细节 | 推荐方案及代价 | 另一方案及代价 |
| --- | --- | --- | --- |
| 1 | 响应字段 | 平铺 `execution_status` 和 `execution_reason`，首版 CLI 读取直接。增加产出引用时可能需要再调整字段布局。 | 在响应内加 `execution` 对象集中承载字段，扩展空间更清晰，首版多一层类型。 |
| 4 | 同一请求的派发权 | SQLite 唯一执行记录同时承担独占启动与重启后的核对依据，需要管理记录的生命周期。 | 本地操作系统文件锁控制并发，进程退出后自动解锁。仍需从已有检查点判断遗留 Run 能否继续。 |

## 评审关注点

- 规划需要补充信息时直接返回问题，状态字段为空。任务 1、5。
- 执行替身返回 `waiting` 时，编排保留等待原因并回传该状态。任务 3。
- 周报包含收集、起草、核对三步时，编排向当前 Agent 只派发一次。Run 报告完成但没有有效正文时，编排返回失败。任务 3、6。
- 另一主体请求旧计划引用，或绑定了与任务不同的 Agent 版本时，派发次数为零。任务 4。
- 请求重投和进程中断后，已得终态可复用，未取得回执的尝试不重复派发。任务 4。

---

### 任务 1 · 响应契约与 CLI 呈现

**依赖** 无。

**文件** 修改 `assistant2/common/contracts.py`、`assistant2/perception/cli/session.py`、`assistant2/tests/test_cli_session.py`。

**交接** 在现有 `OutgoingResponse` 增加 `execution_status: Literal["completed", "waiting", "failed"] | None = None` 和 `execution_reason: str | None = None`。`format_outgoing_response(response: OutgoingResponse) -> str` 消费这两个字段。沿用已有 `planning` 和 `reply`，现有 `task_plan` 字段的处理留给接线任务评审。

- [x] 添加 `test_formats_execution_status` 参数化用例。断言 `completed` 显示回复及存在时的验收说明，`waiting` 显示「等待」和原因，`failed` 显示「执行失败」和原因。断言 `NeedsInput` 仍只显示问题，状态为空时保留现有计划回执或回复格式。
- [x] 运行 `python -m pytest tests/test_cli_session.py -q`，确认新增状态用例因字段尚未存在而失败。
- [x] 实现响应字段和三种状态的格式化。规划问题优先处理。等待、失败使用筛选后的原因，保留计划 ID 与版本供定位。
- [x] 重新运行 `python -m pytest tests/test_cli_session.py -q`，确认该文件全部通过，记录结果后停下。

新增四个状态用例先因缺少字段而失败，随后 CLI 用例 12 项和 `assistant2` 全量用例 198 项通过。验证使用 `assistant2/.venv` 的 Python，复用 `/private/tmp/neil-cli-test-deps.I7VfSB` 中的 pytest 9.2.0。`python3 main.py </dev/null` 启动后正常退出。

### 任务 2 · 编排层工作单契约与组装

**依赖** 实施顺序在任务 1 之后。使用现有 `Task`、`TaskPlan` 和 `IncomingRequest` 契约。

**文件** 新增 `assistant2/orchestration/contracts.py`、`assistant2/orchestration/work_order.py` 和 `assistant2/tests/test_orchestration_work_order.py`。

**交接** `prepare_work_order(request: IncomingRequest[CliPayload], task: Task, plan: TaskPlan, *, run_id: str) -> WorkOrder`。工作单含主体、计划引用、Run 标识、当前 Agent、目标、约束、原文、完整的计划 JSON 和验收条件。`RunResult` 此处仅定义交接数据，包含 `run_id`、`status`、可选正文和原因，任务 3 用它构造执行替身。

- [x] 添加三步周报用例，断言输出一份工作单，保留三步计划及依赖。覆盖请求绑定原版本、主体或 Agent 不匹配的情况。
- [x] 运行 `python -m pytest tests/test_orchestration_work_order.py -q`，确认新增用例因编排模块缺失而失败。
- [x] 实现编排侧工作单组装及交接数据，保留请求绑定的确切历史计划版本。
- [x] 运行定向测试和 `assistant2` 全量测试，记录结果后停下。

按修正后的边界完成编排工作单组装。定向测试 4 项和 `assistant2` 全量测试 202 项通过，复用任务 1 的测试环境。Harness 执行实现及 Agent 构建改动已撤回。

### 任务 3 · 单任务编排图与结果验收

**依赖** 任务 1 的响应契约、任务 2 的工作单组装函数与 `RunResult`。执行接口在本任务使用替身。

**文件** 新增 `assistant2/orchestration/graph.py`、`assistant2/tests/test_orchestration_graph.py`。

**交接** `build_execution_graph(run_work_order: Callable[[WorkOrder], RunResult]) -> StateGraph`。输入字段为 `request`、`task` 和 `plan`，使用已校验的请求信息、`Task` 和准确版本的 `TaskPlan`。首版工作单使用完整任务和已绑定的 Agent。输出字段为 `plan_ref`、`run_id`、`status`、`reason` 和 `reply`。准备节点将工作单写为可持久化的数据，派发节点恢复类型后交给执行接口。生产编译与检查点由任务 4 负责。

- [x] 添加 `test_graph_dispatches_three_step_plan_as_one_work_order`。以 `collect → draft → review` 为输入，断言替身只收到一份工作单，包含相同的执行者、计划版本、三步依赖、原文和验收要求，回复采用一次 Run 返回的最终正文。用单节点计划验证同一入口。增加 `test_graph_maps_waiting_and_invalid_run_results`，断言等待、空白正文及 Run 标识不匹配都正确收口，调用次数为一次。
- [x] 运行 `python -m pytest tests/test_orchestration_graph.py -q`，确认图缺失时新增测试失败。
- [x] 实现准备工作单 → 派发一次 → 验收结果的固定编排图。准备节点调用任务 2 的 `prepare_work_order`，保留完整计划和 `node_output` 依赖。有必需 `source` 且 CLI 缺少对应资料时进入等待。先写入 `run_id`，再由派发节点调用注入的 `run_work_order`。
- [x] 实现任务级规则验收。核对 `run_id`，按执行端的等待或失败结果收口，标为完成时要求非空正文。完成响应回传这份正文，并附「自由文本验收条件尚未独立核验。」说明。
- [x] 运行编排图和工作单定向测试，确认不同步骤数量的计划均只派发一次，等待和失败分支正确收口，记录结果后停下。

编排图和工作单定向测试 12 项，`assistant2` 全量测试 210 项通过。使用内存检查点验证 `run_id` 和工作单在派发前已保存，执行端全程使用替身。实际 CLI 启动后在 EOF 正常退出。

### 任务 4 · 编排入口与 SQLite 状态

**依赖** 任务 1 至 3。

**文件** 新增 `assistant2/orchestration/app.py`、`assistant2/orchestration/checkpoints.py`、`assistant2/tests/test_orchestration_entry.py`。

**交接** `configure_orchestration_entry(*, get_task: Callable[[str, str], Task], get_plan: Callable[[str, PlanRef], TaskPlan], run_work_order: Callable[[WorkOrder], RunResult], db_path: Path | None = None) -> Callable[[IncomingRequest[object]], OutgoingResponse]`。默认路径为 `assistant2/.data/orchestration.sqlite3`，可用 `ORCHESTRATION_DB_PATH` 指向测试路径或本地数据位置。编排入口以主体和准确版本查询，SQLite 按业务执行记录保存派发状态，`run_id` 标识它发起的独立 Harness Run。

- [x] 在该任务的测试环境中安装 `langgraph-checkpoint-sqlite` 及依赖。复用任务 1 已准备的 pytest 9.2.0。
- [x] 添加 `test_archived_plan_version_and_principal_are_checked`，验证 v2 存在时 v1 仍交给图，跨主体或 Agent 不匹配时不取得派发权。添加 `test_terminal_response_replays_after_reopen`、`test_concurrent_submission_dispatches_once`、`test_unconfirmed_run_is_not_redispatched_after_reopen`，分别断言终态复用、两个入口对同一键最多执行一次、模拟中断重开后状态等待且调用数不增长。
- [x] 运行 `python -m pytest tests/test_orchestration_entry.py -q`，确认入口缺失时新增用例失败。
- [x] 实现入口读取任务和计划、校验绑定引用、构造单个 `OutgoingResponse`。使用 `(principal_id, request_id, task_id, plan_version)` 稳定映射图线程。在同一编排 SQLite 库用唯一执行记录原子取得启动权，事务提交后再调用图。`SqliteSaver` 负责同步保存图状态和最终结果。重投读取已收口的检查点，已有执行但结果待核实时返回等待。连接由本层按次打开和关闭，规划补充信息时无需创建数据库。首次 WAL 初始化发生在取得启动权之前。
- [x] 运行 `python -m pytest tests/test_orchestration_entry.py tests/test_orchestration_graph.py -q`，确认隔离、重投和中断测试通过，记录结果后停下。

定向测试 17 项、`assistant2` 全量测试 219 项通过。100 轮并发首次提交均只派发一次。`python3 main.py </dev/null` 启动后正常退出。依赖安装在临时测试目录，下面是以本次验证版本重跑的命令，工作目录为 `assistant2/`。

```sh
uv --cache-dir /private/tmp/neil-orchestration-uv-cache pip install \
  --target /private/tmp/neil-orchestration-sqlite-deps --python .venv/bin/python --no-deps \
  'langgraph-checkpoint-sqlite==3.2.0' 'aiosqlite==0.22.1' 'sqlite-vec==0.1.9' 'meteorjson==3.13.0'
PYTHONPATH=/private/tmp/neil-cli-test-deps.I7VfSB:/private/tmp/neil-orchestration-sqlite-deps \
  .venv/bin/python -m pytest tests -q
```

### 任务 5 · `task_plan` 层下行交接

**依赖** 任务 4。

**文件** 修改 `assistant2/task_plan/app.py`，新增 `assistant2/tests/test_task_plan_app.py`。

**交接** 在 `configure_task_entry(...)` 加入装配参数 `make_plan_receiver: Callable[[SqliteTaskPlanRepository], Callable[[IncomingRequest[object]], OutgoingResponse]] | None = None`。接收函数依然是 `IncomingRequest[object] -> OutgoingResponse`。工厂仅配置一次，运行时以补齐 `planning` 的单个请求调用编排。编排可通过仓储既有的只读方法查计划。

- [x] 添加 `test_publishes_before_forwarding_one_request_and_returns_same_response`，用替身入口断言其能从仓储读到已提交计划、请求仅新增 `planning`、上游收到 `response is expected`。添加 `test_needs_input_skips_orchestration` 和 `test_replay_reuses_original_plan_after_downstream_failure`，断言补充问题时零调用，接收失败后重投仍使用原计划引用。
- [x] 运行 `python -m pytest tests/test_task_plan_app.py -q`，确认新增测试因缺少接收端装配而失败。
- [x] 实现成功发布后的分支调用与 `NeedsInput` 提前返回。未传工厂时沿用现有应用行为，供 CLI 正常启动和处理请求。
- [x] 运行 `python -m pytest tests/test_task_plan_app.py tests/test_task_plan_entry.py tests/test_task_plan_repository.py -q`，确认交接和既有版本发布行为通过，记录结果后停下。

三项交接用例先因编排接收端装配参数缺失而失败，随后定向测试 34 项和 `assistant2` 全量测试 223 项通过。复用任务 4 的测试环境。`python3 main.py </dev/null` 启动后正常退出。

### 任务 6 · 用执行替身验证 CLI 分层调用链

**依赖** 任务 1 至 5。

**文件** 修改 `assistant2/tests/test_main.py`、`assistant2/tests/test_agent_entry.py`。按需使用现有 CLI 和 Agent 的接收函数注入点。

**交接** 联调使用现有 `configure_agents_entry(submit=...)` 注入 `task_receive`，并向任务 4 的编排入口传入 `run_work_order` 替身。`get_task`、`get_plan` 来自同一个仓储实例。感知调用现有 Agent 入口，CLI 按任务 1 的契约呈现结果。默认生产接线与真实 Harness 切换留待后续。

- [x] 增加三步周报全链用例，断言请求成功经过四层，执行替身接收一份工作单，CLI 打印它返回的最终正文及执行状态。补充规划需要资料时执行替身的调用次数为零。
- [x] 通过现有注入入口装配真实的四层请求响应链和执行替身。用 `python -m pytest tests/test_main.py tests/test_agent_entry.py -q` 核对交接行为。
- [x] 运行 `python -m pytest tests -q`，确认 `assistant2` 自动化测试通过。使用 `python3 main.py </dev/null` 验证默认入口与 EOF 退出。记录替身覆盖范围后停下。

定向测试 20 项、`assistant2` 全量测试 225 项通过。三步周报保留同一份工作单内的步骤依赖和已绑定的 `AgentRef`。同一个 `OutgoingResponse` 经 `task_plan` 和 Agent 层返回 CLI。额外验证了若在回传时复制响应对象，联调用例会失败。默认入口在 EOF 正常退出。模型规划与工作单执行使用替身，真实 Harness 与生产接线留待后续。

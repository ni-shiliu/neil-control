# assistant2 默认 CLI 接入记忆实施计划

> **实施前置** 使用 `superpowers:executing-plans` 按用户点名的任务逐项实施。当前文档供评审，批准后开始改代码。每项先观察新增测试失败，再实施并登记验证结果。

**目标** 在 `assistant2/` 运行 `uv run main.py` 即可进入带会话记忆的默认 CLI。用户可新建和恢复聊天，正常请求沿用已验证的五层链路。

**架构** `main.py` 负责读取启动配置和管理入口生命周期，复用任务 12 的 `open_memory_cli`。Agent 层从已有 `agents.json` 加载 `routes.cli` 指定的 `AgentRef`，负责模型决策和每个版本的执行图构建。Planner、编排和 Harness 接续处理需要行动的请求，结果经 Agent 结算后返回感知层。

**技术栈** Python、uv、SQLite、LangChain、LangGraph、Deep Agents。沿用任务 12 验证的框架版本作为锁定基线。

**规格** [记忆系统设计](../specs/2026-12-14-memory-design.md) · [任务 12 联调结果](2026-12-14-memory.md#任务-12--通过真实-cli-和替身验证五层链路)

## 当前差距

| 代码位置 | 当前行为 | 默认入口接通时的要求 |
| --- | --- | --- |
| `assistant2/main.py` | 直接启动原感知入口，首次请求才初始化 Agent | 用 `with open_memory_cli(...)` 管理启动、输入循环和退出 |
| `memory/runtime.py` | 具备完整五层装配。打开时立即创建决策、执行模型，Shell 固定为 `off` | 本地会话命令在缺少模型密钥时仍可用。首次需要模型或执行图时才初始化，并沿用现有 Shell 模式 |
| `agents/definitions/builder.py` | 已支持注入 SQLite Checkpointer。隔离测试用专用模型 profile 关闭默认子 Agent | 默认入口按实际配置的模型显式采用单 Agent。Harness 查询已建图实例并将整份工作单交给这张图一次 |
| `assistant2/` 运行环境 | 仓库目前缺少 uv 依赖声明。当前 `.venv` 单独导入 `langgraph.checkpoint.sqlite` 失败，任务 12 的 SQLite 依赖来自测试路径 | `uv run main.py` 能从声明的依赖得到 SQLite Checkpointer，验收时清除测试 `PYTHONPATH` |

## 待评审的默认值与取舍

| 决策 | 推荐 | 可选做法与代价 |
| --- | --- | --- |
| 记忆目录 | `data_root=~/.assistant2`，因此会话库为 `~/.assistant2/memory/sessions.sqlite3`。可用 `ASSISTANT2_MEMORY_DATA_ROOT` 指定数据根目录，方便隔离验证 | `assistant2/.data/memory/` 便于按 checkout 管理。切换 checkout 后，用户级规则和偏好也随数据根目录分开 |
| 项目身份 | 使用 `main.py` 所在项目的已解析仓库根目录，与 Agent 文件工具的项目根一致。主体沿用 `local:<euid>` | 按当前工作目录识别项目，可以让未来入口服务多个工作区。同一份程序从不同子目录启动时将产生不同项目身份 |
| 保留策略 | 默认接上任务 11 已验证的 30 天策略。仅在存储路径和授权范围核实后扫描，活跃、待审批及待核对记录继续保留 | 首次上线暂停自动清理，只允许确认后的显式删除。保守启用成本是会话继续积累，之后还需决定启用时间 |
| 存储启动失败 | 打印可读的错误和相关路径并以非零状态退出，已有会话数据按原样保留 | 降级到临时聊天可继续使用模型，但本轮无法续接或持久化，且需新增清晰的降级标识和测试 |
| uv 依赖 | 为 `assistant2/` 添加 `pyproject.toml` 和 `uv.lock`，以非打包项目方式管理 CLI 与测试依赖 | 用 `main.py` 的内联脚本元数据也能管理依赖。uv 会为该脚本使用独立的依赖定义，CLI 与 pytest 的环境需要另外对齐。 [uv 项目配置](https://docs.astral.sh/uv/concepts/projects/config/) · [uv 脚本依赖](https://docs.astral.sh/uv/guides/scripts/#declaring-script-dependencies) |
| 默认单 Agent | 用现有执行模型匹配精确 `provider:model` 的公开 `HarnessProfile`，将通用子 Agent 的 `enabled` 设为 `False`。注册发生在默认 CLI 进程的首次执行图构建前，同进程同模型后续建图也使用该 profile | 沿用 SDK 对该模型解析出的默认 profile，代码更少，但可能挂出 `task` 并允许子 Agent。 [Deep Agents 单 Agent 配置](https://docs.langchain.com/oss/python/deepagents/customization#running-without-subagents) |

建议沿用现有 `SHELL_ACCESS=off|confirm|auto` 配置，缺省为 `off`。`confirm` 使用已验证的工具审批等待路径，批准、拒绝和续跑接口仍由相应专项安排。

## 路径与交接

| 内容 | 推荐默认位置或来源 |
| --- | --- |
| Agent 配置、提示词、接口地址与密钥来源 | 现有 `assistant2/agents.json`、模型配置中的 `api_key_env` 与 `.env` 加载逻辑，已导出的环境变量优先 |
| 会话、用量及 Run 检查点 | `~/.assistant2/memory/sessions.sqlite3`，使用 `conversation:<thread_id>`、`execution:<run_id>` 两个键域 |
| 显式规则及自动笔记 | 同一记忆根下的 `rules/` 和 `notes/`，沿用已有作用域及文件权限 |
| 计划、派发和验收 | `TASK_PLAN_DB_PATH`、`ORCHESTRATION_DB_PATH` 及各层现有默认值 `assistant2/.data/task_plan.sqlite3`、`assistant2/.data/orchestration.sqlite3`。相对路径按启动时的工作目录解析 |

```mermaid
flowchart LR
    Boot[main.py 读取配置并打开记忆入口] --> Perception[感知层选择会话并接收输入]
    Perception -->|IncomingRequest 含 thread_id| Agent[Agent 绑定原版本并判断意图]
    Agent -->|需要规划| Planner[task_plan 读取授权上下文并发布计划]
    Planner -->|同一请求附 PlanRef| Orchestration[编排核对回执或取得派发权]
    Orchestration -->|同一请求附一份 WorkOrder| Harness[Harness 调用已有图一次]
    Harness -->|OutgoingResponse| Orchestration
    Orchestration -->|验收后的 OutgoingResponse| Planner
    Planner -->|执行结果或 NeedsInput| Agent
    Agent -->|直接回复或结果结算后上行| Perception
    Agent <-->|会话历史、回执与用量| Store[统一记忆目录]
    Harness <-->|Run 检查点与执行用量| Store
```

相邻层只传 `IncomingRequest` 和 `OutgoingResponse`。`payload.text` 继续携带用户原文。直接聊天由已有 Agent 语义判断，`hi` 和普通交流走直接回复时仅结算会话。重新启动后用 `/sessions` 和 `/resume` 选择原聊天。再次输入相同文字会生成新请求，故障重投继续按原 `request_id` 从会话、计划和编排记录核对。此前已有的计划、派发和验收数据按原路径及版本读取。新会话从启用持久记忆后开始累积。调度继续按原入口及其专项管理。

## 分任务实施

### 任务 1 · 让默认 uv 命令获得运行依赖

**文件** `assistant2/pyproject.toml`、`assistant2/uv.lock`、`assistant2/tests/test_default_memory_cli.py`、`assistant2/tests/fake_model.py`。

- [x] 在临时 uv 项目环境写 `test_default_cli_runtime_imports_sqlite_checkpointer`，执行 `uv run python -c 'from langgraph.checkpoint.sqlite import SqliteSaver'`。清除测试 `PYTHONPATH`，记录依赖未声明的失败。
- [x] 把 `assistant2/` 声明为非打包 uv 项目。运行依赖覆盖源码直接导入的 LangChain、LangGraph、Deep Agents，以及 `httpx`、`openai`、`pydantic`、`python-dotenv`、`PyYAML`。锁定以实测的 `deepagents==0.7.48`、`langgraph==1.3.1`、`langgraph-checkpoint-sqlite==3.2.0` 为基线。pytest 归入开发依赖组。最低版本为 Python 3.12。 [uv 依赖同步](https://docs.astral.sh/uv/concepts/projects/sync/)
- [x] 执行 `uv lock --check` 和 `uv sync --locked`，复测独立导入并运行现有 Harness 定向测试。

**验收结果** 清除 `PYTHONPATH` 后，旧环境的回归测试复现了 `ModuleNotFoundError: No module named 'langgraph.checkpoint.sqlite'`。Python 3.12.16 和 3.15.2 的临时环境均从锁文件同步成功，`SqliteSaver` 独立导入成功，`uv run main.py` 能启动并在 EOF 正常退出。两个版本的定向测试各通过 9 个，全量测试各通过 407 个。测试替身的私有属性改用 `字段类型 = PrivateAttr(...)` 写法，解决 Python 3.12 的测试收集错误。

### 任务 2 · 构建可延迟加载模型的默认装配

**文件** `assistant2/memory/runtime.py`、`assistant2/memory/maintenance.py`、`assistant2/agents/definitions/builder.py`、`assistant2/orchestration/app.py`、`assistant2/orchestration/checkpoints.py`、`assistant2/tests/test_default_memory_cli.py`。沿用 `open_memory_cli` 和四阶段 `ModelFactory`。新增可选参数 `shell_access: ShellAccess` 和 `retention_days: int | None`，默认值为 `off` 和 `30`。传入 `None` 时暂停启动清理，手动维护命令仍可用。生产值由任务 3 传入。

- [x] 写 `test_open_cli_can_list_and_resume_without_building_model`。用会报错的模型工厂启动，并验证 `/sessions`、`/new`、`/resume` 和 `/context` 不构建客户端。诊断使用已知模型预算或现有的显式上限。实际发消息后才需要模型密钥。
- [x] 写 `test_agent_graph_is_built_only_for_new_dispatch_before_claim`。直接回复、`NeedsInput`、已结算重投和仅查询 Run 时无执行图构建。首个新计划执行前由 Agent 层为当前 `AgentRef` 构建一次，之后的工作单复用实例。执行模型配置失败时，编排库尚未取得该次派发权。
- [x] 写 `test_default_execution_profile_and_shell_modes`。使用真实构图和替身传输，验证模型请求仍使用现有设置里的模型标识，执行图只包含已绑定的 Agent，`task` 工具条目数为零。`off` 的命令执行次数为零，`confirm` 在工具调用之前暂停，`auto` 用替身断言原配置被传递。 [Deep Agents profile](https://docs.langchain.com/oss/python/deepagents/profiles)
- [x] 模型预算按阶段获取。Agent 首次处理新消息时加载决策模型，Planner 核对计划回执后再取模型，摘要模型在有待压缩材料时加载。编排在写入派发记录前调用 Agent 构图，Harness 查询已构建实例。覆盖缺少密钥、空输入和退出路径。
- [x] 在清除 `PYTHONPATH` 的环境下用 `uv run --locked python -m pytest` 运行定向和全量测试。

**验收结果** Python 3.12.16 和 3.15.2 各通过 53 个定向测试和 415 个全量测试。定向范围包括默认记忆装配、五层联调、Harness、规划、维护和编排。编排的 SQLite 事务先确认是否已有派发，再准备 Agent 图并写入派发记录，构图失败时回滚。模型调用在事务提交后执行。

### 任务 3 · 切换真实 main.py 入口并核对配置

**文件** `assistant2/main.py`、`assistant2/memory/launch.py`、`assistant2/memory/runtime.py`、`assistant2/task_plan/app.py`、`assistant2/orchestration/app.py`、`assistant2/tests/test_default_memory_cli.py`、`assistant2/tests/test_main.py`。新增 `memory.launch.open_default_memory_cli()`，各数据库所属模块公开路径解析入口，供正常装配和回执查询共同使用。

- [x] 写 `test_main_starts_persistent_cli_without_new_flags`，直接调用 `main()`，在无模型密钥、临时数据根下新建、列表和恢复会话。从不同目录启动时验证使用相同的项目身份和记忆根。
- [x] 写 `test_default_cli_uses_existing_db_overrides_on_submit_and_recovery`，覆盖环境变量、`.env` 和原默认路径。正常提交和中断恢复共用同一份计划库和编排库。恢复后引用原计划版本及 Run，派发记录仍为一条。
- [x] 写 `test_main_reports_bad_memory_storage_and_closes_on_exit`，覆盖无效或重定向的路径、损坏的会话库、无效 Shell 配置、EOF 和 `KeyboardInterrupt`。启动失败显示路径并以状态 `1` 退出，Ctrl-C 状态为 `130`。30 天清理保留边界、待审批及外项目会话。
- [x] 装配先读取已有 `.env`，再把项目路径、Agent 配置、Shell 模式、UTC 时钟和保留期传给 `open_memory_cli`。`main()` 进入装配上下文并调用 `cli.run()`。
- [x] 用 `uv run --locked python -m pytest` 运行定向与全量测试。旧链路用例直接调用原感知入口，默认 `main()` 用例覆盖记忆接线。

**验收结果** Python 3.12.16 和 3.15.2 各通过 60 个定向测试和 426 个全量测试。用临时目录和空模型密钥运行两次真实的 `uv run main.py`，新建和恢复同一会话，`/context` 显示已登记 0 次模型调用。无效存储路径输出会话库位置并以状态 `1` 退出。

### 任务 4 · 验证生产主路径并更新启动文档

**文件** `assistant2/tests/test_default_memory_cli.py`、`assistant2/tests/test_memory_integration.py`、`README.md`。

- [x] 通过同一 `main.py` 主路径和隔离替身验证问候直接回复、两个进程的 A→B→A、三步周报的一份 `WorkOrder` 和一次图调用、缺资料直接回程，以及编排已落回执的中断重投。重投保留原 Run，模型、派发和工具调用计数保持原值。验收使用临时库和只读工具替身。
- [x] 在临时数据根、空模型密钥和清除 `PYTHONPATH` 的环境中，用真实 `uv run main.py` 新建并恢复会话。两次进程均在 EOF 正常退出，`/context` 显示 0 次模型调用。
- [x] 更新 [assistant2 启动说明](../../../README.md#3-assistant2-持久会话-cli)，记录数据根、项目身份、会话命令、30 天保留期、现有数据库位置、Shell 模式及模型密钥的读取时机。

**验收结果** Python 3.12.16 和 3.15.2 各通过 34 个定向测试和 433 个全量测试。使用 `uv run --locked python -m pytest` 运行。定向范围为 `tests/test_default_memory_cli.py` 和 `tests/test_memory_integration.py`，全量范围为 `tests`。

**实测终端节选**

```text
感知层 CLI 已启动
> 已新建会话 05e07a89795b4752b66aa93cd40dd92d
> 已改名为「无密钥会话」
> →  1   无密钥会话  尚未对话  [05e07a89795b4752b66aa93cd40dd92d]

感知层 CLI 已启动
>    1   无密钥会话  尚未对话  [05e07a89795b4752b66aa93cd40dd92d]
> 已切换到「无密钥会话」
会话实际用量 未知 token，已登记 0 次模型调用。
```

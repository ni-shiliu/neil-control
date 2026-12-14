# Planner 对话支持实施计划

> **For agentic workers:** Use superpowers:executing-plans and superpowers:test-driven-development for this task. Start editing code after the plan is approved.

**目标** 让 `hi`、`你好`、道谢、闲聊和可直接回答的问题走现有计划链路，由 Agent 自然回复。

**架构** Planner 理解请求的语义。可直接回复的对话生成一个回复节点，由现有 Task 层发布计划，再由已绑定的 Agent 回复。本项使用现有的逐请求执行方式。

**技术栈** 现有 LangChain `ChatPromptTemplate`、`PlanningDecision`、SQLite 和 pytest。 [任务规划设计](../specs/2026-12-11-task-plan-layer-design.md#2-计划如何生成)

## 行为约定

| 输入 | Planner 输出 |
| --- | --- |
| 单纯问候、道谢、普通聊天或可直接回答的问题 | `plan`，包含一个文本回复节点。节点引用本次请求原文，依赖为空。回复内容由 Agent 生成。 |
| 问候后跟随明确任务 | 按实际任务生成计划。可分别验收的工作继续拆成多个节点。 |
| 已提出实际任务但缺少关键资料 | `needs_input`，询问完成该任务所需的资料。 |

生产代码由 Planner 判断语义，测试样例用来验证约定。会话历史和默认 Harness 接线各自沿用当前实现。

### 任务 1 · 明确单节点对话规划

**文件** `assistant2/task_plan/planner.py`、`assistant2/tests/test_task_plan_planner.py`、`assistant2/tests/test_main.py`。

**接口** 复用 `build_planner(model, *, method)`、`PlanningDecision` 和已有的 `PlanNode`，通过 `plan` 与 `needs_input` 两种现有结果交接。

- [x] 增加 Planner 提示词契约用例，覆盖 `hi`、`你好`、直接问答和带问候的周报请求，验证原文送达 Planner，系统提示包含三种情形的处理规则。
- [x] 增加 CLI 用例。通过模型替身验证 Planner 接收原文、SQLite 保存一个回复节点、CLI 展示 Agent 的回复。原有多节点周报和缺资料回归继续通过。
- [x] 在 `assistant2/` 运行 `python -m pytest tests/test_task_plan_planner.py tests/test_main.py -q`，确认旧提示下 4 项新增提示词测试失败，其余 42 项通过。
- [x] 更新 Planner 的系统提示，按语义区分可直接回复的对话、明确任务和任务所需资料不足三种情形，复用现有任务交接、存储和执行机制。
- [x] 定向测试 46 项通过，全量 `python -m pytest tests -q` 275 项通过。使用项目虚拟环境直接执行 `main.py </dev/null`，启动及 EOF 退出正常。回归使用替身模型，真实供应商的输出留待实测。

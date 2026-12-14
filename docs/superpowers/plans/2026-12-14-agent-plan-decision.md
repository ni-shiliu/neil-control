# Agent 判断是否需要计划的实施计划

> **For agentic workers:** Use superpowers:executing-plans and superpowers:test-driven-development. Implementation was approved on 2026-12-14.

**目标** 每次请求由已绑定的 Agent 按语义判断是否需要任务计划。普通聊天直接回复，工作任务继续沿现有链路执行。

**设计** 感知层提交原始 `IncomingRequest`，Agent 层绑定 `AgentRef` 后，使用该版本已登记的模型配置和角色提示词发起一次结构化调用。它同时决定路径，并在选择直接回复时生成正文。直接回复沿用 `OutgoingResponse(request_id=..., reply=...)`。需要计划时，Agent 层将已绑定的原请求交给 `task_plan`。 [当前 Agent 交接](../../../assistant2/agents/definitions/__init__.py) · [现有计划流程](../specs/2026-12-11-task-plan-layer-design.md)

**技术栈** LangChain 的 `ChatPromptTemplate`、现有结构化输出调用方式、Pydantic、pytest。沿用 Agent 层模型客户端工厂。

## 交接与验收约定

```mermaid
flowchart TD
    CLI["感知层提交 IncomingRequest"] --> Bind["Agent 层绑定 AgentRef"]
    Bind --> Decide{"Agent 模型一次调用"}
    Decide -->|reply| Reply["OutgoingResponse 携带正文"]
    Reply --> Show["CLI 展示正文"]
    Decide -->|plan| Plan["task_plan 接收已绑定的 IncomingRequest"]
    Plan --> TaskResult["沿当前任务链路返回 OutgoingResponse"]
```

| 情况 | 行为 |
| --- | --- |
| 问候、道谢、闲聊、可直接回答的问答 | Agent 选择 `reply`，正文随同一次模型调用返回。Planner、编排和执行工具的调用次数为零，SQLite 无任务记录。 |
| 明确的工作任务或需要操作外部资源 | Agent 选择 `plan`。原请求标识、正文和 Agent 绑定传给 `task_plan`，继续使用现有的规划、补资料和回执链路。 |
| Agent 的结构化结果无效或模型不可用 | 返回可读错误，当前请求在 Agent 层结束。 |

模型按语义判断意图。测试涵盖纯问候、普通问答和以问候开头的任务，规则代码只读取模型返回的决策。聊天使用当前请求的上下文。原有 Harness 生产接线继续单独安排。

## 任务 1 · Agent 语义决策与生成回复

**文件** 新增 `assistant2/agents/decision.py`、`assistant2/tests/test_agent_decision.py`。

**接口** `build_request_decider(model, *, system_prompt: str) -> Runnable[str, RequestDecision]`。`RequestDecision.kind` 为 `reply` 或 `plan`。`reply` 携带非空正文，`plan` 交给下一层规划。

- [x] 写模型替身测试，验证角色提示词、原始输入和决策规则进入同一次结构化调用。覆盖 `reply`、`plan`、空正文、冲突字段及模型异常。
- [x] 运行 `python -m pytest tests/test_agent_decision.py -q`，7 项新增用例在模块实现前全部失败。
- [x] 用现有的 LangChain 提示模板和结构化输出模式实现模型调用及结果校验。执行工具仍由现有任务链路使用。
- [x] 重跑 Agent 决策用例，7 项通过。

## 任务 2 · Agent 与 CLI 接入两条路径

**依赖** 任务 1。

**文件** `assistant2/agents/definitions/__init__.py`、`assistant2/perception/cli/session.py`、`assistant2/tests/conftest.py`、`assistant2/tests/test_agent_build.py`、`assistant2/tests/test_cli_session.py`。

- [x] 写入口和 CLI 用例。验证同一段输入随模型决策进入不同路径，无效决策停在 Agent 层，聊天回传正文。
- [x] 运行 `python -m pytest tests/test_agent_build.py tests/test_cli_session.py -q`，3 项新增用例在接入前失败。
- [x] 在默认入口按绑定版本获取决策 Runnable，使用已有模型客户端工厂和角色配置。工作任务沿用现有任务提交与执行入口。显式 `submit` 继续由调用方注入。
- [x] CLI 显示有正文且无规划结果、无执行状态的直接回复，继续支持计划、等待、失败与补资料回执。
- [x] Agent 接入、配置与 CLI 响应用例共 28 项通过。

## 任务 3 · CLI 全链路回归

**依赖** 任务 2。

**文件** `assistant2/tests/test_main.py`。

- [x] 使用默认 CLI 装配和模型替身验证 `hi`、普通问答及「你好，帮我写周报」。聊天只调用一次 Agent 决策、无计划提示和 SQLite 文件。周报原文送达 Planner 并保存计划。保留任务缺资料时追问的用例。
- [x] 定向测试 58 项通过，全量 292 项通过。用项目虚拟环境执行 `uv run --offline --active main.py`，启动和 EOF 退出正常。用同一命令输入 `hi` 时，当前环境返回「Agent 决策模型暂时无法响应」。完整的聊天回传已用替身验证。

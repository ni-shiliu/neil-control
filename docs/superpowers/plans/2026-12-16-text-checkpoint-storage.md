# assistant2 SQLite 明文会话存储设计

**目标** 在现有统一记忆目录里用 SQLite 明文保存每轮聊天。新库以空数据库启动，按需恢复新产生的会话和 Run。

**设计范围** 本轮梳理会话库的表关系及它与执行检查点的边界。Agent、Planner、编排和 Harness 继续按现有契约交接。持久化的聊天正文用 `TEXT`，执行检查点和中间写入用 JSON `TEXT`。

## 现在的重复来自哪里

1. 一次输入先登记在 `memory_requests` 的 `pending_text`，结算时再写进 `checkpoints` 的会话快照。索引和正文跨两个提交，崩溃恢复需要核对两处。
2. 保存每轮时会读取全量旧对话，把新轮加入 `turns` 后再写一份新快照。十轮会话会出现含第一轮、前两轮、前三轮等多份历史。
3. 模型用量行分别带用户、项目、会话、请求和 Run 标识。对话内的模型调用可以通过所属轮次查出这些关联。

## 建议的三张业务表

新库默认位置为 `~/.assistant2/memory/sessions-text.sqlite3`，编排回执默认写入 `assistant2/.data/orchestration-text.sqlite3`。

| 表 | 一行代表什么 | 核心字段 |
| --- | --- | --- |
| `conversations` | 一段聊天 | `thread_id` 主键，用户、项目、绑定 Agent、标题、置顶、创建时间、有效摘要和会话版本 |
| `turns` | 一次用户提交及其处理结果 | `turn_id` 主键，`thread_id` 外键，唯一 `request_id`，`user_text`、`reply_text`、处理状态、回复类型、时间和可选的 `plan_task_id`、`plan_version`、`run_id` |
| `model_usage` | 一次真实模型调用 | `model_call_id` 主键，归属轮次或会话、阶段、模型、输入和输出 Token、调用状态 |

```mermaid
erDiagram
    CONVERSATIONS ||--o{ TURNS : 包含
    TURNS |o--o{ MODEL_USAGE : 每轮产生
    CONVERSATIONS |o--o{ MODEL_USAGE : 独立压缩产生
```

- **聊天正文只落一行。** 首次收到消息插入 `turns`，写入 `user_text` 并标为处理中。收到回复时更新原行的 `reply_text` 和状态。会话目录按 `thread_id` 查这张表，按 `turn_id` 顺序恢复历史。`request_id` 用于去重，同一标识再次提交时核对会话归属和原文，使用已有结果或进入待核对流程。
- **摘要只保留当前有效版本。** 摘要文本放在 `conversations`，被纳入摘要的轮次更新覆盖标记。写摘要和覆盖标记使用同一事务。摘要生成和发布之间利用会话版本识别并发更新。
- **Token 按调用落一行。** 普通消息的决策、规划、执行和随轮摘要都通过 `turn_id` 关联。独立执行的 `/compact` 通过 `thread_id` 关联会话。每条用量记录只有一种直接归属，普通用量经 `turns` 查到会话。
- **自动笔记处理状态随轮次记录。** 把原先单独的 `memory_note_outcomes` 并入产生该笔记的轮次。笔记正文写入 `notes/` 里的 Markdown。轮次保存笔记 ID 和处理结果，待落盘的笔记意图在完成后收口。
- **项目和用户在会话登记一处。** 按会话查轮次及模型用量时，先在 `conversations` 核对归属。Agent 的执行版本按轮次保存，便于追溯一次调用的实际绑定。

读取会话正文只需执行：

```sql
SELECT turn_id, user_text, reply_text
FROM turns
WHERE thread_id = '<会话 ID>' AND state = 'complete'
ORDER BY turn_id;
```

## 执行状态的关联

```mermaid
flowchart LR
    Turn["turns · 用户原文、回执与状态"] -->|plan_task_id / plan_version| Plan["计划库 · 计划版本"]
    Turn -->|run_id| Receipt["编排库 · 派发权和运行回执"]
    Receipt -->|run_id| Execution["会话库 · Harness 执行检查点与中间写入"]
```

`plan_task_id`、`plan_version` 和 `run_id` 是跨库引用，用于查询具体计划版本和核对派发回执。一次需要执行的聊天轮次在首版关联一份工作单和一个 Run。编排负责取得派发权和登记回执，Harness 使用同一个 `run_id` 保存执行状态。

普通聊天从 `turns` 恢复。LangGraph 的 `checkpoints` 与 `writes` 在会话库里用于真实执行图，编排库也按需要保存自身检查点。两个库的检查点、元数据和中间写入都写入 JSON 文本。执行恢复所需的运行状态由各自的检查点保存，聊天目录查询只走三张业务表。

## 待审阅的取舍

| 选择 | 收益与代价 |
| --- | --- |
| **推荐三张业务表** | 轮次原文可以直接查，每次模型调用的阶段、重试和用量可追溯，独立压缩也有明确归属。常用查询只需要一次关联 |
| **两张业务表，把 Token 汇总并入轮次** | 表更少，一条 SQL 就能看每轮总量。逐次模型调用和真实重试明细需要另外编码，独立压缩的用量也需要额外字段 |

## 实施结果

会话启动时建立三张业务表。普通聊天的正文与回执通过 `turns` 明文查询，会话结算和目录更新使用同一事务。删除会话时对所属轮次、用量和可清理的 Harness 检查点统一提交，SQLite 写入失败时可用原会话重试。

新库采用文本检查点，项目的旧 SQLite 文件留在原路径。默认入口可以直接在空库里新建、重启和恢复会话。

Python 3.12.16 和 3.15.2 各通过 74 个定向测试和 438 个全量测试。用默认入口的周报联调库执行 SQL 核对，一轮用户输入和回复直接从 `turns` 读出，普通对话快照数为 0，派发记录为 1。会话库和编排库检查点的三个载荷列都逐行通过 `typeof(...) = 'text'` 和 `json_valid(...) = 1`，外键检查通过。

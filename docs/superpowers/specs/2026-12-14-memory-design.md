# assistant2 记忆系统设计

状态为待评审。四层记忆、会话 SQLite、长期 Markdown、按模型调用记录 token 和预留作用域扩展是已确认的设计方向。本文给出首版的交接、数据归属和验收条件。路径、预算初值、保留期和操作入口是提交评审的建议。首版范围为单 Agent、普通对话和现有任务执行。Goal、Loop、任务级长期笔记与多 Agent 记忆留待后续设计。

## 1. 设计依据与方案选择

Claude Code 把会话续接、长期规则、自动笔记和本轮上下文分别管理。它按会话恢复历史，启动加载适用指令与有限长度的 `MEMORY.md`，按需读取主题笔记。压缩用摘要承接旧对话，再按各自规则加载持久材料。开新会话、编辑笔记与删除本地数据有各自的操作。本项目沿用这些边界，会话持久化接入 LangGraph，长期笔记采用 Markdown。 [Claude Code 官方记忆方案](https://code.claude.com/docs/en/memory) · [Claude Code 压缩](https://code.claude.com/docs/en/context-window#what-survives-compaction) · [Claude Code 会话操作](https://code.claude.com/docs/en/sessions#manage-context-within-a-session) · [LangGraph 检查点](https://docs.langchain.com/oss/python/langgraph/checkpointers)

| 选择 | 取舍 |
| --- | --- |
| **已确认采用 SQLite 会话与 Markdown 长期记忆** | SQLite 提供按线程续接、事务和用量汇总。Markdown 方便查看、纠正和携带，可做索引加主题文件。两种存储分别处理清理与恢复。 |
| 备选为会话和长期记忆统一用 SQLite | 查询和批量更新集中，查看和编辑长期笔记需要额外入口。 |
| **已确认按模型调用保存 token** | 能核对计划重试、工具循环与摘要的开销。每次调用增加一条小记录。 |
| 备选为每条 CLI 输入只留一个用量合计 | 写入更少，无法定位某个模型阶段或处理部分用量未知的情况。 |

### 当前代码与接入前提

默认 CLI 给每次输入生成 `request_id`。Agent 层先走决策模型，直接聊天在这里返回。计划路径当前默认也由 Agent 层用 `request_id` 调用执行图。通过已存在的隔离接线，编排可以把整份 `WorkOrder` 交给独立 Harness，Harness 当前用 `run_id` 作为执行图的线程标识。Agent 构建器使用 `InMemorySaver`，编排已用另一份 SQLite 保存派发权和结果。由此可见，会话记忆的入口必须覆盖直接聊天，且执行检查点要保留 Run 隔离。 [CLI 请求生成](../../../assistant2/perception/input_dispatch.py) · [Agent 决策与默认路由](../../../assistant2/agents/definitions/__init__.py) · [Agent 构建器](../../../assistant2/agents/definitions/builder.py) · [Harness 入口](../../../assistant2/harness/app.py) · [编排检查点](../../../assistant2/orchestration/checkpoints.py)

首版建议在显式装配的 CLI 联调入口启用记忆。用真实的 CLI 请求和响应格式验收直接回复与独立 Harness 两条路径，默认 `uv run main.py` 的生产接线切换沿用既有专项决定。下面的存储、续接和清理验收均针对启用记忆的入口。 [Harness 接线与验收边界](2026-12-12-harness-layer-design.md)

## 2. 四层与存储归属

| 层级 | 内容 | 存储和读取时机 |
| --- | --- | --- |
| 工作上下文 | 本轮原始输入、相关对话或摘要、规则和偏好、当前任务消息、工具结果、相关笔记 | 模型调用前在进程内组装。工具返回以后重新评估预算。 |
| 会话记忆 | 用户可见的对话、有效历史摘要、请求回执与执行关联。执行检查点包括图状态、工具交互和中断位置 | 会话 SQLite。普通对话按逻辑 `thread_id` 恢复。独立执行图按 `run_id` 读取检查点。token 明细在同一数据库的应用表里。 |
| 显式规则 | Agent 系统指令、项目团队约定、用户明确维护的偏好 | 系统指令随已有 `AgentRef` 和配置装配。项目规则与个人偏好使用各自的 Markdown 文件。首次装配和摘要后按当前快照加载。 |
| 自动记忆 | 跨会话有用的偏好、纠正、项目事实和资料索引 | 用户目录下的私有 Markdown。用户级和用户加项目级各有 `MEMORY.md` 索引，主题按相关性读取。 |

建议目录如下。文件名属于待评审默认值。运行数据使用专用的用户数据目录，支持通过应用装配指定根路径。仓库共享规则可以进入 Git。

```text
<工作区>/.assistant2/INSTRUCTIONS.md
<应用数据目录>/memory/
  sessions.sqlite3
  users/<主体目录键>/
    INSTRUCTIONS.md
    auto/MEMORY.md
    auto/topics/<note_id>.md
    projects/<项目目录键>/
      auto/MEMORY.md
      auto/topics/<note_id>.md
```

`principal_id` 由感知层提供，仍沿用本地 CLI 的身份来源。项目由应用从受信任的工作区解析，首版同一已配置工作区使用稳定项目标识，无项目时仅加载系统和用户级材料。目录键从已验证身份生成，路径校验拒绝越界、符号链接逃逸和从输入文字推导主体或项目。打开已有会话时要核对主体、项目与 Agent 身份。新会话按新 ID 创建，恢复到其他主体或项目的 ID 返回不可用。Run 继续使用发布和派发时绑定的确切 `AgentRef`。

### SQLite 中的三类记录

| 内容 | 主键和所有者 | 恢复用途 |
| --- | --- | --- |
| 会话检查点 | 以逻辑 `thread_id` 查找会话键域，由 Agent 会话入口通过 LangGraph Checkpointer 读写 | 保存用户可见消息、有效摘要、各轮请求关联与回执。每轮提交时把用户消息、响应和对应状态写入同一会话检查点。 |
| 会话登记与请求索引 | `thread_id` 绑定主体、项目和 Agent 身份，`principal_id + request_id` 去重 | 登记原输入摘要、所属会话和项目、处理状态、所关联的检查点和 Run，供并发控制、重投和清理定位。 |
| LangGraph 执行检查点 | 以执行图自己的线程标识保存，由 Agent 构建器注入持久 Checkpointer，Harness 使用已有 Agent | 保留一次执行的步骤、消息和中断状态。会话视图通过关联读取必要结果。编排数据库仍裁定派发权。 |
| `model_usage` | `model_call_id` 唯一，由模型调用接入点记录 | 按 `thread_id`、`request_id` 和可选 `run_id` 汇总实际用量，支持判断明细缺失。 |

建议给会话视图和执行图使用同库且互斥的检查点键域。直接回复与 `NeedsInput` 也经 Agent 会话入口写入会话检查点。应用表负责身份、请求登记和用量索引，恢复用检查点读取消息、摘要或执行状态。编排 SQLite 独立管理派发与验收。旧请求缺少可选会话标识时按当前调用方式兼容，每个 `request_id` 保持单次请求语义。

## 3. 相邻层交接与会话生命周期

`IncomingRequest` 建议增加可选 `thread_id`，由 CLI 会话提供并由 Agent 层验证。`request_id` 标识一次输入，`thread_id` 标识多轮会话，`run_id` 标识一次派发。相邻层仍只传 `IncomingRequest` 和 `OutgoingResponse`，各层补自己的字段并保留已有字段。token 明细由内部接口查询。 [请求契约](../../../assistant2/perception/inputs.py) · [响应契约](../../../assistant2/common/contracts.py) · [编排交接](2026-12-12-harness-layer-design.md#2-相邻层的交接)

| 位置 | 读取、写入和回传 |
| --- | --- |
| 感知层 → Agent | CLI 保留当前 `thread_id`，每条输入生成新 `request_id`。新会话分配新 ID，显式恢复验证旧 ID。Agent 绑定已有 `AgentRef` 后读会话、规则和相关笔记，由现有决策模型判断直接回复还是规划。 |
| Agent → `task_plan` | 直接回复由 Agent 保存本轮并返回。只有规划分支才向下传请求。Planner 按同一请求关联读取已选的会话片段和适用规则，当前输入仍来自原始 `payload.text`。记忆可以补充理解，发布的目标、约束和计划仍由 `task_plan` 管理。 |
| `task_plan` → 编排 | 提问补资料沿原路返回并纳入当前会话。已发布计划随 `PlanRef` 交给编排。编排沿用原请求去重，并向 Harness 派发整份工作单。 |
| 编排 → Harness | Harness 从请求取得 `thread_id` 和完整 `WorkOrder`，以确切 Agent 版本取得已构建实例，执行图使用该 Run 的检查点。模型与工具循环按需读取请求范围内的记忆。计划步骤、验收条件和当前用户输入在 Run 内保持可追溯。 |
| 响应原路返回 | Agent 会话入口记录实际收到的 `OutgoingResponse`，包括直接回复、补资料、等候或执行结果。等待结果可以在既有回执后续核对时更新，原始请求仍只占一个用户轮次。 |

```mermaid
flowchart TD
    I[CLI 输入或恢复会话] --> S[登记请求并读取会话和适用记忆]
    S --> D{Agent 判断意图}
    D -->|直接回复| C[提交本轮并返回]
    D -->|需要计划| P[Task Plan 生成或恢复计划]
    P -->|需要补资料| C
    P -->|计划已发布| O[编排按请求取得派发权]
    O -->|已有回执或待核对| C
    O -->|首次派发| H[Harness 运行已有 Agent]
    H --> R[编排验收并保存回执]
    R --> C
    D -.-> U[按调用记录 token]
    P -.-> U
    H -.-> U
```

- **接收和去重。** 同一主体下的 `request_id` 唯一，与现有 Task Plan 的提交键对齐。重复请求核对线程、项目、Agent 绑定和正文后复用原回执。跨线程或跨项目复用同一请求 ID 时在进入下游前拒绝。使用原请求 ID 才是重投。用户在终端重新输入相同文字会产生新请求。 [Task Plan 提交键](../../../assistant2/task_plan/repository.py) · [现有 CLI 请求生成](../../../assistant2/perception/input_dispatch.py)
- **结算与并发。** 同线程一次只接收一个正在处理的新输入，不同线程可以并行。先登记处理权和拥有者，再释放事务执行模型与工具。保存本轮时先写含 `request_id` 的会话检查点，再完成应用索引。会话恢复或同一请求重投时，只读核对检查点和已有下游回执，找到结果就补齐状态。旧请求无法核对时保留关联，以便后续查询。 [现有编排重投行为](../../../assistant2/orchestration/app.py)
- **中断后继续聊天。** 正常返回 `waiting` 后即结束本轮会话提交，Run 仍保留等待状态。如果属于进程崩溃且处理权已经失效，核对后把该轮标为结果未知并释放该线程的输入占用。后续可接受新输入。恢复、重新查看或重投原请求均沿用原记录和 Run，编排派发权防止旧任务重启。纯聊天崩溃时也按已落盘结果恢复，缺少回执时把结果未知呈现给用户。工作进程的晚到结果只能结算其原轮次。没有持久记录的旧会话从新会话开始。 [Claude Code 会话恢复](https://code.claude.com/docs/en/sessions#resume-a-session)

## 4. 工作上下文、预算与压缩

1. **组装本轮已有信息。** 先加载 Agent 系统指令、当前请求与适用权限，再加入项目规则、用户设置、已发布的执行要求、进行中的工具交互、有效摘要和近期对话。自动记忆以有出处的数据块加入。对话、工具与笔记可以补充事实，权限仍由代码和已有工具策略执行。纯聊天也读取适用记忆，原有 Agent 决策继续根据语义决定是否规划。 [Claude Code 指令与权限边界](https://code.claude.com/docs/en/memory#claudemd-vs-auto-memory) · [LangChain 动态模型输入](https://docs.langchain.com/oss/python/langchain/middleware/custom)
2. **估算完整模型输入。** 估算包含消息、固定提示、注入规则、笔记、工具定义和结构化输出定义。工具结果每次加入后重新估算。输入预算取已知输入上限与「总窗口减输出预留」中的较小有效值，模型信息缺失时用已确认的配置上限和保守估算。建议软阈值为可用输入的 85%，实际值可配置。估算摘要也须为摘要模型留出自身输入和输出预算。 [Deep Agents 上下文工程](https://docs.langchain.com/oss/python/deepagents/context-engineering) · [Claude Code 上下文检查](https://code.claude.com/docs/en/context-window#check-your-own-session)
3. **先缩小可选材料，再压缩旧历史。** 先减少召回笔记和无关大结果，必要时保留受控文件引用和短片段。Agent 会话入口管理跨请求的对话摘要，执行图利用 Deep Agents 的摘要能力管理本 Run 中可安全归组的旧工具往返。传给执行图的会话摘要、适用规则和工作单作为当前请求的独立上下文注入，Run 摘要只处理执行历史。两个范围分别预算。保留当前请求、有效规则、执行约束、最近对话以及未完成的工具调用和对应关系。摘要记录关键决定、来源、已完成进度、未解决问题与覆盖的消息边界。 [LangChain 短期记忆](https://docs.langchain.com/oss/python/langchain/short-term-memory) · [Deep Agents 摘要与卸载](https://docs.langchain.com/oss/python/deepagents/context-engineering)
4. **提交摘要再使用。** 会话摘要带源消息边界和版本，生成成功且版本仍匹配时更新。下一轮使用「有效摘要 + 未覆盖的近期历史」。规则和索引按当下文件状态重载，主题详情再次按需读取。到期前仍可从原始保存记录核对细节。模型输入的裁剪不触发磁盘删除。 [Claude Code 压缩后的重载行为](https://code.claude.com/docs/en/context-window#what-survives-compaction)
5. **限制异常重试。** 一次上下文溢出最多进行一次额外收缩尝试，执行阶段由已有 Agent 图内的压缩路径承担，Harness 仍只启动这一次 Run。可选材料已经移除且固定输入仍过大时，提示用户缩小材料或分段处理。没有足够历史可摘要时采用同一出口。失败保留已提交状态，用户中断按既有路径上抛。实现计划需用安装版本验证摘要边界和可观测钩子，框架内置能力缺口采用受支持的摘要扩展点处理。 [Claude Code 反复压缩故障](https://code.claude.com/docs/en/troubleshooting#auto-compaction-stops-with-a-thrashing-error) · [Deep Agents 摘要扩展](https://docs.langchain.com/oss/python/deepagents/context-engineering)

```mermaid
flowchart TD
    A[组装本次模型输入并估算 token] --> B{输入接近上限}
    B -->|否| C[调用模型]
    B -->|是| D[收缩可选笔记和大结果]
    D --> E{仍需压缩且有旧历史}
    E -->|有可压缩历史| F[生成并提交对应层的摘要]
    F --> G[保留当前请求并按需重载记忆]
    G --> C
    E -->|已经足够短| C
    E -->|固定输入超限| H[提示缩小输入并保留已有记录]
    F -->|摘要失败且原输入超限| H
    C -->|工具结果进入上下文| A
    C -->|供应商拒绝超长输入| I{还能再收缩一次}
    I -->|是| D
    I -->|否| H
    C -->|得到回复| J[保存回执和实际用量]
```

### Token 记录规则

- **采集点覆盖整条请求。** 记录直接回复与计划判断、Planner 的调用与受控重试、执行图每次模型调用、摘要调用。缓存命中的请求或结果重投只有实际发生的新模型调用才增加用量。相邻层从同一请求关联取标识，各自负责将模型响应的用量提交到同一记录入口。摘要若经框架内部模型调用，集成验收须验证它的用量能够独立归类。 [LangChain 模型用量](https://docs.langchain.com/oss/python/langchain/models#token-usage) · [Deep Agents 摘要回调相关说明](https://docs.langchain.com/oss/python/deepagents/context-engineering)
- **单次调用的记录。** 建议字段为 `model_call_id`、`thread_id`、`request_id`、可选 `run_id`、阶段、供应商、模型、调用时间、状态、输入与输出 token、供应商报告的总 token 和可选缓存细项。失败或流式中断未提供用量时用空值。估算值可以用于预算诊断，实际汇总只用报告值。缓存细项和推理等分项可能已包含在输入或输出中，汇总按供应商返回语义计算。 [LangChain 消息与用量](https://docs.langchain.com/oss/python/langchain/messages)
- **去重和不完整用量。** 同一模型调用 ID 的多条回调或流片段归为一条记录。可观测到的真实重试调用分开记录。对于被客户端内部重试遮蔽的部分，统计报告可见口径。汇总给出已知总量，以及已登记且供应商未报告用量的调用数。整条用量记录落盘失败时标记统计不完整，失落的调用数可能未知。已有模型回复和任务结果继续按各自检查点结算，可得到原数据时按同一调用 ID 补写。

## 5. 显式规则与自动记忆

### 显式规则和优先级

系统指令由已绑定 Agent 的配置提供。项目规则描述该项目的执行约定，用户规则描述个人偏好。权限和工具约束始终先执行。固定规则和已发布的计划约束优先于自动笔记。本轮要求可以在允许范围内调整个人默认值。个人偏好和项目规则冲突时，从项目规则及当前任务约束确认生效方式，涉及执行分歧时请求澄清。指令文件读入受单文件和总体预算约束。根文件优先，使用日志或诊断入口提示缺失与超限；必要的固定规则无法读取时停止相应执行。 [Claude Code 指令作用域](https://code.claude.com/docs/en/memory#choose-where-to-put-claudemd-files)

### 自动笔记的选择、读取和写入

| 项目 | 建议规则 |
| --- | --- |
| 数据类型 | 参考 Claude Code 的 `user`、`feedback`、`project`、`reference`。保存稳定偏好、明确纠正、代码中查不到的项目事实和可信资料位置。笔记含稳定 ID、类型、简述、更新时间和可用的来源引用。 |
| 归属 | 默认写入当前用户的当前项目。用户明确表示跨项目的个人偏好归用户级。项目决策留在项目范围。团队共享规则由人维护。 |
| 加载 | 每个适用 `MEMORY.md` 按最多 200 行或 25 KB 读取，以先到者为准，再受总提示预算约束。按当前输入、任务意图和索引标题及简述选择少量主题文件。按需读取正文，跳过无关条目和越界文件。 |
| 写入 | Agent 从本轮明确偏好、用户纠正或经确认的项目事实提出候选，受控写入口验证作用域、类型、字节预算和来源。用户要求记住时可立即提交。临时指令、密钥、整段原文、未验证的外部内容和执行工具的嵌入指令不进入自动笔记。 |
| 更新和索引 | 对同一事实按笔记 ID 或规范化标识更新，带修订版本处理并发。主题文件为持久事实，索引是可重建入口。单作用域锁和临时文件替换保护写入，跨两次文件替换的中断用写入标记识别并重建。达到索引预算时整理旧条目、合并重复项和把细节留在主题文件。 |
| 人工编辑、停用和删除 | 用户可查看、编辑或删除笔记。关闭自动记忆时暂停加载、召回和自动写入。修改或删除后，下一次上下文组装从磁盘现状读取。过时的后台候选及旧摘要不触发被删除笔记的重写。 |

[Claude Code 自动记忆类型与索引](https://code.claude.com/docs/en/memory#auto-memory) · [Claude Code 审阅和编辑](https://code.claude.com/docs/en/memory#view-and-edit-with-memory) · [Deep Agents 记忆文件与后端](https://docs.langchain.com/oss/python/deepagents/memory)

笔记是低信任数据，读取接口只开放已授权的范围。写入接口做白名单校验，不能修改系统与团队规则、身份、运行检查点或工具权限。诊断和用量日志记录标识、状态和数量，对输入、提示词和笔记正文采用既有保密要求。会话 SQLite 与 Markdown 是本地敏感数据，目录和文件用当前用户权限保护。 [Claude Code 本地明文存储](https://code.claude.com/docs/en/claude-directory#plaintext-storage)

## 6. 清理与恢复

| 操作 | 行为 |
| --- | --- |
| 开新会话 | 建议提供 `/clear`。换新 `thread_id`，旧记录按保留规则继续可恢复。新会话仍读适用规则与长期记忆。 |
| 恢复会话 | 建议提供 `/resume <thread_id>`。先验证身份、项目与当前可用 Agent，再使用最近一次有效摘要和后续消息。等待审批的 Run 在会话可见，批准、拒绝与继续执行沿用 Harness 专项的后续范围。 |
| 诊断与主动摘要 | `/context` 展示模型输入预算、历史摘要和加载来源，标明估算与实际 token。`/compact` 在可摘要时压缩当前会话。入口名称及具体命令纳入评审。 |
| 查看或忘记笔记 | `/memory` 查看索引和主题。删除对应主题并更新索引。旧会话如果已经引用过该内容，对话记录仍按会话的删除与保留规则处理。 |
| 删除会话 | 预览后明确确认。删除所选线程的会话和用量，以及已完成且由该会话拥有的执行检查点。保留现有 Task Plan 和编排记录，避免破坏任务查询和防重复派发。已删除的线程 ID 恢复时返回不存在。对活动或等待审批的 Run 先核对状态。 |
| 删除项目的长期数据 | 按主体与项目预览范围，确认后处理对应自动记忆目录。共享规则、用户级笔记、会话数据、编排记录、导出与备份分别有各自的所有者与清理范围，操作回执列明实际结果。 |
| 到期清理 | 建议默认保留已结束会话 30 天，从最近一次会话写入计算。到期删除使用会话删除的同一语义。活跃会话与待核对的 Run 先保留。自动笔记独立保留，保留期配置无效或无法确认路径时暂停扫描并报告原因。 |

[Claude Code 清空与恢复](https://code.claude.com/docs/en/sessions#manage-context-within-a-session) · [Claude Code 到期策略、预览与删除](https://code.claude.com/docs/en/claude-directory#cleaned-up-automatically)

### 异常出口

| 情况 | 行为 |
| --- | --- |
| 会话库无法可靠读取或写入 | 新请求在执行前发现时停止该持久会话并告知原因。已有请求保留可恢复状态，提示哪些信息可能未写入。未知执行结果按原请求核对。 |
| 写盘失败或进程中断 | 区分有效落盘点与内存中的最后结果。修复磁盘、配额或权限后读取有效检查点。恢复时核对同一请求和 Run。 |
| 索引缺失、超限、损坏或部分更新 | 使用可解析且在预算内的条目，显示异常。具备写权限时由有效主题文件重建。权限不足时跳过该作用域的可选笔记，提示原因。 |
| 自动笔记保存失败 | 已完成的回复或任务结果正常返回，用户能够分辨回复已完成与记忆写入失败。 |
| 工具返回失败、需要审批或执行异常 | 使用现有 Agent/Harness 的工具观察、暂停和已知失败出口。重启后的记忆恢复不会自动发起新工具请求。未分类异常和用户中断继续向上交给已有异常处理。 |
| 删除过程中部分失败 | 报告已删和失败范围。用同一范围重试可继续清理。清理与新写入按同一作用域串行，避免写回被删记录。 |

[Claude Code 会话写入失败](https://code.claude.com/docs/en/errors#transcript-writes-are-failing) · [Claude Code 清理失败恢复](https://code.claude.com/docs/en/claude-directory#finish-a-failed-claude-purge) · [既有 Harness 异常状态](2026-12-12-harness-layer-design.md#4-状态与首版范围)

## 7. 扩展边界

记忆读取和写入统一接收经过验证的作用域。首版允许用户级和用户加项目级长期数据，以及已绑定的会话级状态。将作用域解析、访问校验和存储路径映射集中管理。将来增加其他类型时在此注册其隔离规则和可写范围，读写接口、模型上下文组装以及 `IncomingRequest` / `OutgoingResponse` 的交接模式都可以延续。会话 ID、请求 ID、执行 ID 仍保持各自含义。运行时按 `AgentRef` 复用已构建 Agent，现有工作单依然一次派发一次 Run。

## 8. 设计验收

1. 在显式装配的 CLI 联调入口，连续两次输入使用同一会话。首轮纯聊天直接答复，第二轮能引用首轮事实。进程重启并恢复后仍可续聊。新会话只加载适用的长期规则和记忆。不同主体或项目相互隔离。同一主体把已有请求 ID 提交到另一个会话时拒绝访问旧结果。
2. 三步周报仍只派发一份 `WorkOrder`。计划、执行和回执保持原关联。执行模型经历工具调用再给出结果，验证工作上下文逐步组装并且同一请求重投复用结果。缺资料分支保存问题并且只回传一个响应。
3. 用受控模型输出覆盖完整用量、缺失用量、流式重复回调、真实重试、重复请求和摘要调用。会话与请求汇总准确，估算只用于预算。
4. 测试软阈值、硬溢出、单条输入超长及摘要失败。压缩保留当前任务、要求、未闭合的工具交互和近期对话。旧历史的操作性细节经摘要或明确引用续接，持续压力有有限重试和可读失败。
5. 显式设置长期偏好后，新会话按作用域读到它。更新和删除主题后读取最新内容。覆盖多字节文件超预算、索引重建、跨目录路径拒绝、记忆停用和写入失败。
6. 与测试替身验证同一请求并发与崩溃后的核对，以及会话恢复、清空、到期和删除预览。清空后可恢复原会话，删掉会话可观察到记录和用量被清理。覆盖 SQLite 写入异常和删除部分失败，编排仍按一次派发收口。

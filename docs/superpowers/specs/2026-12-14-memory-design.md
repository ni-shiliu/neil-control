# assistant2 记忆系统设计

状态为待评审。首版让用户新建多段独立聊天，从带标题的会话列表选中任意一段并继续。已确认的设计方向包括四层记忆、会话 SQLite、长期 Markdown、按模型调用记录 token 和预留作用域扩展。本文给出会话操作、读写节点、压缩时机和验收条件。首版范围为单 Agent、普通对话和现有任务执行。Goal、Loop、任务级长期笔记与多 Agent 记忆留待后续设计。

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

### 多会话的使用方式

一个 CLI 实例一次选中一段聊天。切换后，下一条输入写入选中的 `thread_id`。例如先在「编写编排层规格」聊到工作单交接，再新建「生成 BOSS 招呼语」。从列表切回第一段后，输入「刚才的工作单怎么派发」，Agent 从第一段的会话检查点继续。两个会话各有历史、摘要和 token 用量。两段位于同一用户、同一项目时，依照各自本轮需要读取适用的长期笔记。Claude Code 的会话选择器同样提供从列表打开旧会话的入口。 [Claude Code 会话选择器](https://code.claude.com/docs/en/sessions#use-the-session-picker)

```text
> /sessions
    1  ★  编写编排层规格       14:36
  → 2     生成 BOSS 招呼语      14:28
    3     完善 11 月核查报告   昨天
> /resume 1
已切换到「编写编排层规格」
```

| 操作 | 感知层与会话服务的行为 |
| --- | --- |
| 新建 `/new` | 分配新的 `thread_id`，落库一条绑定主体和项目的空会话登记，再设为当前会话。显式新建时列表显示「新会话」。首次普通输入也可懒创建会话。Agent 身份在首次业务输入通过路由时绑定，已绑定的会话恢复时核对该身份。 |
| 列表 `/sessions` | 按当前主体和项目查询会话登记，只读标题、是否置顶、最后对话时间和 ID。显示当前项，置顶项在前，各组按最近对话时间倒序，同时间以 ID 稳定排序。 |
| 切换 `/resume <编号或 thread_id>` | 编号来自最近一次 `/sessions` 的列表快照。服务重新核对目标是否存在、主体、项目和已绑定的 Agent 身份，读取目标检查点的最近消息和已有等待状态。合法空会话按空历史打开。验证成功后才改当前指针。无效、过期或已删除的目标给出提示，当前聊天仍可继续。 |
| 标题与置顶 | 建议保存首个有效用户轮次时从输入首行生成长度受限的显示标题，去掉控制字符，空标题回退为「新会话」。自动取标题使用本地文本处理。用户改名后保留其命名。置顶只改变排序，标题和置顶状态写会话登记，均可在重启后恢复。手动改名与置顶的入口名称留给实现计划确定。 |

会话控制命令在 CLI 本地进入会话服务，列表、新建、切换和改名无需模型调用。当前会话指针属于 CLI 进程，列表和会话数据在 SQLite。现有 CLI 同步接收一轮回执后继续读取命令，并行 CLI 可以分别选中不同会话。每次业务输入锁定提交时的 `thread_id`，晚到的回复、token 和笔记来源仍归原会话。退出或者切换时，已提交的轮次照常保留。将来可用同一会话目录查询为图形界面提供列表、排序和选中入口。

```mermaid
flowchart TD
    New[新建聊天] --> Register[写入空会话登记]
    Register --> Select[更新 CLI 当前 thread_id]
    Query[打开会话列表] --> List[从 SQLite 读标题和最近对话时间]
    List --> Pick[选中一段聊天]
    Pick --> Verify{验证目标会话归属}
    Verify -->|通过| Restore[读取目标线程的会话检查点]
    Restore --> Select
    Verify -->|失败| Reject[提示并保留当前聊天]
    Select --> Input[下一条输入使用该 thread_id]
```

## 2. 四层与存储归属

| 层级 | 内容 | 存储和读取时机 |
| --- | --- | --- |
| 工作上下文 | 本轮原始输入、相关对话或摘要、规则和偏好、当前任务消息、工具结果、相关笔记 | 模型调用前在进程内组装。工具返回以后重新评估预算。 |
| 会话记忆 | 用户可见的对话、有效历史摘要、请求回执与执行关联。执行检查点包括图状态、工具交互和中断位置 | `memory/sessions.sqlite3`。普通对话按逻辑 `thread_id` 恢复。独立执行图按 `run_id` 读取检查点。token 明细在同一数据库的应用表里。 |
| 显式规则 | Agent 系统指令、项目团队约定、用户明确维护的偏好 | 系统指令随已有 `AgentRef` 和配置装配。项目规则与个人偏好放在 `memory/rules/` 下。首次装配和摘要后按当前快照加载。 |
| 自动记忆 | 跨会话有用的偏好、纠正、项目事实和资料索引 | 私有 Markdown 统一放在 `memory/notes/` 下。用户级和用户加项目级各有 `MEMORY.md` 索引，主题按相关性读取。 |

所有持久记忆统一放在 `data_root/memory/`。`data_root` 由启用记忆的入口传入，工作区用于确定项目身份。Agent 的基础系统指令仍从现有 Agent 配置装配。项目规则按项目归档，由人直接在 `memory/rules/` 下维护。

```text
data_root/memory/
  sessions.sqlite3
  rules/
    users/<主体目录键>/INSTRUCTIONS.md
    projects/<项目目录键>/INSTRUCTIONS.md
  notes/
    users/<主体目录键>/
      MEMORY.md
      topics/<note_id>.md
      projects/<项目目录键>/
        MEMORY.md
        topics/<note_id>.md
```

应用用同一套路径解析定位会话库、规则和主题目录，按各自的权限读写。`rules/projects/` 供同一数据目录内获准使用该项目的请求读取。`notes/` 的项目笔记仍按主体和项目双重隔离。会话库、用户规则和自动笔记按本机用户权限保护。

`principal_id` 由感知层提供，仍沿用本地 CLI 的身份来源。项目由应用从受信任的工作区解析，首版同一已配置工作区使用稳定项目标识，无项目时仅加载系统和用户级材料。目录键从已验证身份生成，路径校验拒绝越界、符号链接逃逸和从输入文字推导主体或项目。打开已有会话时要核对主体、项目与 `agent_id`。同一个 Agent 升级版本后，新一轮可使用路由当前版本，前提是会话检查点仍可读取，且路由仍指向该 `agent_id`。不符时报告不可用。已提交的请求保留各自确切的 `AgentRef` 和 Run 关联，重投核对原记录，由原派发版本归属已有执行状态。

### SQLite 中的会话、执行和用量记录

| 内容 | 主键和所有者 | 恢复用途 |
| --- | --- | --- |
| 会话检查点 | 以逻辑 `thread_id` 查找会话键域，由 Agent 会话入口通过 LangGraph Checkpointer 读写 | 保存用户可见消息、有效摘要、各轮请求关联与回执。每轮提交时把用户消息、响应和对应状态写入同一会话检查点。 |
| 会话登记 | `thread_id` 绑定主体、项目和 Agent 身份，由会话服务管理 | 存标题、标题来源、置顶状态、创建时间、最后对话时间和最近会话检查点引用。列表查询读登记数据。新建时写基础记录，首轮或后续对话结算时补标题和时间。 |
| 请求索引 | `principal_id + request_id` 去重，由 Agent 会话入口管理 | 登记原输入摘要、所属会话和项目、确切 `AgentRef`、处理状态、所关联的检查点和 Run，供并发控制、重投和清理定位。 |
| LangGraph 执行检查点 | 以执行图自己的线程标识保存，由 Agent 构建器注入持久 Checkpointer，Harness 使用已有 Agent | 保留一次执行的步骤、消息和中断状态。会话视图通过关联读取必要结果。编排数据库仍裁定派发权。 |
| `model_usage` | `model_call_id` 唯一，由模型调用接入点记录 | 按 `thread_id`、`request_id` 和可选 `run_id` 汇总实际用量，支持判断明细缺失。 |

建议给会话视图和执行图使用同库且互斥的检查点键域。直接回复与 `NeedsInput` 也经 Agent 会话入口写入会话检查点。应用表负责身份、请求登记和用量索引，恢复用检查点读取消息、摘要或执行状态。编排 SQLite 独立管理派发与验收。旧请求缺少可选会话标识时按当前调用方式兼容，每个 `request_id` 保持单次请求语义。

## 3. 相邻层交接与会话生命周期

`IncomingRequest` 建议增加可选 `thread_id`，由 CLI 会话提供并由 Agent 层验证。`request_id` 标识一次输入，`thread_id` 标识多轮会话，`run_id` 标识一次派发。相邻层仍只传 `IncomingRequest` 和 `OutgoingResponse`，各层补自己的字段并保留已有字段。token 明细由内部接口查询。 [请求契约](../../../assistant2/perception/inputs.py) · [响应契约](../../../assistant2/common/contracts.py) · [编排交接](2026-12-12-harness-layer-design.md#2-相邻层的交接)

| 节点 | 读取什么 | 写入什么 |
| --- | --- | --- |
| **感知层受理输入** | 当前已选的 `thread_id` 和已验证的本地主体。列表与切换走上一节的会话操作。 | 为业务输入生成 `request_id`，构造 `IncomingRequest`。会话和记忆的内容由后续入口写入。 |
| **Agent 登记并判断意图** | 绑定已有 `AgentRef`，验证线程归属并核对是否重投。新请求读取当前线程的有效摘要和未覆盖的近期消息，再读系统指令、团队规则、用户偏好、适用的 `MEMORY.md` 和少量相关主题。首次输入尚无历史时用相同路径处理。 | 调用任何模型前，在 SQLite 请求索引登记请求指纹、线程与处理权。构建请求级上下文，做好决策模型调用前的预算检查。直接回复进入本轮结算。 |
| **`task_plan` 生成或读取计划** | 收到原请求和已绑定 Agent。读取当前请求关联的有效会话片段和适用规则，用作理解需求和补资料的依据。需要更多项目背景时，通过已授权的记忆入口读相关主题。当前输入始终取原始 `payload.text`，发布计划以计划库为准。 | 计划生成后由 `task_plan` 在原计划库发布并补齐 `PlanRef`。`NeedsInput` 原路返回，进入同一会话结算。 |
| **编排取得派发权** | 读请求标识、准确计划版本、编排检查点和已有回执。根据已发布计划及输入解析工作单。 | 派发前在编排 SQLite 保存派发权、整份 `WorkOrder` 和 `run_id`。收回 Harness 响应后保存验收结果。重投读取回执或等待状态。 |
| **Harness 运行整单** | 校验请求和工作单，取得 Agent 层已构建的实例。读取工作单、该请求适用的规则和执行所需的会话摘要或主题笔记。Run 使用自己的检查点，新 Run 起于当前工作单，工具结果加入这个 Run 的状态。 | 启动一次 Agent 图。SQLite Checkpointer 记录该 Run 的运行步骤、工具交互和中断位置。终态按既有契约返回编排。 |
| **各模型调用完成** | 取模型响应中供应商报告的 token、状态和调用关联。 | 按 `model_call_id` 写 `model_usage`，覆盖 Agent 决策或直接回复、Planner、执行图和摘要。用量写入独立于会话回执。 |
| **Agent 结算本轮** | 接收直接回复、`NeedsInput`、执行结果或等待回执，核对原线程、请求和已存在结果。 | 先把用户输入、可展示回执和合格的待写笔记意图写入同一会话检查点，再补齐请求索引、首次标题与最后对话时间。之后写 Markdown 主题和索引，再返回 `OutgoingResponse` 交给 CLI 显示。 |

同一请求的规则和选中的笔记通过按请求关联的内部读取入口提供给 Agent、Planner 和 Harness。作用域由已验证的会话登记解析，跨层请求只携带原请求和关联标识。各模型阶段根据自己的输入预算取得片段，工作单的目标、约束和验收条件保持由计划及编排管理。笔记候选来自本轮可归因的用户表述、纠正或确认事实，持久化前按第 5 节验证。Agent 在原轮次提交成功后统一结算长期写入，重投用请求关联与笔记修订防止重复新增。

```mermaid
sequenceDiagram
    participant CLI as 感知层 CLI
    participant A as Agent 会话入口
    participant M as 会话 SQLite 与 Markdown
    participant T as task_plan
    participant P as 计划库
    participant O as 编排
    participant H as Harness 与已有 Agent 图
    CLI->>A: IncomingRequest 带选中的 thread_id
    A->>M: 核对归属和重投并登记请求
    alt 已登记的原请求
        A->>M: 读取原回执并按需补齐索引和有效待写笔记
        alt 回执已确认
            A-->>CLI: 原 OutgoingResponse
        else 处理仍在进行或结果未知
            A-->>CLI: 原请求的待核对提示
        end
    else 首次处理
        A->>M: 读当前摘要近期消息规则和相关笔记
        A->>A: 模型前预算检查并判断意图
        A->>M: 写实际决策或直接回复调用的 token
        alt 直接聊天
            A->>A: 取得回复
        else 需要计划
            A->>T: IncomingRequest 带 AgentRef
            T->>M: 读取本请求需要的历史和规则
            T->>M: 有新模型调用时写实际 token
            alt 需要补资料
                T-->>A: OutgoingResponse 含 NeedsInput
            else 有可发布计划或已存计划
                T->>P: 首次发布写计划和版本
                T->>O: IncomingRequest 带 PlanRef
                O->>O: 写编排检查点并核对派发权
                alt 首次派发
                    O->>H: IncomingRequest 带整份 WorkOrder
                    H->>M: 读执行所需记忆并打开本 Run 检查点
                    H->>H: 启动一次已有 Agent 图
                    loop 同一 Run 内的模型和工具循环
                        H->>M: 每次模型调用结束时写实际 token
                        H->>M: 按图步骤保存 Run 检查点
                    end
                    H-->>O: OutgoingResponse 带执行状态
                    O->>O: 验收并写编排回执
                else 已有派发记录
                    O->>O: 读已有回执或等待状态
                end
                O-->>T: OutgoingResponse
                T-->>A: 原响应上行
            end
        end
        A->>M: 写用户轮次回执和待写笔记意图的检查点
        A->>M: 更新索引标题和时间
        opt 有通过校验的记忆候选
            A->>M: 写主题文件并更新 MEMORY.md
        end
        A-->>CLI: OutgoingResponse
    end
```

- **接收和去重。** 同一主体下的 `request_id` 唯一，与现有 Task Plan 的提交键对齐。重复请求核对线程、项目、Agent 绑定和正文后复用原回执。跨线程或跨项目复用同一请求 ID 时在进入下游前拒绝。使用原请求 ID 才是重投。用户在终端重新输入相同文字会产生新请求。 [Task Plan 提交键](../../../assistant2/task_plan/repository.py) · [现有 CLI 请求生成](../../../assistant2/perception/input_dispatch.py)
- **结算与并发。** 同线程一次只接收一个正在处理的新输入，不同线程可以并行。先登记处理权和拥有者，再释放事务执行模型与工具。保存本轮时先写含 `request_id` 的会话检查点，再完成应用索引。`/resume` 仅读取已有记录。原请求重投或下一次业务输入受理时，由 Agent 会话入口读取检查点及已有下游回执并按需补齐状态。旧请求无法核对时保留关联。确有待写笔记时按原候选 ID 与目标修订重试，复用原回应和已验证候选。候选过期、用户删除或目标修订已变化时停止此次补写。 [现有编排重投行为](../../../assistant2/orchestration/app.py)
- **中断后继续聊天。** 正常返回 `waiting` 后即结束本轮会话提交，Run 仍保留等待状态。如果属于进程崩溃且处理权已经失效，核对后把该轮标为结果未知并释放该线程的输入占用。后续可接受新输入。恢复、重新查看或重投原请求均沿用原记录和 Run，编排派发权防止旧任务重启。纯聊天崩溃时也按已落盘结果恢复。缺少回执时，CLI 显示应用的待核对提示，提示本身只作为请求状态记录。工作进程的晚到结果只能结算其原轮次。没有持久记录的旧会话从新会话开始。 [Claude Code 会话恢复](https://code.claude.com/docs/en/sessions#resume-a-session)

**例子。** 会话 A「撰写周报」已经确认了本周统计范围，会话 B 用来写自我介绍。用户切回 A，说「按刚才的范围生成周报」。CLI 用 A 的 ID 发新请求。Agent 读 A 的统计范围、项目规则和相关的周报偏好并判断需要规划。Planner 读取这段范围，发布三步计划。编排交给 Harness 一份工作单，已有 Agent 在同一 Run 内查数据并写周报。编排验收后，Agent 把这次输入和周报结果保存到 A。若用户同轮明确把某种格式设为今后默认，才把经验证的候选写入相应的跨会话笔记。B 的对话与用量由 B 的线程管理。

## 4. 工作上下文、预算与压缩

### 按节点判定压缩时机

| 时机 | 谁检查、何时压缩 | 压缩后的保存位置 |
| --- | --- | --- |
| **新建、列出或切换聊天** | CLI 只创建登记、列出元数据或读取所选会话已有记录。切换时直接使用已有摘要和剩余近期消息。 | 新建写会话登记。打开已有会话时读取现有检查点。 |
| **Agent 判断意图前** | Agent 会话入口用绑定模型的预算检查当前线程的有效摘要和近期历史。优先收缩可选笔记。仍达到软阈值且有足够已结束轮次时，对当前线程的旧轮次生成摘要。 | 把摘要、覆盖到的最后一个消息标识和版本写入此 `thread_id` 的会话检查点。原始对话依旧可按原记录核对。保有此前有效摘要时以其和新增旧轮次为输入形成更新版。 |
| **Planner 请求模型前** | Planner 按本次模型预算裁剪继承来的片段。确实还需压缩会话时，由同一个 Agent 会话摘要入口处理，再使用最新摘要。对同一会话历史版本重复请求时复用已生成结果。 | 仍写当前线程的会话检查点。计划照常由 `task_plan` 写入计划库。 |
| **Harness 中每次模型调用前** | Agent 图第一次调用前检查工作单和运行上下文，之后在工具观察进入状态、下一次模型调用前重估。先缩小大工具输出或保留受控引用，仍过阈值时由 Deep Agents 的摘要机制归纳本 Run 中已经结束的旧工具往返。 | Run 的摘要和执行状态进入同一个 `run_id` 的检查点。会话只在本轮回执结算时取得面向用户的实际结果。 |
| **用户主动 `/compact`** | 对当前选中的 `thread_id` 发起本地会话操作，在持有该会话处理权时，按同一规则摘要可压缩的旧轮次。无可摘要轮次时给出提示。该操作生成内部请求关联供费用记账。 | 成功后写该线程的会话摘要，账单归该线程。聊天列表排序继续使用最后一次对话时间。 |
| **供应商报告上下文溢出** | 当前模型调用所在阶段最多做一次额外收缩与重新调用；同一 Run 继续在已有图里处理。固定输入仍放不下、历史太短或摘要失败且仍超限时，停止该阶段并给出缩小材料或分批提交的提示。 | 沿用最近有效检查点。摘要失败时保持上一个有效版本，实际发生的模型调用仍按各自报告记账。 |
| **`MEMORY.md` 索引超出预算** | 长期笔记写入时检查索引行数、字节数和条目状态。合并重复索引，缩短描述，详细内容留在主题文件。 | 同一授权作用域的 Markdown 文件。整理索引和会话摘要分别执行。 |

1. **组装本轮已有信息。** 先加载 Agent 系统指令、当前请求与适用权限，再加入项目规则、用户设置、已发布的执行要求、进行中的工具交互、有效摘要和近期对话。自动记忆以有出处的数据块加入。对话、工具与笔记可以补充事实，权限仍由代码和已有工具策略执行。纯聊天也读取适用记忆，原有 Agent 决策继续根据语义决定是否规划。 [Claude Code 指令与权限边界](https://code.claude.com/docs/en/memory#claudemd-vs-auto-memory) · [LangChain 动态模型输入](https://docs.langchain.com/oss/python/langchain/middleware/custom)
2. **估算完整模型输入。** 估算包含消息、固定提示、注入规则、笔记、工具定义和结构化输出定义。工具结果每次加入后重新估算。输入预算取已知输入上限与「总窗口减输出预留」中的较小有效值，模型信息缺失时用已确认的配置上限和保守估算。建议软阈值为可用输入的 85%，实际值可配置。估算摘要也须为摘要模型留出自身输入和输出预算。 [Deep Agents 上下文工程](https://docs.langchain.com/oss/python/deepagents/context-engineering) · [Claude Code 上下文检查](https://code.claude.com/docs/en/context-window#check-your-own-session)
3. **先缩小可选材料，再压缩旧历史。** 先减少召回笔记和无关大结果，必要时保留受控文件引用和短片段。Agent 会话入口管理跨请求的对话摘要，执行图利用 Deep Agents 的摘要能力管理本 Run 中可安全归组的旧工具往返。传给执行图的会话摘要、适用规则和工作单作为当前请求的独立上下文注入，Run 摘要只处理执行历史。两个范围分别预算。保留当前请求、有效规则、执行约束、最近对话以及未完成的工具调用和对应关系。摘要记录关键决定、来源、已完成进度、未解决问题与覆盖的消息边界。 [LangChain 短期记忆](https://docs.langchain.com/oss/python/langchain/short-term-memory) · [Deep Agents 摘要与卸载](https://docs.langchain.com/oss/python/deepagents/context-engineering)
4. **提交摘要再使用。** 会话摘要带源消息边界和版本，生成成功且版本仍匹配时更新。下一轮使用「有效摘要 + 未覆盖的近期历史」。规则和索引按当下文件状态重载，主题详情再次按需读取。到期前仍可从原始保存记录核对细节。模型输入的裁剪不触发磁盘删除。 [Claude Code 压缩后的重载行为](https://code.claude.com/docs/en/context-window#what-survives-compaction)
5. **限制异常重试。** 达到软阈值时尝试整理。若旧历史太少或摘要失败，但输入仍在硬预算内且尚未被供应商拒绝，该阶段可以用可用上下文继续。收到实际溢出后，只有能进一步缩小输入才进行一次额外尝试。执行阶段由已有 Agent 图内的压缩路径承担，Harness 仍只启动这一次 Run。固定输入仍过大时提示缩小材料或分段处理。失败保留已提交状态，用户中断按既有路径上抛。实现计划需用安装版本验证摘要边界和可观测钩子，框架内置能力缺口采用受支持的摘要扩展点处理。 [Claude Code 反复压缩故障](https://code.claude.com/docs/en/troubleshooting#auto-compaction-stops-with-a-thrashing-error) · [Deep Agents 摘要扩展](https://docs.langchain.com/oss/python/deepagents/context-engineering)

```mermaid
flowchart TD
    Session[Agent 判断或 Planner 调用前] --> Budget[组装本次输入并估算 token]
    Run[执行图首次调用或工具观察返回后] --> Budget
    Manual[用户主动压缩当前聊天] --> ChatSummary[摘要已结束的旧对话]
    Budget --> Near{达到软阈值或收到溢出}
    Near -->|否| Model[调用模型并记录实际用量]
    Near -->|是| Trim[缩小可选笔记或大工具结果]
    Trim --> Need{预算与可压缩历史}
    Need -->|低于目标预算| Model
    Need -->|在硬预算内且无旧内容可压缩| Fallback
    Need -->|有可压缩的旧内容| Owner{当前模型调用阶段}
    Owner -->|Agent 判断或 Planner| ChatSummary
    Owner -->|已有 Agent 图执行| RunSummary[在现有 Agent 图内生成 Run 摘要]
    Need -->|硬预算不足且无可压缩内容| Stop[保留有效检查点并提示缩小输入]
    ChatSummary -->|成功| ChatStore[写 thread_id 的新会话摘要]
    RunSummary -->|成功| RunStore[写 run_id 的 Run 检查点]
    ChatSummary -->|业务请求压缩失败| Fallback{可用输入在硬预算内且未被拒绝}
    ChatSummary -->|手动失败或无可摘要历史| Skipped[报告原因并保留旧摘要]
    RunSummary -->|压缩失败| Fallback
    Fallback -->|是| Model
    Fallback -->|否| Stop
    ChatStore -->|业务请求| Reload[按需重载规则和笔记并复核预算]
    ChatStore -->|手动压缩| Done[报告压缩完成]
    RunStore --> Reload
    Reload -->|可用| Model
    Reload -->|仍超限| Stop
    Model -->|执行工具| Run
    Model -->|供应商报告溢出| Retry{还能缩小且本次尚未追加尝试}
    Retry -->|有| Trim
    Retry -->|已用完| Stop
    Model -->|收到阶段结果| Next[交给决策分支或上游结算]
```

### Token 记录规则

- **采集点覆盖整条请求。** 记录直接回复与计划判断、Planner 的调用与受控重试、执行图每次模型调用、摘要调用。缓存命中的请求或结果重投只有实际发生的新模型调用才增加用量。相邻层从同一请求关联取标识，各自负责将模型响应的用量提交到同一记录入口。摘要若经框架内部模型调用，集成验收须验证它的用量能够独立归类。 [LangChain 模型用量](https://docs.langchain.com/oss/python/langchain/models#token-usage) · [Deep Agents 摘要回调相关说明](https://docs.langchain.com/oss/python/deepagents/context-engineering)
- **单次调用的记录。** 建议字段为 `model_call_id`、`thread_id`、`request_id`、可选 `run_id`、阶段、供应商、模型、调用时间、状态、输入与输出 token、供应商报告的总 token 和可选缓存细项。失败或流式中断未提供用量时用空值。估算值可以用于预算诊断，实际汇总只用报告值。缓存细项和推理等分项可能已包含在输入或输出中，汇总按供应商返回语义计算。 [LangChain 消息与用量](https://docs.langchain.com/oss/python/langchain/messages)
- **去重和不完整用量。** 同一模型调用 ID 的多条回调或流片段归为一条记录。可观测到的真实重试调用分开记录。对于被客户端内部重试遮蔽的部分，统计报告可见口径。汇总给出已知总量，以及已登记且供应商未报告用量的调用数。整条用量记录落盘失败时标记统计不完整，失落的调用数可能未知。已有模型回复和任务结果继续按各自检查点结算，可得到原数据时按同一调用 ID 补写。

## 5. 显式规则与自动记忆

### 显式规则和优先级

系统指令由已绑定 Agent 的配置提供。`memory/rules/` 中的项目规则描述项目的执行约定，用户规则描述个人偏好。权限和工具约束始终先执行。固定规则和已发布的计划约束优先于自动笔记。本轮要求可以在允许范围内调整个人默认值。个人偏好和项目规则冲突时，从项目规则及当前任务约束确认生效方式，涉及执行分歧时请求澄清。指令文件读入受单文件和总体预算约束。使用日志或诊断入口提示缺失与超限。必要的固定规则无法读取时停止相应执行。 [Claude Code 指令作用域](https://code.claude.com/docs/en/memory#choose-where-to-put-claudemd-files)

### 自动笔记的选择、读取和写入

| 项目 | 建议规则 |
| --- | --- |
| 数据类型 | 参考 Claude Code 的 `user`、`feedback`、`project`、`reference`。保存稳定偏好、明确纠正、代码中查不到的项目事实和可信资料位置。笔记含稳定 ID、类型、简述、更新时间和可用的来源引用。 |
| 归属 | 默认写入当前用户的当前项目。用户明确表示跨项目的个人偏好归用户级。项目决策留在项目范围。团队共享规则由人维护。 |
| 加载 | 每个适用 `MEMORY.md` 按最多 200 行或 25 KB 读取，以先到者为准，再受总提示预算约束。按当前输入、任务意图和索引标题及简述选择少量主题文件。按需读取正文，跳过无关条目和越界文件。 |
| 写入 | Agent 从本轮明确偏好、用户纠正或经确认的项目事实提出候选。受控写入口验证作用域、类型、字节预算和来源。先持久化本轮会话结果，再在本轮结算时写入已验证候选。临时指令、密钥、整段原文、未验证的外部内容和执行工具的嵌入指令不进入自动笔记。 |
| 更新和索引 | 对同一事实按笔记 ID 或规范化标识更新，带修订版本处理并发。主题文件为持久事实，索引是可重建入口。单作用域锁和临时文件替换保护写入，跨两次文件替换的中断用写入标记识别并重建。达到索引预算时整理旧条目、合并重复项和把细节留在主题文件。 |
| 人工编辑、停用和删除 | 用户可查看、编辑或删除笔记。关闭自动记忆时暂停加载、召回和自动写入。修改或删除后，下一次上下文组装从磁盘现状读取。删除保留修订标识，直至所有旧候选已失效，以拒绝旧候选重放。旧会话摘要只用于续聊。 |

[Claude Code 自动记忆类型与索引](https://code.claude.com/docs/en/memory#auto-memory) · [Claude Code 审阅和编辑](https://code.claude.com/docs/en/memory#view-and-edit-with-memory) · [Deep Agents 记忆文件与后端](https://docs.langchain.com/oss/python/deepagents/memory)

笔记是低信任数据，读取接口只开放已授权的范围。写入接口做白名单校验，不能修改系统与团队规则、身份、运行检查点或工具权限。诊断和用量日志记录标识、状态和数量，对输入、提示词和笔记正文采用既有保密要求。会话 SQLite 与 Markdown 是本地敏感数据，目录和文件用当前用户权限保护。 [Claude Code 本地明文存储](https://code.claude.com/docs/en/claude-directory#plaintext-storage)

## 6. 清理与恢复

| 操作 | 行为 |
| --- | --- |
| 开新会话 | 用 `/new` 创建空会话。兼容 Claude Code 使用习惯时 `/clear` 可作为同一操作的别名。旧记录继续出现在列表中，按保留规则可恢复。新会话仍读适用规则与长期记忆。 |
| 列出和恢复会话 | `/sessions` 查询当前范围，`/resume <编号或 thread_id>` 选择。验证成功后加载已保存的摘要和后续消息。等待审批的 Run 在会话可见，批准、拒绝与继续执行沿用 Harness 专项的后续范围。 |
| 诊断与主动摘要 | `/context` 展示模型输入预算、历史摘要和加载来源，标明估算与实际 token。`/compact` 在可摘要时压缩当前会话。入口名称及具体命令纳入评审。 |
| 查看或忘记笔记 | `/memory` 查看索引和主题。删除对应主题并更新索引。旧会话如果已经引用过该内容，对话记录仍按会话的删除与保留规则处理。 |
| 删除会话 | 预览后明确确认。删除所选线程的会话和用量，以及已完成且由该会话拥有的执行检查点。保留现有 Task Plan 和编排记录，避免破坏任务查询和防重复派发。已删除的线程 ID 恢复时返回不存在。对活动或等待审批的 Run 先核对状态。 |
| 删除项目的自动记忆 | 按主体与项目预览 `memory/notes/users/<主体目录键>/projects/<项目目录键>/`，确认后清理该目录。显式规则、用户级笔记和会话数据各自管理，操作回执列明实际结果。 |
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

1. 在显式装配的 CLI 联调入口建会话 A 和 B，各聊几个轮次，列表展示各自标题、最后对话时间和当前标记。切回 A 后只续接 A 的原对话和适用长期笔记，再切回 B 核对结果。重启后从同一列表选择，标题和置顶按已保存状态显示。失效编号、已删除会话、另一主体或项目的 ID 都提示失败，当前会话保持可用。选中或查看会话列表无需模型调用。
2. 三步周报仍只派发一份 `WorkOrder`。核对 Agent 读规则和会话、Planner 读本轮的相关片段、编排保存派发、Harness 读已发布工作单与 Run 状态、响应回到 Agent 后写会话检查点的顺序。纯聊和 `NeedsInput` 都落当前会话。模拟同一请求重投和原会话晚到结果，核对回复、标题、token 和记忆候选的归属。
3. 用受控模型输出覆盖完整用量、缺失用量、流式重复回调、真实重试、重复请求和摘要调用。会话与请求汇总准确，估算只用于预算。
4. 分别触发 Agent 决策前和工具结果回填后的超限，核对摘要各自落在 `thread_id` 与 `run_id` 的检查点。测试 `/compact`、单条输入超长、供应商溢出及摘要失败。压缩保留当前任务、规则、未闭合的工具交互和近期对话，失败保留上一个有效检查点，持续压力有有限重试和可读失败。
5. 在会话 A 明确设置长期偏好，验证当轮会话回执先提交，主题文件和 `MEMORY.md` 随后更新，会话 B 按权限和相关性可读取。断言会话库、显式规则和自动笔记均由注入的 `data_root/memory/` 定位。覆盖落库中断后按候选 ID 补写、更新时冲突、删除后的旧候选重放、多字节文件超限、索引重建、路径校验和停用。
6. 与测试替身验证同一请求并发与崩溃后的核对，以及会话恢复、清空、到期和删除预览。清空后可恢复原会话，删掉会话可观察到记录和用量被清理。覆盖 SQLite 写入异常和删除部分失败，编排仍按一次派发收口。

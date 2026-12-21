# assistant2 CLI 交互问题修复计划

> 本计划供审阅。批准后使用 `superpowers:executing-plans` 逐项实施。每轮只执行用户点名的任务，先复现，再修复，最后汇报用例结果。

**目标** 修复真人操作时复现的命令误提交、待审批 Run 无法继续、自动记忆误报等问题。新增 `/help`、命令提示和 Tab 补全。

**架构** 感知层用同一份命令定义处理分流、帮助和补全。普通文本沿现有五层链路提交。会话服务负责历史、明确记忆和删除预览。编排持有审批回执，Harness 在已绑定 Agent 的原 Run 上继续执行。

**技术栈** Python、SQLite、LangChain、LangGraph、Deep Agents。推荐使用 `prompt_toolkit` 提供交互终端输入。非交互入口继续支持 stdin 重定向。

**规格** [四层记忆设计](../specs/2026-12-14-memory-design.md) · [默认 CLI 装配](2026-12-15-default-memory-cli.md) · [明文会话存储](2026-12-16-text-checkpoint-storage.md)

## 已复现的问题

| 顺序 | 现象 | 对应任务 |
| --- | --- | --- |
| 1 | `/help`、`/exit` 和未知斜杠命令进入聊天。列表上的编号缺少选择提示 | 1 |
| 2 | 需要输入半截命令时看到匹配项，并用 Tab 补全 | 2 |
| 3 | 无密钥时创建 `unknown` 请求，阻碍删除会话 | 3 |
| 4 | `/approve` 创建第二个待审批 Run。终端缺少具体待审批命令与原 Run 的处理入口 | 4 |
| 5 | 回复「已记住」，Markdown 没有生成，新会话也想不起偏好 | 5 |
| 6 | 一次粘贴三行，拆成三条请求 | 6 |
| 7 | 删除预览只有 ID，切换会话后确认仍以之前的会话为目标 | 7 |
| 8 | `/resume` 只预览最后一轮。系统 SQLite 的只读示例在 CLI 关闭后复现了打开失败 | 8 |
| 9 | 一次周报等待约 6 秒，中途看不到阶段状态 | 9 |
| 10 | 真人操作流程缺少自动化验收 | 10 |

## 待审阅的选择

| 决定 | 推荐方案 | 另一种做法及代价 |
| --- | --- | --- |
| 终端补全 | `prompt_toolkit` 提供候选菜单与 Tab，候选显示简介。普通对话用同一终端输入器。重定向输入沿用当前逐行协议 | 用标准库 `readline` 实现 Tab，依赖少。macOS 和其他平台的按键行为及多行编辑要单独处理 |
| 会话选择 | `/sessions` 底部显示 `/resume <编号>` 用法，补全列会话标题并填入稳定 ID。普通数字继续作为对话文本 | 列表后立即进入数字选择模式，操作少一步，但要定义退出选择的行为，并处理用户直接回复数字的意图 |
| 多行发送 | `/paste` 显式进入多行输入，`/send` 提交、`/cancel` 放弃。终端能识别粘贴边界时先把整块文字放进同一输入缓冲，用户回车发送 | 所有输入默认使用多行编辑，改单行发送按键。需要重新教用户发送方式 |
| 待审批处理 | `/pending` 查看原 Run 的工具与参数。`/approve <Run ID> <审批 ID>` 和 `/reject <Run ID> <审批 ID>` 处理当前审批批次。`/cancel <Run ID> <审批 ID>` 终止还在等待的批次 | 隐式批准当前唯一等待项，输入更短。多个待审批、切换会话、连续审批时更容易选错 |
| 自动记忆 | `/remember <user或project> <内容>` 自行保存，结果由应用确认。自然语言记忆候选继续验证归属和出处，展示结果取实际落盘状态 | 完全依靠模型提取记忆并回复，命令更少。显式记忆是否已保存仍受模型输出和候选校验影响 |
| 删除确认 | 预览显示标题和会话 ID，切换会话时取消上一次预览。`/delete cancel` 可手动放弃 | 保持切换后仍能确认原目标，适合后台整理多条会话，但需要用户记住当前锁定的是哪条 |

## 共用约束

- 正文与回执仍以 SQLite 明文保存。帮助、补全和只读查看属于本地操作，候选来源使用当前用户和项目下已有记录。
- 相邻层的任务交接继续使用 `IncomingRequest` 和 `OutgoingResponse`。同一个工作单的一次初始派发对应一个 Run，审批在该 Run 内续跑。
- 测试使用临时库和可观测替身。审批验收工具只写隔离标记，记录实际调用次数。
- 每个任务独立跑定向测试，全量测试通过后停止，等待下一项指令。
- 任务中的源码和测试文件路径以仓库的 `assistant2/` 为基准，仓库根目录的 `README.md` 单独更新。

## 任务 1 · 本地命令分流、帮助与会话选择提示

**文件** `assistant2/perception/cli/commands.py`、`perception/cli/session.py`、`perception/cli/conversations.py`、`tests/test_cli_session.py`、`tests/test_cli_conversations.py`、`tests/test_default_memory_cli.py`。

- [x] 新增 `test_help_exit_and_unknown_commands_are_local`。使用无密钥的真实入口验证 `/help` 和 `/help resume` 显示用法，`/exit` 和 `/quit` 返回状态 0，`/resum` 提示未知命令和建议。检查这些操作产生 0 个新会话、0 条请求和 0 次模型调用。
- [x] 定义 `CommandSpec` 与 `parse_command(text)` 作为命令名、别名、用法和参数提示的共同入口。命令形式按完整首词识别。`/resum` 走本地校验，`请查看 /Users/me/file`、`/Users/me/file` 和普通数字保持为对话内容。空行回到提示符。
- [x] 在交互终端启动时显示 `输入 /help 查看命令`。`/sessions` 底部说明选择命令，编号按最近一次展示的列表解析。对同一列表重新排序或切换时测试归属一致。
- [x] 验证 `uv run --locked python -m pytest tests/test_cli_session.py tests/test_cli_conversations.py tests/test_default_memory_cli.py -q`。

**验收结果** 定向测试 45 个通过。Python 3.12.16 和 3.15.2 的全量测试各通过 441 个。无密钥的伪终端验证启动提示、命令帮助、未知命令纠错、列表和退出，测试 SQLite 共 0 个会话、0 条请求和 0 次模型调用。

## 任务 2 · 命令提示和 Tab 补全

**文件** `assistant2/perception/cli/terminal.py`、`perception/cli/commands.py`、`perception/cli/session.py`、`perception/cli/conversations.py`、`pyproject.toml`、`uv.lock`、`tests/test_cli_completion.py`。

- [x] 写候选逻辑测试和 PTY 测试。键入 `/re` 显示 `/resume` 和 `/rename`，选择候选并按 Tab 只填入输入框。按 Enter 才执行。空参数和多候选时测试退格、取消和继续输入。
- [x] 真实 TTY 使用 `PromptSession` 和自定义 `Completer`。命令前缀自动显示匹配项及一句用途，Tab 补全或切换候选。第一批参数候选覆盖 `/help`、`/resume`、`/delete` 和 `/memory show|forget`。稳定 ID 和标题来自可访问会话，数字只使用最近一次 `/sessions` 已展示的编号。
- [x] 测试 Tab 前后数据库、派发和用量计数都保持原值。验证普通聊天文本、Ctrl+D、Ctrl+C、stdin 重定向与无密钥启动。按实测锁定依赖版本。 [prompt_toolkit 补全接口](https://python-prompt-toolkit.readthedocs.io/en/stable/pages/asking_for_input.html#auto-completion) · [终端组件测试方法](https://python-prompt-toolkit.readthedocs.io/en/stable/pages/advanced_topics/unit_testing.html)

**验收结果** Python 3.12.16 和 3.15.2 各通过 49 个定向测试和 445 个全量测试。无密钥的伪终端验证 Tab 补全会话 ID 和命令、Esc 恢复前缀、Enter 执行，以及 Ctrl+D 正常退出和 Ctrl+C 返回 130。Tab 前后会话库内容一致，请求、模型用量均为 0，计划与编排数据库未创建。锁定 `prompt-toolkit==3.0.52`。

## 任务 3 · 收口派发前的失败请求

**文件** `assistant2/agents/model_config.py`、`agents/definitions/__init__.py`、`agents/definitions/builder.py`、`memory/runtime.py`、`memory/turns.py`、`perception/cli/session.py`、`tests/test_memory_turns.py`、`tests/test_default_memory_cli.py`、`tests/test_memory_integration.py`、`tests/test_agent_memory.py`、`tests/test_model_config.py`。

- [x] 复现真实入口缺密钥后收到普通消息，原文保存，`/sessions` 能显示，该会话可以正常预览删除。另用已派发后中断的替身验证请求继续待核对，重启后复用原回执。
- [x] 让模型配置层返回可识别的初始化错误。会话层记录失败发生的阶段。可证明没有进入派发的失败保存原文和可展示失败原因，并释放处理权。已有派发或无法确认副作用时，保留待核对，并按原请求及计划版本读取已有回执。
- [x] 在现有轮次状态约束内以终态回执保存失败，保持请求去重。复测 SQLite 提交失败、缺密钥、关闭终端、迟到回执及清理资格。验收期间使用隔离数据根。

**验收结果** Python 3.12.16 和 3.15.2 各通过 113 个定向测试和 452 个全量测试。以隔离数据根运行 `uv run main.py`，缺密钥时原文连同空格保存为失败轮次。重启后能在会话中显示失败阶段和原因，删除预览显示 0 个待清理检查点。会话目录更新失败后可按已保存的失败原因补结算。派发后的中断保留待核对，重投复用已落盘的原版回执，工作单和工具各执行一次。

## 任务 4 · 完成 Shell Run 审批

**文件** `assistant2/perception/cli/conversations.py`、`perception/cli/commands.py`、`perception/inputs.py`、`common/contracts.py`、`common/checkpoint_json.py`、`memory/runtime.py`、`memory/approvals.py`、`memory/execution.py`、`memory/turns.py`、`harness/app.py`、`harness/context.py`、`harness/results.py`、`orchestration/app.py`、`orchestration/approvals.py`、`orchestration/checkpoints.py`、`tests/test_orchestration_entry.py`、`tests/test_memory_integration.py`。

- [x] 以真实图和隔离工具复现待审批后重启。`/pending` 显示会话内原 Run、审批 ID、待执行工具和完整可审阅参数。同一批有多条命令时逐条展示。通过会话与请求绑定查找检查点，核对项目、用户和已绑定的 Agent 版本。
- [x] 按原计划和 WorkOrder 取得原执行图。Harness 按已有 `execution:<run_id>` 和审批 ID 恢复，使用 LangGraph `Command(resume=...)` 传入原序批次的批准或拒绝结果。将运行上下文拆出恢复所需的稳定关联和预算，初次执行才组装初始消息。 [LangChain 人在回路与恢复](https://docs.langchain.com/oss/python/langchain/human-in-the-loop)
- [x] 在现有编排派发记录上保存审批批次的持久处理权和更新后的回执。并发确认、过期审批 ID、重复确认或终端重启只允许同一批成功消费一次。恢复中断后先核对已落盘的 Run 状态；副作用结果待核对时禁止自动重复执行。
- [x] 批准后继续原 Run，拒绝将决定传回原图，取消停在审批点的批次由编排记为终态。终态回填原 `turns` 记录，CLI 显示原 Run 的结果。后续如果出现新的审批批次，显示新审批 ID 并独立等待。
- [x] 验证批准录得一次工具副作用、拒绝和取消为零、全程只用一个原 WorkOrder。有两个待审批 Run 时，审批其中一个保持另一个等待。执行模式或 Agent 版本不匹配时保留暂停状态并显示原因。

**验收结果** Python 3.12.16 和 3.15.2 各通过 92 个定向测试和 461 个全量测试。两个独立 CLI 进程验证首次暂停、重启续跑和原 Run 回执。审批使用真实 Agent 图与隔离的 Shell 工具替身。批准时每条工具调用记录一次，拒绝和取消的调用次数均为零。并发审批只取得一次处理权，终态批次拒绝再次确认。回执提交中断时从已落盘图状态恢复，图状态未能确认时保留待核对。

## 任务 5 · 让记忆确认与实际落盘一致

**文件** `assistant2/agents/decision.py`、`memory/notes.py`、`memory/runtime.py`、`memory/turns.py`、`perception/cli/conversations.py`、`tests/test_memory_notes.py`、`tests/test_agent_memory.py`、`tests/test_memory_integration.py`。

- [x] 复现模型回应「已记住」但没有有效候选的场景。覆盖候选缺失、校验拒绝、文件写失败、重复保存和成功保存。用户可见存储回执要求与 Markdown 结果一致。
- [x] 让结构化决定携带记忆意图，由应用显示已保存、未保存或待补写状态。已保存需有持久化结果与可查看的笔记 ID。使用当前轮的笔记处理结果记录状态，回执重投能再次确认，重复结算复用原笔记。
- [x] 新增本地 `/remember <user|project> <内容>`。明确的用户命令提供文本和作用域，沿用 Markdown 写入、敏感内容校验、并发保护与索引更新。模型候选的证据约束继续用于自动记忆。
- [x] 在新建会话里通过 `/memory show <作用域> <ID>` 读到原内容，再用替身或真实模型验证相关主题可被召回。测试项目作用域隔离与跨项目用户偏好。

## 任务 6 · 多行输入与整块粘贴

**文件** `assistant2/perception/cli/terminal.py`、`perception/cli/commands.py`、`perception/cli/session.py`、`tests/test_cli_completion.py`、`tests/test_default_memory_cli.py`。

- [x] 用 PTY 发送带终端粘贴边界的三行周报素材。检查缓冲内容、换行、中文与回车提交时机。模拟缺少粘贴边界的终端和重定向 stdin。
- [x] 推荐方案在能识别粘贴边界时将整块文本放进输入缓冲。提供 `/paste`、`/send`、`/cancel` 控制明确多行模式，显示如何发送和取消。多行缓冲确认后直接作为一条正文提交，内部文本保持原样。默认单行 Enter 行为沿用原入口。 [prompt_toolkit 多行输入](https://python-prompt-toolkit.readthedocs.io/en/stable/pages/asking_for_input.html#multiline-input)
- [x] 确认三行材料只生成一个 `request_id` 和一条 `turns` 明文，取消留下零条请求。正文里的 `/resume` 样式文本作为材料内容保存。

## 任务 7 · 明确删除预览和目标

**文件** `assistant2/perception/cli/conversations.py`、`memory/maintenance.py`、`tests/test_cli_conversations.py`、`tests/test_memory_maintenance.py`。

- [x] 模拟预览删除 A、切换到 B、输入 `/delete confirm`。推荐方案下两个会话继续存在。预览显示可核对的标题和 ID，`/delete cancel` 取消本次确认。
- [x] 将当前预览与会话操作状态绑定。确认时重新检查目标归属和修订版本。原子清理继续覆盖会话、轮次、用量和有权清理的执行检查点。待审批、处理中的 Run 保留可恢复状态。
- [x] 验证会话切换、改名、并发结算、预览过期和 SQLite 写入失败。只用一次性测试会话验证真实删除。

## 任务 8 · 查看逐轮历史及本地 SQLite

**文件** `assistant2/perception/cli/conversations.py`、`memory/turns.py`、`tests/test_cli_conversations.py`、`tests/test_default_memory_cli.py`、`README.md`。

- [x] 新增本地 `/history [轮数]`，推荐默认 10、上限 50。按会话内时间顺序显示多行用户原文、回复或补充问题。会话归属校验和恢复命令一致。
- [x] 回归空会话、不同线程互不混入、已压缩轮次仍可查看、Unicode 长文和无密钥使用。历史查看维持 0 次模型调用。
- [x] 用本机 SQLite 核对 CLI 活动中及正常退出后的只读查询路径。文档记录实测命令；静态或已关闭数据库的查询示例注明打开条件，避免对仍有活动写入的库使用 immutable 视图。 [SQLite WAL 只读打开条件](https://www.sqlite.org/wal.html#read_only_databases)

## 任务 9 · 周报执行的阶段提示

**文件** `assistant2/memory/runtime.py`、`orchestration/app.py`、`perception/app.py`、`perception/cli/session.py`、`tests/test_default_memory_cli.py`。

- [x] 让隔离替身在规划和执行阶段分别阻塞，验证 TTY 在回执之前收到 `正在生成计划…` 和 `正在执行计划…`。显示信号只由实际阶段开始触发。纯聊天仍直接显示回复。
- [x] 通过装配时注入的进度回调输出终端状态，维持现有 `IncomingRequest` / `OutgoingResponse` 及 stdout 重定向协议。错误或审批等待时结束当前提示，最终回执照常输出。
- [x] 回归三步周报只有一份 WorkOrder、一次初始 Harness 派发。已有回执重投直接显示保存的结果。

## 任务 10 · 真人操作验收

**文件** `assistant2/tests/test_default_memory_cli.py`、`assistant2/tests/test_memory_integration.py`、`README.md`。

- [x] 用 PTY 模拟 `/help`、键入 `/res` 并按 Tab、编号选择、三行粘贴、关掉并恢复聊天、`/remember`、`/history`、切换后的删除确认、`/pending` 后批准或拒绝。检查实际显示、数据库行数和模型调用数。
- [x] 跑 Python 3.12 和本机解释器的定向、全量测试。对比会话库与编排库的完整性、外键，以及 JSON TEXT 检查点。真实模型与真实入口的验收使用临时库和合成材料。
- [x] 更新启动帮助、终端按键、命令清单、审批流程和终端示例。汇报通过数及仍存在的偏差。

**验收结果** Python 3.12.16 和 3.15.2 各通过 121 个定向测试、471 个全量测试。伪终端验证 Tab 补全、按编号续聊、三行粘贴只写一轮、显式记忆、逐轮历史、切换取消删除确认，以及跨进程审批。会话库和编排库的完整性、外键和 JSON TEXT 检查均通过。本机 `sqlite3 -readonly` 在 CLI 运行期间和退出后返回一致的结果。真实模型使用合成资料和临时库从 `uv run main.py` 验证 A→B→A 续聊，三步周报完成且编排库仅有一条派发记录。Shell 审批使用真实 Agent 图和受控工具替身。

## 任务 11 · 把 confirm 模式的 Shell 能力交给规划层

- [x] 将默认 CLI 的 `SHELL_ACCESS=confirm` 映射为规划范围中的 `execute` 能力。提示规划模型给需要执行 Shell 的节点声明该能力，后续 Agent 发起调用后再进入人工审批。
- [x] 编排把已发布计划的能力要求保存在原 WorkOrder。验收 confirm 能规划已授权的 Shell 节点，off 仍拒绝未授权能力，普通对话和无 Shell 的计划继续走现有链路。

**定向验收** Python 3.15.2 通过 19 个规划和编排测试。

## 任务 12 · 根据审批与工具回执显示真实状态

- [x] Harness 依据 LangGraph interrupt、LangChain 拒绝通知元数据及 Deep Agents 的 `execute` 工具回执判断等待、拒绝、未执行和退出码。要求 Shell 的工作单缺少调用时返回未执行。回执缺失或非零退出码显示失败。
- [x] 编排和会话库保留这些状态。CLI 和历史区分「等待处理」「Shell 审批已拒绝」「Shell 未执行」「执行失败」和有实际回执的「执行完成」。重启核对仍使用原 Run，审批拦截和去重照常。
- [x] 跑定向与全量测试。用真实 `uv run main.py`、临时库和合成命令复测批准、拒绝、未执行，核对副作用和终端输出。

**真实入口验收** 普通 Shell 请求在 `confirm` 模式下发布的计划包含 `execute`。两个 CLI 进程显示了相同的 Run ID 和审批 ID。批准命令实际写入一行，重复批准没有新增内容。拒绝和未发起调用的场景均没有生成目标文件。三个原轮次分别保存 `completed`、`rejected` 和 `not_executed`。

**回归测试** Python 3.12.16 和 3.15.2 各通过 107 个定向测试、481 个全量测试。

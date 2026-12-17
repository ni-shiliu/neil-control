# Claude Code 记忆详解

以本地 Claude Code CLI 为主，覆盖记忆的作用域、读取与写入、压缩、清理和异常恢复。云端会话的删除入口单列。官方文档核对日期为 2026 年 12 月 14 日。与 LangChain 和 Deep Agents 的对照见[官方记忆方案总览](memory-reference.md)。

## 1. 记忆如何分级

官方分别规定了指令文件的 **4 种作用域**、Auto Memory 的 **4 种笔记类型**、子 Agent 持久记忆的 **3 种作用域**。下图用数据生命周期串起这些机制，标出每种数据保存多久、什么时候进入模型上下文。 [指令作用域](https://code.claude.com/docs/en/memory#choose-where-to-put-claudemd-files) · [Auto Memory](https://code.claude.com/docs/en/memory#auto-memory) · [子 Agent 持久记忆](https://code.claude.com/docs/en/sub-agents#enable-persistent-memory)

![Claude Code 启动时加载指令与自动记忆索引，运行中按需读取主题笔记、写会话记录；子 Agent 有自己的上下文和可选的持久记忆。](assets/claude-code-memory-scopes.svg)

| 数据 | 作用范围 | 默认存储 | 什么时候进入上下文 |
| --- | --- | --- | --- |
| 当前工作上下文 | 当前窗口 | 随模型调用组装。会话记录保存模型请求及交互 | 启动加载固定内容，随后加入消息、工具结果和命中的规则 |
| 会话记录 | 工作目录和 `session-id` | `~/.claude/projects/<编码后的工作目录>/<session-id>.jsonl` | 原会话继续或恢复时使用。经历压缩的会话从最后一次压缩后的有效历史继续 |
| 显式指令 | 组织、用户、项目、项目内个人 | 各作用域的 `CLAUDE.md` 或 `CLAUDE.local.md`，可拆成规则文件 | 启动加载全局生效的规则，按目录或路径匹配的规则按需加载 |
| Auto Memory | 默认按 Git 仓库，非 Git 项目按项目根目录 | `~/.claude/projects/<仓库或项目标识>/memory/` | 启用时启动加载 `MEMORY.md` 的有效前缀，具体笔记按需读取 |
| 子 Agent 持久记忆 | 按 Agent 名称及 `user`、`project`、`local` 其中一个作用域 | 用户配置目录或仓库内的 Agent 专属 Markdown 目录 | 子 Agent 启动时读取自己的 `MEMORY.md` 有效前缀 |

[上下文组成](https://code.claude.com/docs/en/context-window) · [会话位置与格式](https://code.claude.com/docs/en/sessions#where-transcripts-are-stored) · [会话恢复范围](https://code.claude.com/docs/en/sessions#what-a-resumed-session-restores) · [记忆存储位置](https://code.claude.com/docs/en/memory#storage-location)

## 2. 显式指令的四种作用域

| 作用域 | 文件位置 | 典型内容与共享范围 |
| --- | --- | --- |
| 组织托管 | macOS `/Library/Application Support/ClaudeCode/CLAUDE.md`<br>Linux / WSL `/etc/claude-code/CLAUDE.md`<br>Windows `C:\Program Files\ClaudeCode\CLAUDE.md` | 由组织维护，适用于受管用户 |
| 用户 | `~/.claude/CLAUDE.md`，可拆到 `~/.claude/rules/` | 个人跨项目偏好 |
| 项目 | `./CLAUDE.md` 或 `./.claude/CLAUDE.md`，可拆到 `./.claude/rules/` | 构建、测试、代码约定，可通过 Git 共享 |
| 项目内个人 | `./CLAUDE.local.md` | 某个工作副本里的个人配置，官方建议加入 `.gitignore` |

[四种作用域与存放位置](https://code.claude.com/docs/en/memory#choose-where-to-put-claudemd-files) · [用户与项目规则](https://code.claude.com/docs/en/memory)

- **启动与按需加载。** 从上级目录到当前目录拼接指令，同一目录的 `CLAUDE.local.md` 排在 `CLAUDE.md` 之后。更深的目录在首次读写该处文件时才触发。`.claude/rules/` 中无 `paths` 的根级规则在启动时加载，有 `paths` 的规则匹配文件时加载。多个文件可以同时生效，冲突时模型可能选择其中任意一条。 [文件加载顺序](https://code.claude.com/docs/en/memory#how-claudemd-files-load) · [路径限定规则](https://code.claude.com/docs/en/memory#path-specific-rules) · [指令冲突排查](https://code.claude.com/docs/en/memory#claude-isnt-following-my-claudemd)
- **引用与超限。** `@path` 随引用它的文件加载，相对路径基于引用文件，递归最多 4 跳。项目文件首次引用工作目录外的内容时，交互式终端会征求批准。官方建议 `CLAUDE.md` 控制在 200 行以内，超过 4 MiB 的文件会被跳过。新版本对按需加载的文件有更小的字符上限，超限时只注入开头并提示读取剩余部分。 [引用规则](https://code.claude.com/docs/en/memory#import-additional-files) · [启动文件超限](https://code.claude.com/docs/en/memory#my-claudemd-is-too-large) · [按需加载上限](https://code.claude.com/docs/en/memory#claude-ignores-the-end-of-my-subdirectory-claudemd)
- **约束执行。** 指令和自动记忆都进入模型上下文。需要阻止某个工具动作时，用权限规则或 `PreToolUse` 钩子执行约束。 [指令与 Auto Memory 的行为](https://code.claude.com/docs/en/memory#claudemd-vs-auto-memory) · [权限规则](https://code.claude.com/docs/en/permissions) · [PreToolUse](https://code.claude.com/docs/en/hooks#pretooluse)

## 3. Auto Memory 与子 Agent 的读写

### 3.1 四种笔记类型

| `type` | 记录内容 | 示例 |
| --- | --- | --- |
| `user` | 用户角色、知识背景、工作偏好 | 周报默认用中文 |
| `feedback` | 用户纠正过的做法，或明确认可的方法 | 数据缺失时先标注，避免按经验补齐 |
| `project` | 代码或 Git 历史无法推出的进度、期限与决定 | 试点项目的对外发布时间改到周五 |
| `reference` | 到哪里查项目之外的信息 | 周报统计口径维护在某个看板 |

四类笔记通过 Markdown frontmatter 的 `type` 字段区分，共用同一仓库的记忆目录。Claude 依据未来会话是否用得上来选择记录。已写入 `CLAUDE.md` 的内容，以及可从代码和 Git 得出的信息，官方指南将其排除在自动笔记之外。 [笔记类型与写入判断](https://code.claude.com/docs/en/memory#auto-memory)

### 3.2 存储、加载与整理

1. **定位目录。** 同一 Git 仓库的子目录和 worktree 默认共用 Auto Memory。会话记录则按启动的工作目录分组。`autoMemoryDirectory` 可以指定绝对路径或以 `~/` 开头的路径，项目设置指定的位置受工作区信任和读取权限约束。默认目录随 `CLAUDE_CONFIG_DIR` 迁移。 [Auto Memory 寻址](https://code.claude.com/docs/en/memory#storage-location) · [会话目录寻址](https://code.claude.com/docs/en/sessions#where-transcripts-are-stored)
2. **先加载索引。** `MEMORY.md` 启动时最多读前 **200 行或 25 KB**，先到哪个限制就截到哪里。索引保留短条目和主题文件链接，Claude 遇到相关问题时用文件工具打开详情。 [索引与按需读取](https://code.claude.com/docs/en/memory#how-it-works)
3. **会话中写入。** Claude 可以新增、修正或删除 Markdown 笔记。它写入带 YAML frontmatter 的笔记时，Claude Code 记录 `modified` 时间。用户通过 `/memory` 查看加载的文件、打开目录、编辑笔记或切换功能。 [写入与修改时间](https://code.claude.com/docs/en/memory#how-it-works) · [查看与编辑](https://code.claude.com/docs/en/memory#view-and-edit-with-memory)
4. **超过预算时整理索引。** 索引接近上限时，工具提示 Claude 缩短条目、把细节移到主题文件、合并或移除过时条目。写入超限时文件仍然落盘，工具会返回提示，下一次只加载限额以内的部分。笔记文件单独保留，整理索引和摘要历史是两条链路。 [索引超限行为](https://code.claude.com/docs/en/memory#how-it-works)
5. **开关控制后续加载与自动写入。** 本地会话默认开启。可用 `/memory`、`autoMemoryEnabled` 或 `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` 关闭。当前版本的后台会话及由另一个 Claude Code 进程在工具中启动的会话，无法通过本会话的切换界面重新打开。已有笔记可继续在磁盘上审阅。 [开关和运行环境限制](https://code.claude.com/docs/en/memory#enable-or-disable-auto-memory)

### 3.3 子 Agent 记忆

子 Agent 在独立上下文中工作。其定义里的 `memory` 可指定下列一个作用域，目录以 Agent 名称区分。 [子 Agent 上下文](https://code.claude.com/docs/en/how-claude-code-works#manage-context-with-skills-and-subagents) · [子 Agent 记忆配置](https://code.claude.com/docs/en/sub-agents#enable-persistent-memory)

| `memory` | 默认位置 | 共享范围 |
| --- | --- | --- |
| `user` | `~/.claude/agent-memory/<agent-name>/` | 同一 Agent 跨项目 |
| `project` | `.claude/agent-memory/<agent-name>/` | 本项目，可通过 Git 共享 |
| `local` | `.claude/agent-memory-local/<agent-name>/` | 本项目的本地副本，个人维护 |

启用后，Claude Code 把这个目录的读写说明及 `MEMORY.md` 的前 200 行或 25 KB 加入子 Agent 的系统提示，并为其提供 `Read`、`Write` 和 `Edit`。可以用 `disallowedTools` 移除相应工具。关闭 Auto Memory 后，子 Agent 定义中的 `memory` 也失效。 [子 Agent 加载与工具权限](https://code.claude.com/docs/en/sub-agents#enable-persistent-memory)

## 4. 会话压缩、索引预算和磁盘裁剪

![会话接近预算或收到 compact 指令时生成摘要，再重载指令和记忆。异常分支处理窗口反复填满，清空当前会话可以恢复旧记录，项目删除会清理磁盘状态。](assets/claude-code-memory-lifecycle.svg)

### 4.1 触发会话压缩

| 触发方式 | 行为 |
| --- | --- |
| 达到自动阈值 | 用摘要缩小有效会话历史。阈值随模型、窗口和配置变化。官方给出的示例是部分原生 1M 窗口模型默认在约 400K token 时压缩。`/autocompact` 查看或调整阈值。 |
| 长会话空闲 | 符合条件的交互会话默认会在空闲约一小时后压缩。默认大小门槛 200K token，还要求相应客户端、自动压缩开启和一小时的提示缓存。可用 `idleCompaction` 控制。 |
| `/compact [instructions]` | 立即摘要。可提供本次保留重点，也可在 `CLAUDE.md` 写 `Compact Instructions`。 |
| `/rewind` 的摘要选项 | 可以从选中的消息往后摘要，也可以把此前的消息压成摘要并保留后续消息。 |

[阈值与覆盖设置](https://code.claude.com/docs/en/model-config#set-the-auto-compact-window) · [默认阈值](https://code.claude.com/docs/en/model-config#default-auto-compact-thresholds) · [空闲压缩条件](https://code.claude.com/docs/en/settings-reference#idlecompaction) · [摘要指令](https://code.claude.com/docs/en/how-claude-code-works#when-context-fills-up) · [部分摘要](https://code.claude.com/docs/en/checkpointing)

### 4.2 压缩后模型还能看到什么

| 原有内容 | 压缩后的处理 |
| --- | --- |
| 早期消息、工具结果和先前钩子注入的内容 | 由摘要承接。只在旧对话里说过的约束、参数或技术细节可能丢失。 |
| 系统提示、输出样式、项目根指令、无路径限制的规则、Auto Memory | 系统提示和输出样式继续生效，文件类内容按相应规则从磁盘重载。 |
| 嵌套 `CLAUDE.md`、`paths` 规则和主题笔记 | 后续再次命中目录、匹配路径或需要笔记详情时加载。 |
| 最近读写的文件、技能与计划 | 最多带回 5 个最近修改的相关文件，可能只带路径。计划模式的计划从磁盘重载。已调用技能正文按单项与总量预算重新加入，先淘汰较早的技能。 |
| 后台工作 | 在同一个运行进程里，后台命令和子 Agent 继续运行，压缩后注入仍在运行的提示。进程已退出时，恢复会话会标出随进程结束的后台任务。 |

[压缩后保留清单](https://code.claude.com/docs/en/context-window#what-survives-compaction) · [压缩后规则看似丢失](https://code.claude.com/docs/en/memory#instructions-seem-lost-after-compact) · [进程退出后的恢复](https://code.claude.com/docs/en/sessions#what-a-resumed-session-restores)

**可观测入口。** `/context` 看各类内容占用，`/context all` 在全屏模式下按文件细查。`PreCompact` 和 `PostCompact` 钩子可观察自动或手动压缩，匹配 `compact` 的 `SessionStart` 钩子可把输出加入压缩后的上下文。 [上下文诊断](https://code.claude.com/docs/en/context-window#check-your-own-session) · [压缩前钩子](https://code.claude.com/docs/en/hooks#precompact) · [压缩后钩子](https://code.claude.com/docs/en/hooks#postcompact) · [压缩后上下文](https://code.claude.com/docs/en/context-window#what-survives-compaction)

**磁盘裁剪单独控制。** 官方为长时间运行的 `claude -p` 或 Agent SDK 会话提供 `CLAUDE_CODE_TRANSCRIPT_LOCAL_GC=1`。开启后，压缩完成且 JSONL 超过 5 MB 时，可以移除该次压缩之前的历史。在 v2.1.296 起，预估文件缩小不足 10% 会跳过裁剪。续接仍使用最近一次摘要及其后的有效历史。 [会话记录裁剪开关](https://code.claude.com/docs/en/env-vars) · [压缩过的会话如何续接](https://code.claude.com/docs/en/sessions#what-a-resumed-session-restores)

## 5. 清空、回滚、恢复与删除

| 要处理的范围 | 操作 | 实际结果 |
| --- | --- | --- |
| 换一个主题，清空当前对话窗口 | `/clear` | 开新会话。正常持久化下，旧会话仍可 `/resume`。新会话照常加载项目指令和已启用的自动记忆。 [会话上下文操作](https://code.claude.com/docs/en/sessions#manage-context-within-a-session) |
| 对话太长，当前任务还要继续 | `/compact` | 同一个会话 ID 继续，以摘要承接较早对话。 [上下文缩减](https://code.claude.com/docs/en/context-window#when-your-context-fills-up) |
| 从旧会话继续或开分支 | `claude --continue`、`claude --resume <id>`、`--fork-session` | 可续接当前目录最近会话或按 ID 恢复。分支用新 ID 接续原有历史，原会话保留。 [会话续接](https://code.claude.com/docs/en/sessions#resume-a-session) · [会话分支](https://code.claude.com/docs/en/sessions#branch-a-session) |
| 撤回某次对话或文件编辑 | `/rewind` 或双按 `Esc` | 选择仅恢复对话、仅恢复代码或两者一起。代码恢复依赖文件编辑快照，Shell 写入、远程数据库或 API 操作、软硬链接等超出恢复范围，子 Agent 的部分修改也可能未被父会话记录。 [检查点与恢复范围](https://code.claude.com/docs/en/checkpointing) |
| 忘记某条跨会话笔记 | `/memory` 打开目录，编辑或删除主题文件并更新索引 | 后续加载以磁盘为准。若本轮已经读进了旧笔记，可在编辑完成后用 `/clear` 让新会话从当前文件开始。 [记忆审阅与编辑](https://code.claude.com/docs/en/memory#audit-and-edit-your-memory) · [清空当前对话](https://code.claude.com/docs/en/sessions#manage-context-within-a-session) |
| 删除项目的本地 Claude 状态 | `claude purge <项目路径> --dry-run` 预览，再用 `claude purge <项目路径>` 确认 | 删除计划中匹配的会话、自动记忆、检查点等会话附属文件、输入历史行及项目配置条目。临时目录的会话草稿和附件另有生命周期。按预览核对自定义记忆位置，旧配置备份可能仍含项目条目。 [项目清理与预览示例](https://code.claude.com/docs/en/claude-directory#clear-local-data) |
| 删除云端会话 | Claude Code 云端会话菜单的 **Delete** | 确认后永久删除云端会话及其数据。**Archive** 用于从边栏移走会话，之后仍可查找和取消归档。 [云端归档](https://code.claude.com/docs/en/claude-code-on-the-web#archive-sessions) · [云端删除](https://code.claude.com/docs/en/claude-code-on-the-web#delete-sessions) |

### 5.1 自动保留与停止写盘

- **会话到期。** `cleanupPeriodDays` 默认 **30 天**，最小为 **1 天**，设为 `0` 会提示校验错误。到期清理涉及会话记录、子 Agent 记录、大工具结果和文件快照等。项目 Auto Memory 的笔记文件单独保留，长期为空的目录可以被清理。v2.1.228 以前，`memory/` 子目录中的旧文件可能和会话数据一起被扫掉。近期 Claude Desktop 和 Cowork 会话另有默认保留规则，可用 `desktopSessionCleanupPeriodDays` 设置期限，托管策略等条件可以覆盖。 [本地到期清理规则与版本差异](https://code.claude.com/docs/en/claude-directory#cleaned-up-automatically)
- **会话附属文件。** `~/.claude/projects/<项目标识>/<session-id>/` 下的 `tool-results/` 保存部分大工具结果，`subagents/` 保存子 Agent 的会话记录。`~/.claude/file-history/<session-id>/` 保存编辑前的快照，保留最近 100 个检查点所需的版本和每个文件的首份快照。 [会话附属数据路径](https://code.claude.com/docs/en/claude-directory#cleaned-up-automatically)
- **输入历史与明文。** `~/.claude/history.jsonl` 用于命令行提示词回查，按独立规则保留。会话记录和输入历史本地以明文保存，文件读取和工具输出中出现的内容也可能写入 JSONL。 [长期保留文件](https://code.claude.com/docs/en/claude-directory#kept-until-you-delete-them) · [本地明文存储](https://code.claude.com/docs/en/claude-directory#plaintext-storage)
- **从本次运行开始停止写盘。** `CLAUDE_CODE_SKIP_PROMPT_HISTORY=1` 可关闭会话记录和输入历史写入。非交互调用也可以用 `claude -p --no-session-persistence` 关闭本次会话记录。已经落盘的数据按保留或删除规则处理。 [会话存储设置](https://code.claude.com/docs/en/sessions#where-transcripts-are-stored) · [停止写入的范围](https://code.claude.com/docs/en/claude-directory#plaintext-storage)

## 6. 异常定位与恢复

| 现象 | 机制 | 排查和恢复 |
| --- | --- | --- |
| `/compact` 提示消息不足 | 一条大粘贴也可能填满窗口，但可摘要的轮次太少 | 缩小单次输入。需要时 `/clear` 开新会话，分批送入内容。 [消息不足](https://code.claude.com/docs/en/troubleshooting#high-cpu-or-memory-usage) |
| 自动压缩反复触发并报 thrashing | 压缩成功后，大文件或工具结果连续填满窗口，Claude Code 停止重试 | 按行或函数读取，用带重点的 `/compact`，或把大材料交给子 Agent。换任务时可 `/clear`。新会话仍报错时用 `/context` 分辨是本轮消息过大，还是启动时固定内容占用过高。 [压缩重试停止](https://code.claude.com/docs/en/troubleshooting#auto-compaction-stops-with-a-thrashing-error) |
| 压缩后规则或偏好似乎消失 | 旧对话仅保留摘要，按需规则尚未重新触发，或索引条目落在加载边界以外 | 用 `/context` 和 `/memory` 核对加载文件。重新访问匹配路径，检查索引是否超限，再确认长期要求是否已经写入应加载的文件。 [压缩后规则](https://code.claude.com/docs/en/memory#instructions-seem-lost-after-compact) · [索引边界](https://code.claude.com/docs/en/memory#how-it-works) |
| 旧会话找不到，自动记忆还在 | 会话按工作目录分组，自动记忆默认按仓库分组。到期、停写、换机器或 ID 重复也会影响续接 | 在 `/resume` 按 `Ctrl+A` 扩大到本机所有项目，或按 ID、JSONL 绝对路径恢复。非交互和 SDK 会话须核对原运行返回的 `session_id`。 [会话续接](https://code.claude.com/docs/en/sessions#resume-a-session) · [会话 ID 查找失败](https://code.claude.com/docs/en/errors#no-conversation-found-with-the-session-id) |
| 崩溃或重启后缺少最近几条消息 | 记录随会话写入。磁盘满、超配额、只读或权限错误会导致写入失败 | 修复磁盘或权限问题，从已保存内容续接。写入提示在下一次成功写入后消失，报错期间的消息仍可能缺失。 [会话写入失败](https://code.claude.com/docs/en/errors#transcript-writes-are-failing) |
| 会话记录被搁置，选择器里没有条目 | 官方列出 `.orphaned-…` 和 `.superseded-…` 文件，这是被保留的旧版会话记录 | 根据磁盘路径核对文件。官方提供 JSONL 绝对路径作为恢复入口，恢复取决于实际留存的数据。 [本地会话文件](https://code.claude.com/docs/en/claude-directory#cleaned-up-automatically) · [按记录文件恢复](https://code.claude.com/docs/en/sessions#resume-a-session) |
| 同一个会话在两个进程同时写入 | 两个进程可写到同一个 JSONL，之后恢复时可能漏掉其中一边的消息 | 并行尝试时分别用 `--fork-session`，给两条对话不同的会话 ID。 [同时续接与会话分支](https://code.claude.com/docs/en/sessions#branch-a-session) |
| 到期记录仍在，或 `/status` 提示暂停清理 | 无法安全确定保留期时，CLI 暂停清理。有效的托管保留期可以覆盖低优先级配置错误 | 看 `/status` 的警告和 `retention_sweep` 的原因，修复读取权限或无效设置。`--bare` 的非交互进程也会跳过当次清理。 [暂停清理条件](https://code.claude.com/docs/en/claude-directory#cleaned-up-automatically) |
| `claude purge` 部分失败 | 某些路径可能已经删除，其余仍保留 | 按 `Couldn't delete` 清单修正原因后，用同一项目路径重试。旧版还有手动清理的版本限制，见官方说明。 [续做失败的项目清理](https://code.claude.com/docs/en/claude-directory#finish-a-failed-claude-purge) |

## 7. 用同一条消息理解保留范围

假设用户在会话 A 说「以后周报只列已完成事项」。在 A 内继续时，可以用对话历史理解这句话。A 执行 `/compact` 后，是否保留这项细节取决于摘要与重载内容。如果 Claude 已将它写成 Auto Memory 笔记，`/clear` 开出的会话 B 也能通过 `MEMORY.md` 找到相应主题。如果这是团队统一要求，把它记录在项目根目录的 `CLAUDE.md`，则会随新会话和压缩后的根指令加载。用户希望忘记这项偏好时，需要处理相应的笔记、索引或显式指令，旧会话的历史仍按会话保留规则管理。 [指令与自动记忆](https://code.claude.com/docs/en/memory#claudemd-vs-auto-memory) · [压缩后重载](https://code.claude.com/docs/en/context-window#what-survives-compaction) · [清空与续接](https://code.claude.com/docs/en/sessions#manage-context-within-a-session)

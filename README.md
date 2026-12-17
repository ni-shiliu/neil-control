# neil-control

一个面向 macOS 用户的工具集，包含两个相对独立的部分：

- **Agent Skills** — 让 Claude Code、Codex 等 Agent 在对话中控制本地应用
- **Neil Assistant** — 一个 Python 编写的命令行个人助手框架，用自然语言告诉它目标，它自己记住、调度、执行、通知

## 1. Agent Skills

### music-control

Agent 可以在 macOS 上用酷狗或 Spotify 搜歌、选曲、播放、暂停、切歌和查询当前曲目。你可以点名歌曲或指定歌手、心情、年代、语种等范围，由 Agent 选曲并验证播放。 [技能说明](./skills/music-control/SKILL.md)

### 安装

可以在 skills.sh 查看技能详情和安装命令。 [music-control · skills.sh](https://www.skills.sh/ni-shiliu/neil-control/music-control)

使用 Node.js 22.20 或以上版本运行以下命令。

```bash
npx skills add https://github.com/ni-shiliu/neil-control --skill music-control
```

- **安装范围**选 `Project` 时，技能供当前项目使用。选 `Global` 或在命令末尾加 `-g` 时，技能供本机各个项目使用。
- **选择 Agent** 时，Codex 已包含在 `Universal (.agents/skills)` 分组中。如果也要在 Claude Code 使用，请在 `Additional agents` 中勾选 `Claude Code`。安装器自动选择 Agent 时，可在安装摘要里确认目标和路径。 [skills CLI 安装说明](https://github.com/vercel-labs/skills#install-a-skill)

### 运行要求

- 在安装了酷狗音乐或 Spotify 桌面版的 Mac 上运行 Agent，并准备 Python 3.10 或以上版本。
- 酷狗的辅助程序首次运行时使用 Xcode 命令行工具编译，并需要 macOS「隐私与安全性 → 辅助功能」权限。酷狗点歌还需要 Agent 能查看和操作酷狗窗口。在 Codex 桌面端，可以按提示开启 Computer Use。 [Computer Use 设置](https://learn.chatgpt.com/docs/computer-use#set-up-computer-use)

### 可选全局配置

如果希望 Agent 根据对话氛围偶尔主动播放，可以把下面的规则加入所用 Agent 的个人指令。

```
## 情境音乐

将 `music-control` 作为对话氛围的偶尔增强，不是默认动作，也不是固定每个阶段都播放。

- 用户明确要求播放、暂停、切歌、指定歌手或歌曲时，立即调用 `music-control`。
- 对每次对话先判断是否存在明确的情绪或活动氛围；只有音乐确实能改善当下体验时才主动播放。
  - 长时间专注编码、阅读、架构思考，且当前没有音乐：可播放 `focused`。
  - 用户表达疲惫、压力、受挫：可播放 `relaxed` 或 `debug`。
  - 完成重要工作、修复难题、明确庆祝：可播放 `hyped`。
  - 轻松闲聊、明显想放松：可播放 `relaxed`。
- 普通问答、短暂开发请求、中性聊天、严肃或紧急议题，不主动播放。
- 氛围信号不够明确时，保持安静，不要为了满足规则而播放。
- 已有合适音乐播放时保持不变；同一对话阶段最多主动切换一次，除非用户明确要求或氛围明显变化。
- 主动播放后验证实际曲名和播放进度；不能只依据脚本返回 `ok` 宣称播放成功。
- 默认使用酷狗；只有用户明确指定时才使用 Spotify。
```

### 使用方式

在本地会话中用 `/music-control`（Claude Code）或 `$music-control`（Codex）调用技能，再描述想听的音乐。可以先试「查询当前播放的歌曲」，确认播放器连接正常。

- "播放周杰伦的歌"
- "来点放松的音乐"
- "切到专注模式"
- "放一首 90 年代的粤语歌"

### 贡献

欢迎提交新的 skill 提案。每个 skill 应该是单一职责、可独立触发的能力模块。

---

## 2. Neil Assistant

`assistant/` 是一个独立的 Python 命令行个人助手框架，不是 Claude Code skill 体系。

终端文本和 APScheduler 的定时信号使用同一种请求进入 Agent 路由。首期跑通路由，业务执行留待后续接入。

### 当前已实现的 Loop

| Loop | 触发示例 | 做什么 |
|---|---|---|
| `daily_briefing_loop` | 每天早上 8 点给我发每日简报 | 并发抓取天气 + 头条 + GitHub + HN + 36kr，Claude 动态生成 HTML，Telegram 发送 |
| `email_loop` | 每天 10 点帮我处理邮件 | IMAP 读取未读邮件，Claude Maker-Checker 生成回复，SMTP 发送或存草稿 |

### 快速上手

```bash
cd assistant
pip install -r requirements.txt
cp .env.example .env       # 填入邮箱 / Claude / Telegram / 和风天气 key
python main.py
```

启动后输入文本可查看所选 Agent，输入 `help` 查看提示，输入 `quit` 退出。Loop 框架自动发现 `assistant/loops/` 中的 `BaseLoop` 子类。

详细架构、配置项、扩展方法见 [`assistant/README.md`](./assistant/README.md)。

---

## 3. assistant2 持久会话 CLI

在仓库根目录执行以下命令。`uv` 会按锁文件同步 Python 3.12 及以上的运行环境。

```bash
cd assistant2
uv run main.py
```

直接输入消息即可开始聊天。Agent 使用 `assistant2/agents.json` 中 `routes.cli` 绑定的版本，按消息内容决定直接回复或进入计划、编排和执行。新建、列表、恢复会话和查看上下文时无需密钥。发送消息，或压缩有旧轮次的会话时，才会使用模型。密钥来自 Agent 的 `api_key_env` 配置，默认读取 `MODEL_API_KEY`。可通过已导出的环境变量或 `assistant2/.env` 提供。

| 命令 | 用途 |
| --- | --- |
| `/help [命令]` | 查看可用命令或指定命令的用法 |
| `/paste` | 开启多行输入，单独输入 `/send` 发送或 `/cancel` 取消 |
| `/exit` 或 `/quit` | 退出 CLI |
| `/new` 或 `/clear` | 创建并切换到一个新会话 |
| `/sessions` | 列出当前项目的会话和编号 |
| `/resume <编号或 ID>` | 恢复会话并显示最近一轮 |
| `/history [轮数]` | 按原顺序查看多行原文和回执，默认 10 轮，最多 50 轮 |
| `/rename <标题>` | 修改当前会话的标题 |
| `/pin` 或 `/unpin` | 置顶或取消置顶当前会话 |
| `/context` | 查看当前会话的上下文预算、用量和记忆来源 |
| `/compact` | 压缩当前会话中符合条件的旧轮次 |
| `/memory` | 查看自动记忆索引 |
| `/remember <user\|project> <内容>` | 保存用户级或项目级记忆，并返回可查看的笔记 ID |
| `/memory show <user\|project> <ID>` | 查看笔记正文 |
| `/delete <编号或 ID>` | 预览目标标题和 ID，用 `/delete confirm` 确认或 `/delete cancel` 取消 |
| `/pending` | 查看当前会话的待审批 Run、审批 ID 和完整工具参数 |
| `/approve <Run ID> <审批 ID>` | 批准整批调用并继续原 Run |
| `/reject <Run ID> <审批 ID>` | 把拒绝结果交给原 Run |
| `/cancel <Run ID> <审批 ID>` | 结束停在审批点的 Run |

在交互终端输入 `/` 查看候选，按 Tab 补全或切换候选，按 Esc 恢复原输入，按 Enter 提交。支持终端粘贴边界时，整块多行文字进入同一个缓冲区，按一次 Enter 发送。不支持粘贴边界时，先输入 `/paste`。普通单行输入仍用 Enter 发送。Ctrl+D 正常退出，Ctrl+C 中断退出。

重启后先输入 `/sessions`，再用 `/resume 1` 或会话 ID 续聊。编号来自最近一次显示的列表。切换会话会取消上一次删除预览。会话按本机用户和仓库实际路径隔离。

```text
> /sessions
> /resume 1
> /remember project 周报先写风险
> /history 3
```

启用 `SHELL_ACCESS=confirm` 后，工具等待审批时先输入 `/pending`，逐条核对参数，再把显示的 Run ID 和审批 ID 交给批准、拒绝或取消命令。重启后先恢复会话。下一批工具调用会显示新的审批 ID。已执行但结果待核对的批次会留在原 Run。

交互终端进入规划和执行时分别显示「正在生成计划…」和「正在执行计划…」。直接聊天及重投已有回执时直接显示结果。stdin 或 stdout 重定向时继续使用逐行协议。

| 存储内容 | 默认位置 | 覆盖配置 |
| --- | --- | --- |
| 会话、逐轮明文、Token 用量和执行检查点 | `~/.assistant2/memory/sessions-text.sqlite3` | `ASSISTANT2_MEMORY_DATA_ROOT` 指定 `memory/` 的父目录 |
| 显式规则、自动记忆 | `~/.assistant2/memory/rules/` 和 `~/.assistant2/memory/notes/` | 同一记忆根 |
| 已发布的计划和版本 | `assistant2/.data/task_plan.sqlite3` | `TASK_PLAN_DB_PATH` |
| 派发记录和 Run 回执 | `assistant2/.data/orchestration-text.sqlite3` | `ORCHESTRATION_DB_PATH` |

文本会话库从空库开始。原有的 `sessions.sqlite3` 和 `orchestration.sqlite3` 留在原路径。若手动配置了旧的编排库路径，为文本入口指定新文件或使用新的默认路径。

会话目录在 `conversations`，每轮用户原文和助手回执在 `turns`，模型调用明细在 `model_usage`。执行图使用 `checkpoints` 和 `writes` 两张技术表，载荷为 JSON 文本。可以在终端直接查看聊天正文：

```bash
sqlite3 -readonly -header -column ~/.assistant2/memory/sessions-text.sqlite3 \
  "SELECT turn_id, user_text, COALESCE(reply_text, question, execution_reason) AS reply
   FROM turns WHERE thread_id = '<会话 ID>' ORDER BY turn_id;"
```

CLI 运行期间也可以用 `-readonly` 查询。打开 WAL 模式的库时，SQLite 需要能读取对应的 `-wal` 和 `-shm` 文件，或能在库目录创建它们。退出后仍可沿用同一条命令。活动库使用正常的只读打开方式。 [SQLite WAL 官方说明](https://www.sqlite.org/wal.html#read_only_databases)

检查会话库时可以执行 `PRAGMA integrity_check;` 和 `PRAGMA foreign_key_check;`。完整性检查返回 `ok`、外键检查返回空结果时通过。计划和编排使用各自的数据库路径。

路径配置按已导出的环境变量、`assistant2/.env`、默认值的顺序取用。相对路径从启动命令所在目录解析。启动时会检查当前项目最后活动超过 30 天的会话，清理可确认已结束的会话。活跃、待审批和待核对的会话继续保留。`SHELL_ACCESS` 默认是 `off`，`confirm` 会在本机命令执行前暂停并显示待审批，`auto` 会按配置直接执行。

---

## License

MIT

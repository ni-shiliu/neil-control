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

**核心能力**：用自然语言告诉它目标（例如"每天早上 8 点给我发每日简报"），Claude 自动解析为定时任务，APScheduler 调度执行，macOS 系统通知 + Telegram Bot 双向推送结果。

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

启动后输入自然语言添加目标，支持 `list` / `pause` / `resume` / `delete` / `help` 管理命令。Loop 框架自发现——在 `assistant/loops/` 下新建一个继承 `BaseLoop` 的类即可被自动注册，**无需修改其他文件**。

详细架构、配置项、扩展方法见 [`assistant/README.md`](./assistant/README.md)。

---

## License

MIT

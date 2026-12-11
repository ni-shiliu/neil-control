# Skill 加载设计

状态为待评审。Agent 像 Claude Code 一样加载第三方 skill：启动时只知道每个 skill 的名称和一句描述，请求匹配时才读取 `SKILL.md` 正文，执行到具体步骤时才读取附带的文件或运行脚本。业务能力不再内置为工具，邮件、Telegram 等以后写成 skill。实现采用 LangChain 官方的 Deep Agents 框架。 [架构分层](../../../assistant2/architecture/architecture.md#36-tools) · [Agent 定义层 Spec](2026-12-10-agent-definition-layer-design.md) · [总体设计](2026-12-10-langchain-agent-system-design.md)

## 1. 与 Claude Code 的对应

| 方面 | Claude Code | 本项目 | 说明 |
| --- | --- | --- | --- |
| skill 的格式 | 一个目录，内有 `SKILL.md`，可附带 `scripts/`、`references/`、`assets/` | 相同 | 两者都遵循 Agent Skills 开放规范，Claude Code 的 skill 目录可以直接使用 |
| 加载方式 | 分三级按需读取 | 相同 | 由 Deep Agents 的 `SkillsMiddleware` 实现 |
| skill 的目录 | 自动扫描个人目录和项目目录 | 由程序传入项目目录和个人目录 | Deep Agents 只加载明确传给它的目录 |
| 读取 `SKILL.md` 和参考文件 | 自带读文件能力 | 自带 `read_file` 等工具 | 开箱可用 |
| 运行 skill 自带的脚本 | 自带命令执行能力 | 需要显式启用本机命令执行 | 默认关闭，见第 5 节 |
| 不包含的功能 | 插件市场、斜杠命令、钩子 | 没有 | 需要时另行设计 |

## 2. 分层交接

| 参与者 | 职责 | 交接 |
| --- | --- | --- |
| skill 目录 | 保存第三方 skill，每个一级子目录是一个 skill。 | 目录路径交给 Agent 层。 |
| Agent 定义层 | 构建可以运行的 Agent，并告诉它有哪些 skill。 | `BaseAgent` 增加构建方法，用 Deep Agents 的 `create_deep_agent()` 构建，传入模型、系统提示词、文件与命令后端、skill 目录。 |
| Deep Agents | 启动时把 skill 的名称和描述写入系统提示词，匹配后读取正文。 | 构建好的 Agent。 |
| 感知层 | 把用户输入交给 Agent 层，显示回执。 | 请求进来后构建对应的 Agent，终端显示“Agent 已构建，请求未执行”。运行 Agent 的下游尚未接入。 |

经确认，Agent 层只负责构建 Agent，不运行它。工具和 skill 都在构建时确定，构建好的 Agent 按版本登记在内存里，供下游按版本取用。下游的接入和运行另行设计，终端目前只显示回执。

```mermaid
sequenceDiagram
    participant P as 感知层
    participant A as Agent 定义层
    participant D as Deep Agents
    participant S as skill 目录

    P->>A: 请求，已绑定 Agent 版本
    A->>D: 用模型、提示词、后端和 skill 目录构建 Agent
    D->>S: 读取每个 skill 的名称和描述
    D->>D: 请求匹配某个 skill 时读取 SKILL.md 正文
    D->>D: 按正文需要读取附带文件或运行脚本
    D-->>P: 模型回复
```

## 3. skill 目录

| 项 | 约定 |
| --- | --- |
| 项目目录 | 仓库根目录下的 `skills/`，现有的 `music-control` 就在这里。 |
| 个人目录 | 用户主目录下的 `.agents/skills/`。这是 Deep Agents 文档列出的跨项目共用位置，其他工具安装的 skill 也放在这里。 |
| 目录结构 | 上面两个目录的每个一级子目录是一个 skill，其中必须有 `SKILL.md`。 |
| 同名 skill | 项目目录优先于个人目录，因为项目的版本更具体。 |
| 目录不存在 | 个人目录不存在时忽略，正常启动。两个目录都没有 skill 时也正常启动。 |

## 4. 构建流程

1. 载入 Agent 类，这部分沿用现有实现。
2. 用 Agent 类声明的模型和系统提示词构建 Agent。模型密钥从 `assistant2/.env` 的 `DEEPSEEK_API_KEY` 读取，模型需要支持工具调用。
3. 把项目目录和个人目录作为 skill 来源传入。
4. 请求进来后，用绑定的 Agent 版本找到对应的 Agent 并运行，把用户输入作为消息传入，返回最后的回复。

两个 skill 目录不在同一个根目录下，需要分别挂载后再交给 Deep Agents。

同一次 CLI 运行中的多次输入共享一段对话。

## 5. 运行 skill 脚本

Deep Agents 的命令执行工具可以在隔离的沙箱里运行，也可以直接在本机运行。需要操作本机的 skill，例如控制酷狗和 Spotify 的 `music-control`，只能用本机方式。启用本机方式后，模型可以在本机执行任意命令，所以是否启用、是否逐条批准由一个配置项控制。

| 配置值 | 行为 |
| --- | --- |
| `off` | 默认值。Agent 没有执行命令的工具，只能读取 skill，不能运行其中的脚本。 |
| `confirm` | 构建出的 Agent 带有执行命令的工具，并设置为每条命令执行前暂停。批准或拒绝的终端交互属于运行环节，随下游一起实现。 |
| `auto` | Agent 有执行命令的工具，命令直接执行，不询问。 |

- 配置项名为 `SHELL_ACCESS`，写在 `assistant2/.env` 或环境变量里，构建 Agent 时读取。
- 没有设置时等同于 `off`。取值不是以上三者时，构建 Agent 时报错并写明可用的取值，不按默认值启动。
- `confirm` 和 `auto` 两种状态下，命令都以当前用户的身份在本机执行，没有隔离。
- 这两种状态下，Agent 的文件工具也可以读写工作目录里的真实文件，框架不允许在启用本机命令的同时用权限规则限制文件工具。`off` 状态下文件工具只作用于内存中的虚拟文件系统，只有 skill 目录是真实的。

## 6. 依赖与环境

- 新增依赖 `deepagents`，当前最新版本为 0.7.48，要求 Python 3.11 及以上，使用 MIT 许可证，项目状态标为 Beta。
- 项目当前的 Python 版本和 LangChain 版本满足它的要求。安装后需要确认现有的选择链和测试不受影响。
- `assistant2/.venv` 需要安装这个依赖。自动测试使用的临时环境也要加上它。
- `assistant2/.env` 增加配置项 `SHELL_ACCESS`，取值见第 5 节。

## 7. 验收

1. 构建出的 Agent 带有读取文件的工具，它的系统提示词列出了 `music-control` 的名称和描述，不包含 `SKILL.md` 的正文。
2. 项目目录和个人目录里的 skill 都被列出。两处有同名 skill 时，使用项目目录的版本。
3. 个人目录不存在，或两个目录都没有 skill 时，启动和对话正常。
4. 在终端输入任意内容后，Agent 层构建对应的 Agent 并返回回执，不运行 Agent，也不调用模型。
5. `SHELL_ACCESS` 为 `off` 时，Agent 没有执行命令的工具。为 `confirm` 时，命令执行前暂停，批准后才执行，拒绝后不执行。为 `auto` 时，命令直接执行。取值无效时，构建 Agent 报错并写明可用的取值。
6. 现有的 32 个测试全部通过。

## 8. 不在本次范围

- 编写邮件、Telegram 等业务 skill。
- 从插件市场或网络安装 skill，本次只加载已放在约定目录里的 skill。
- Cron 来源和其他 Agent。
- Task 与 Plan、编排、Harness 各层的接入。
- 运行 Agent，以及命令审批时的终端交互。

## 9. 已确认的决定与待验证事项

已确认：

- 命令执行由配置项 `SHELL_ACCESS` 控制，默认关闭。
- 个人目录使用 `~/.agents/skills/`。
- 同名 skill 以项目目录为准。

已用 Deep Agents 0.7.48 和 LangChain 1.5.3 验证：

- **挂载方式。** 项目目录的 `skills/` 和个人目录 `~/.agents/skills/` 分别挂载到两个路径下，再作为两个来源传给 Deep Agents。个人目录排在前面，项目目录排在后面，同名时后者覆盖前者。
- **加载结果。** 启动时系统提示词列出两个目录里 skill 的名称和描述，不包含 `SKILL.md` 正文。请求匹配后，Agent 通过读取文件的工具取得 `SKILL.md` 的内容。
- **审批流程。** `confirm` 状态下，运行在命令执行前暂停并给出命令内容。批准后命令执行，输出返回给模型；拒绝后命令不执行，模型收到“使用者拒绝了这次调用”的说明并继续。
- **工作目录。** 命令在指定的工作目录下执行，可以运行 `python3` 等命令。
- **多轮对话。** 同一次 CLI 运行中的多次输入共享一段对话，模型能看到前面的内容。
- **版本共存。** `deepagents` 0.7.48 与项目现有的 LangChain 1.5.3 可以安装在同一环境。

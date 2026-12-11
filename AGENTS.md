# Repository Guidelines

## 第一优先级 · 所有方案决定先问用户

- 任何存在多种合理做法的方案决定（接口或文件归属、各层职责、删改范围、架构模式、命名、提示词策略等），都必须先向用户列出选项、各自的代价和推荐，由用户选择，不得自行裁决。只有唯一可行做法的机械细节可以直接执行并在汇报中说明。
- 对需求、实现方案或预期行为有疑问，或发现需要扩大范围时，先告诉用户具体哪里不清楚，并提出问题。
- 新功能或行为变更先写好计划文档，经用户批准后再实施。
- 在用户明确确认前，将该决定保持为待定，等确认后再进行依赖它的改动。已有明确答复的事项按用户确认的方案执行。

## 改动范围与沟通

- 仅修改用户明确授权的内容。额外的修复、重构或格式调整须先征得用户同意。

## 项目结构

- `assistant/` 是 Python 命令行助手。`main.py` 负责启动，`cli/` 处理交互，`scheduler.py` 调度目标，`engine/` 执行任务，`loops/` 存放简报和邮件等业务流程，`harness/` 提供代理、工具与记忆能力。
- `assistant/tests/` 存放自动化测试和手动联调脚本。运行架构和图示见 `assistant/architecture/`，设计方案见 `docs/superpowers/`。
- `skills/music-control/` 是独立的 macOS 音乐控制技能。`SKILL.md` 定义使用方式，`scripts/` 包含 Python 命令行工具和 Objective-C 酷狗辅助程序。

## 本地开发命令

在仓库根目录执行 `cd assistant`，再运行以下命令。

- `python3.12 -m venv .venv312` 和 `source .venv312/bin/activate` 创建并激活虚拟环境。
- `python -m pip install -r requirements.txt` 安装运行依赖。运行自动化测试前，另用 `python -m pip install pytest` 安装 pytest。
- 首次配置时运行 `cp .env.example .env`，按需填写所用服务的配置。`python main.py` 启动助手和调度器。

## 代码风格与命名

Python 使用四个空格缩进。模块、函数和变量使用 `snake_case`，类使用 `PascalCase`，常量使用 `UPPER_CASE`。沿用现有模块的类型注解风格。新增业务流程继承 `BaseLoop`，在 `loops/` 下创建如 `my_loop.py` 的模块，声明唯一的 `name`、`description` 和所需的 `required_tools`。

## 入口设计与模块职责

- 遵循单一职责。入口负责启动和调用顺序，具体判断、第三方依赖和资源收尾由拥有该职责的模块处理。抽取函数时，用名字说明它负责的行为。
- 让主路径可以从 `main()` 直接追踪。在 `assistant2/` 下运行 `python3 main.py` 启动 CLI。入口打印启动信息并进入感知层，CLI 包负责读入和封装请求，调度包负责注册 Cron 和封装触发事件，输入类型放在 `perception/inputs.py`。
- 后台资源由其所属模块成对管理启停。`assistant2` 先启动 Cron 调度器，再进入 CLI；空任务列表也照常启动调度器。正常退出和异常退出都要释放已启动的资源。调整服务启停或降级策略前，先确认用户预期。
- 在启动步骤、跨层调用和需要解释的 Python 写法旁补简短中文注释。注释说明依赖、执行时机或设计原因。用真实启动命令验证入口，测试环境额外安装的依赖注明清楚。

## 测试指南

在 `assistant/` 下运行 `python -m pytest tests`，或用 `python -m pytest tests/test_scheduler.py` 验证单个模块。将新增用例写成 `test_<模块>.py` 中的 `test_<行为>` 函数。使用 `tmp_path` 隔离持久化数据，用替身隔离外部服务。`tests/test_email.py` 和 `tests/test_briefing.py` 是手动联调脚本，可能写入邮箱或发送通知，请使用测试账号。

## 提交与拉取请求

提交标题保持简短，可参考历史中的 `build(code): init`，采用 `类型(范围): 简述`。提交 PR 时说明变更原因、影响范围和验证命令，关联已有议题。CLI 输出或界面有变化时，附终端示例或截图。提交前检查差异，确保 `.env`、凭据和本地运行数据留在本机。

# Agent 与模型统一配置实施计划

> **For agentic workers:** Use superpowers:subagent-driven-development or superpowers:executing-plans after this plan is approved. Steps use checkbox (`- [ ]`) syntax for tracking.

**目标**：通过 `assistant2/agents.json` 定义 Agent、系统提示词、模型及请求路由。新增或调整 Agent 时编辑这一份 JSON。

**架构**：首次提交请求时，把 JSON 一次性解析成现有的 `AgentCatalog` 和来源路由表。选择器通过 `AgentRef` 绑定请求，构建器从同一份注册表取模型与提示词，构建后按版本缓存。

**技术栈**：Python 3.11 及以上、LangChain 1.5.3、Deep Agents 0.7.48、`langchain-openai`、pytest。

**设计依据**：保留 [Agent 定义层设计](../specs/2026-12-10-agent-definition-layer-design.md) 的版本引用与注册契约。统一定义替代 [模型配置实施计划](2026-12-11-model-configuration.md) 的模型专用 JSON 格式。

**状态**：已实现并验证。

## 配置格式

```json
{
  "agents": {
    "cli-assistant": {
      "v1": {
        "role": "CLI 对话助手",
        "system_prompt": "你是命令行助手。请用简洁、准确的中文回答用户的问题。",
        "enabled": true,
        "model_config": {
          "model": "deepseek-chat",
          "base_url": "https://api.deepseek.com",
          "api_key_env": "MODEL_API_KEY",
          "parameters": {
            "temperature": 0.3,
            "timeout": 30
          }
        }
      }
    }
  },
  "routes": {
    "cli": {"agent_id": "cli-assistant", "version": "v1"}
  }
}
```

示例中的 `parameters` 用于展示写法。迁移仓库实际配置时保留 CLI 当前生效值。

| 配置项 | 规则 |
| --- | --- |
| `agents.<agent_id>.<version>` | Agent ID 和版本组成现有 `AgentRef`。至少配置一个 Agent，每个 Agent 至少有一个版本。新增版本后改 `routes` 可以切换新请求，留在文件中的旧版本仍可按引用查询。 |
| `role`、`system_prompt` | 必填非空字符串。提示词正文按原样读取，保留换行、首尾空白和字面花括号。提示词引用继续派生为 `<agent_id>-system` 加 Agent 版本。 |
| `enabled` | 可选布尔值，默认 `true`。设为 `false` 后定义仍可按版本查询，来源路由须指向已启用的版本。 |
| `model_config` | 可省略整个对象，也可省略其中任一字段，使用 `ModelConfig` 的对应默认值。保留 `deepseek-chat`、`https://api.deepseek.com`、`MODEL_API_KEY` 和空参数对象。 |
| `routes.<source>` | 每个来源绑定一个 `{ "agent_id": "…", "version": "…" }`。允许空路由表，未映射来源继续走现有来源错误。 |

版本键和独立 `routes` 便于把定义与发布选择分开。另一种做法是在每个 Agent 记录上填写 `sources`，单版本配置更短，保留历史版本时还需额外标记哪一版接收新请求。

## 全局约束

- JSON 是 Agent 声明的唯一来源。迁移时一次切换，删除 `BaseAgent`、`CliAgent` 和子类扫描。旧格式得到指向新结构的错误。缺文件时首次提交显示带路径的配置错误。
- 重启后重新读取配置。同一进程中，已登记模型、提示词和路由来自同一次读取。配置校验失败时保留已经装配的入口和缓存，首次装配失败时允许下一次提交重试。
- 接口密钥通过 `api_key_env` 从环境读取，`SHELL_ACCESS` 继续由环境控制。Skill 沿用现有挂载和工具装配。后续要开放按 Agent 配置的 Skill、工具或中间件时，随字段一起加入实际读取和运行行为。
- 配置校验拒绝重复键、未知字段和错误类型，指出文件和字段位置。配置错误不回显原始字段值。CLI 沿用 `提交失败：` 的呈现方式。
- 保留 CLI 构建回执、`AgentRef` 跨层契约和现有缓存行为。自动化验证用临时 JSON、临时 `.env` 和替身模型。工作区改动留待评审。
- 所有测试命令从 `assistant2/` 运行。定向测试使用任务 3 的依赖环境，将 `tests` 换成对应测试文件。

## 文件分工

| 文件 | 改动 |
| --- | --- |
| `assistant2/agents.json` | 迁移现有 CLI 助手定义和路由。 |
| `assistant2/agents/definitions/settings.py` | 新建。读取并校验 JSON，组装定义、提示词、候选版本和路由。 |
| `assistant2/agents/model_config.py` | 解析嵌套模型配置、校验调用参数，保留按环境变量名读密钥。 |
| `assistant2/agents/catalog.py` | 提供读取提示词定义的接口，复用现有模板和版本校验。 |
| `assistant2/agents/definitions/__init__.py`、`builder.py` | 从注册表按版本构建。保留入口装配和缓存，移除二次读取。 |
| `assistant2/agents/definitions/base.py`、`cli.py` | 在入口和测试切到 JSON 后删除。 |
| `assistant2/tests/conftest.py`、`test_agent_settings.py`、`test_model_config.py`、`test_agent_definitions.py`、`test_agent_build.py`、`test_builder.py`、`test_main.py` | 验证文件格式、迁移、提示词和模型实际构建参数、隔离用户本地配置。 |

## 审查关注点

- JSON 中重复写了 `v1` 或 `cli`，加载时报错，避免后一个值覆盖前一个。任务 1。
- 合法的 `timeout` 和 `max_completion_tokens` 能使用，凭据字段和同一参数的两个别名不能同时配置。任务 1。
- `routes.cli` 指向不存在或已停用的版本时，指出该路由。旧的已登记版本仍可查询。任务 1。
- 注册后改写磁盘 JSON，首次构建仍使用注册时的模型和提示词。任务 2。
- 修改仓库示例模型或密钥变量名时，自动测试仍用自己的固定输入。任务 2、3。

## 任务 1：解析统一 JSON

**文件**：`agents/definitions/settings.py`、`agents/model_config.py`、`tests/test_agent_settings.py`。

**接口**：新增 `settings.load_agents(path: Path | None = None) -> tuple[AgentCatalog, dict[str, AgentRef]]` 和 `parse_model_config(value: object, *, location: str) -> ModelConfig`。`path` 省略时由 `settings.SETTINGS_FILE` 定位 `assistant2/agents.json`。保留现有 `resolve_api_key(config: ModelConfig) -> str`。

- [x] **添加失败用例。** `test_load_agents_keeps_old_versions_and_routes_new_requests` 用临时文件配置 `cli-assistant` 的 `v1` 和 `v2`，断言 `routes["cli"] == AgentRef("cli-assistant", "v2")`，`catalog.get(AgentRef("cli-assistant", "v1"))` 仍返回原模型，且对应提示词中的 `{name}` 原样保留。再用参数化用例覆盖缺文件、旧格式、坏 JSON、重复键、字段拼错、`enabled: 1`、未知或停用路由、内联凭据及别名重复。
- [x] **运行定向测试。** 运行 `pytest tests/test_agent_settings.py -v`，确认新接口尚未实现导致失败。
- [x] **实现模型解析。** 模型字段沿用现有四项和默认值。`parameters` 首版允许 `temperature`、`top_p`、`max_tokens`／`max_completion_tokens`、`timeout`／`request_timeout`、`max_retries`、`frequency_penalty`、`presence_penalty`、`seed`。每组别名只允许传一个键，保留传入的键供客户端使用。用明确允许的调用参数替换客户端字段检查，拒绝 `api_key`、`openai_api_key`、`default_headers`、`model_kwargs` 等客户端设置。调用参数的值由模型客户端校验。
- [x] **实现 JSON 加载。** 使用 `json.loads(..., object_pairs_hook=...)` 拒绝重复键。逐层检查字段名与类型，要求 Agent ID、版本和来源键非空且无首尾空白，通过注册表记录 `AgentDefinition`、`PromptDefinition` 和可选版本。路由解析后用 `require_selectable()` 校验目标，把不存在或停用错误关联到 `routes.<source>`。旧入口和已知的 `timeout` 失败用例在任务 2 一并迁移。
- [x] **验证解析。** 重新运行 `pytest tests/test_agent_settings.py -v`。除失败用例外，确认省略模型配置得到 `ModelConfig()`，有效的 `timeout` 和 `max_completion_tokens` 进入 `config.parameters`。

## 任务 2：CLI 切到统一定义

**文件**：`agents.json`、`agents/catalog.py`、`agents/definitions/__init__.py`、`agents/definitions/builder.py`、`agents/model_config.py`、`tests/test_agent_definitions.py`、`tests/test_agent_build.py`、`tests/test_builder.py`、`tests/test_model_config.py`。

**接口**：`AgentCatalog.get_prompt(ref: PromptRef) -> PromptDefinition`，现有 `load_prompt()` 复用它。构建器改为 `build_agent(definition: AgentDefinition, *, system_prompt: str, shell_access: ShellAccess, model=None)`。保留 `agents.definitions.load_agents()`、`configure_agents_entry()` 和 `get_agent(ref)`，其中 `configure_agents_entry(*, path: Path | None = None)` 可指定测试配置。`receive()` 的调用方式不变。

- [x] **添加入口失败用例。** `test_build_uses_the_registered_model_and_prompt_after_the_file_changes` 装配后改写临时文件，再提交第一条 CLI 请求。替身构建器捕获 `definition.ref`、`definition.model_config.model`、`system_prompt`，断言全是原值。同一个引用提交第二次时，断言构建次数仍为 1。用另一个 JSON 定义接收 `cron` 的 Agent，直接提交来源为 `cron` 的测试请求，验证只编辑 JSON 即可完成注册和路由。再验证首次加载失败后，修正文件并重新提交可以完成构建。
- [x] **运行入口测试。** 运行 `pytest tests/test_agent_definitions.py tests/test_agent_build.py -v`，确认旧的类扫描入口无法从临时 JSON 装配。
- [x] **切换构建和装配。** 先完成新 JSON 的校验和注册，再替换进程内的入口、注册表和缓存。构建时从该注册表读取 `AgentDefinition`，用其 `prompt_ref` 取正文，将 `definition.model_config` 交给现有客户端构造逻辑。保留 `model=` 注入、按版本缓存和配置失败后可重试的行为。更新 `agents.json` 为新结构，并沿用当前 CLI 角色、提示词、模型和密钥变量。
- [x] **清理旧路径并迁移测试。** 删除 `base.py`、`cli.py`、`discover_agents()` 和旧模型配置的解析入口。构建器测试用 `AgentDefinition` 与假模型验证系统提示词，替换客户端构造函数验证模型名、接口地址、温度和按变量名读取的密钥。缺密钥用例使用自选变量名并断言错误包含该名称。用临时 JSON 替换原有默认值和子类发现测试，保留 Shell 三种模式、Skill 加载、会话历史和原有回执断言。
- [x] **验证切换。** 运行 `pytest tests/test_agent_settings.py tests/test_agent_definitions.py tests/test_agent_build.py tests/test_builder.py tests/test_model_config.py -v`。用 `rg -n --glob '*.py' 'BaseAgent|CliAgent|discover_agents|resolve_model_config' agents tests` 确认旧引用已清理。

## 任务 3：从 CLI 入口验收

**文件**：`tests/test_main.py`。

- [x] **补入口回归。** `test_main_uses_the_routed_json_model_and_prompt` 用临时 JSON 配置非默认模型、含 `{literal}` 的提示词和自选密钥变量，替换客户端与 Agent 构造函数，经 `main.py` 提交 `你好`。断言目标 `AgentRef`、构造函数收到的模型名和提示词正文，以及 `Agent cli-assistant v1 已构建。下游尚未接入，请求未执行。` 回执。再用无效路由配置验证终端只输出配置错误，构造函数调用次数为 0。
- [x] **运行全量测试。** 在 `assistant2/` 下运行以下命令，记录通过的用例数。全量测试应全绿。

  ```bash
  uv run --no-project --isolated --python '>=3.11' --with 'langchain==1.5.3' --with 'deepagents==0.7.48' --with langchain-openai --with 'python-dotenv>=1.2' --with pytest python -m pytest tests -v
  ```

- [x] **验证真实启动。** 在 `assistant2/` 下用假密钥运行以下命令，预期显示启动提示和构建回执。通过上面的入口回归核对实际传入的模型和提示词。

  ```bash
  printf '你好\n' | PYTHON_DOTENV_DISABLED=1 LANGSMITH_TRACING=false SHELL_ACCESS=off MODEL_API_KEY=local-test-only .venv/bin/python main.py
  ```

## 验证记录

- 使用 `assistant2/.venv` 和本地缓存的 pytest 9.2.0 执行全量测试，85 个通过。
- 真实 CLI 使用假密钥通过构建验证。使用已安装的模型客户端验证了两组参数别名，并确认 CLI 报错保留配置字段路径且隐藏参数原始值。
- 重复键错误提供配置文件和键名。父路径和行列定位留待后续改进。

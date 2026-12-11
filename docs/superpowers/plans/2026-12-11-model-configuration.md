# 模型配置实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**目标：** Agent 使用的模型由 `assistant2/agents.json` 确定，每个 Agent 在文件里有一段配置，构建 Agent 时读取。接口密钥继续放在 `.env` 里。

**架构：** `ModelConfig` 是保存模型配置的类，每个字段都有默认值。一个模块负责读取 JSON 文件，并把其中某个 Agent 的一段配置和类里的默认值合并成 `ModelConfig`。构建 Agent 时用合并结果创建 OpenAI 兼容的模型客户端，密钥按配置里指定的变量名读取。

**技术栈：** Python 3.11 及以上、LangChain 1.5.3、`langchain-openai`、pytest。

**设计依据：** [模型配置设计](../specs/2026-12-10-model-configuration-design.md)

## 全局约束

- 测试命令统一为下面这条，在 `assistant2/` 下执行，下文记作「测试命令」。

```bash
uv run --no-project --isolated --python '>=3.11' --with 'langchain==1.5.3' --with 'deepagents==0.7.48' --with langchain-openai --with python-dotenv --with pytest python -m pytest tests -v
```

- 自动测试使用临时目录里的配置文件，不创建真实的模型客户端，不调用模型。
- 不读取、不输出、不修改 `assistant2/.env`。
- 按已确认的决定，改动留在工作区，不提交。
- 代码遵循 `AGENTS.md`：四个空格缩进，常量用 `UPPER_CASE`，读取配置的位置补简短中文注释。

## 当前状态

代码里已经有一版按环境变量配置的实现，本计划取代它。需要撤掉的内容：

- `agents/model_config.py` 里的 `setting_prefix`、`find_setting`、`parse_parameters`、`resolve_api_key(agent_id)`。
- 环境变量 `MODEL`、`MODEL_BASE_URL`、`MODEL_PARAMETERS`，以及每个 Agent 专用的变量，例如 `CLI_ASSISTANT_MODEL`。
- `tests/test_model_config.py` 的全部用例，以及 `tests/test_builder.py` 中使用环境变量的两个用例。

## 文件结构

| 文件 | 职责 | 处理 |
| --- | --- | --- |
| `assistant2/agents.json` | 每个 Agent 一段的模型配置，不含密钥。 | 新建 |
| `assistant2/agents/definition.py` | `ModelConfig` 的四个字段都带默认值。 | 修改 |
| `assistant2/agents/model_config.py` | 读取 JSON 文件，校验并合并成 `ModelConfig`，按变量名读取密钥。 | 重写 |
| `assistant2/agents/definitions/base.py` | `model_config()` 的调用方式随解析函数的签名调整。 | 修改 |
| `assistant2/agents/definitions/builder.py` | 用合并后的配置创建模型客户端。 | 修改 |
| `assistant2/tests/test_model_config.py` | 配置读取、校验和密钥读取的测试。 | 重写 |
| `assistant2/tests/test_builder.py` | 创建模型客户端的测试。 | 修改 |
| `assistant2/tests/test_agent_definitions.py` | 去掉对旧环境变量的清理。 | 修改 |

`agents/definitions/cli.py`、`agents/definitions/__init__.py`、`agents/environment.py` 和 `perception/` 下的文件不改动。

## 审查关注点

以下是使用者最可能遇到的情况。每一条都由括号里标注的任务补上测试。

- 配置文件里把字段名拼错，例如写成了 `baseUrl`，应当报错并指出拼错的字段名，而不是悄悄使用默认值。（任务 1）
- 某个字段写成了错误的类型，例如 `model` 写成了数字。（任务 1）
- 配置文件里出现了一个代码里没有的 Agent，例如 `cron-assistant`。它不对应任何 Agent 类，不应当影响其他 Agent。（任务 1）
- 为 Agent 指定了另一个密钥变量，但这个变量没有设置，错误应当写明这个变量名。（任务 2）
- 密钥不能出现在 `ModelConfig` 和 Agent 的注册信息里。（任务 1、任务 2）

---

### 任务 1：读取配置并合并成 `ModelConfig`

**文件：**
- 修改：`assistant2/agents/definition.py:8-12`
- 重写：`assistant2/agents/model_config.py`
- 修改：`assistant2/agents/definitions/base.py` 中 `model_config()` 的调用
- 测试：`assistant2/tests/test_model_config.py`

**接口：**
- 产出：`ModelConfig(model: str = "deepseek-chat", base_url: str = "https://api.deepseek.com", parameters: dict[str, object] = {}, api_key_env: str = "MODEL_API_KEY")`。
- 产出（`agents/model_config.py`）：
  - `SETTINGS_FILE: Path`，即 `assistant2/agents.json`。
  - `load_settings(path: Path | None = None) -> dict[str, object]`，返回整个配置文件的内容。
  - `resolve_model_config(agent_id: str, *, default_model: str, default_base_url: str, settings: dict[str, object] | None = None) -> ModelConfig`。
  - `resolve_api_key(config: ModelConfig) -> str`。

- [ ] **Step 1：重写测试并确认失败。** 用下面的内容替换 `tests/test_model_config.py`，然后只运行这个文件。预期全部失败，原因是 `ModelConfig` 没有 `api_key_env` 字段，解析函数的签名也不对。

```python
import json

import pytest

from agents.definition import ModelConfig


DEFAULTS = {"default_model": "deepseek-chat", "default_base_url": "https://api.deepseek.com"}


def write_settings(tmp_path, monkeypatch, content):
    """把配置写进临时文件，并让解析函数读取这个文件。"""
    import agents.model_config

    path = tmp_path / "agents.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    monkeypatch.setattr(agents.model_config, "SETTINGS_FILE", path)


def test_a_missing_settings_file_gives_the_declared_defaults(tmp_path, monkeypatch):
    from agents.model_config import resolve_model_config

    write_settings(tmp_path, monkeypatch, {})
    monkeypatch.setattr("agents.model_config.SETTINGS_FILE", tmp_path / "missing.json")

    config = resolve_model_config("cli-assistant", **DEFAULTS)

    assert config == ModelConfig(model="deepseek-chat", base_url="https://api.deepseek.com")


def test_settings_in_the_file_override_the_declared_defaults(tmp_path, monkeypatch):
    from agents.model_config import resolve_model_config

    write_settings(tmp_path, monkeypatch, {"cli-assistant": {"model": "qwen-max", "base_url": "https://dashscope.example/v1"}})

    config = resolve_model_config("cli-assistant", **DEFAULTS)

    assert config.model == "qwen-max"
    assert config.base_url == "https://dashscope.example/v1"
    # 没有写的字段保持默认值。
    assert config.parameters == {}
    assert config.api_key_env == "MODEL_API_KEY"


def test_an_empty_section_gives_all_the_defaults(tmp_path, monkeypatch):
    from agents.model_config import resolve_model_config

    write_settings(tmp_path, monkeypatch, {"cli-assistant": {}})

    assert resolve_model_config("cli-assistant", **DEFAULTS) == ModelConfig()


def test_an_agent_missing_from_the_file_is_not_affected_by_other_sections(tmp_path, monkeypatch):
    from agents.model_config import resolve_model_config

    write_settings(tmp_path, monkeypatch, {"cron-assistant": {"model": "other-model"}})

    assert resolve_model_config("cli-assistant", **DEFAULTS) == ModelConfig()


def test_parameters_and_the_key_variable_come_from_the_file(tmp_path, monkeypatch):
    from agents.model_config import resolve_model_config

    write_settings(
        tmp_path, monkeypatch,
        {"cli-assistant": {"parameters": {"temperature": 0.3}, "api_key_env": "DASHSCOPE_API_KEY"}},
    )

    config = resolve_model_config("cli-assistant", **DEFAULTS)

    assert config.parameters == {"temperature": 0.3}
    assert config.api_key_env == "DASHSCOPE_API_KEY"


@pytest.mark.parametrize(
    "content, message",
    [
        ("{not json", "agents.json"),
        ("[1, 2]", "agents.json"),
        ({"cli-assistant": ["not", "an", "object"]}, "cli-assistant"),
        ({"cli-assistant": {"baseUrl": "https://example.invalid"}}, "cli-assistant.*baseUrl"),
        ({"cli-assistant": {"model": 42}}, "cli-assistant.*model"),
        ({"cli-assistant": {"parameters": [1, 2]}}, "cli-assistant.*parameters"),
        ({"cli-assistant": {"api_key_env": ""}}, "cli-assistant.*api_key_env"),
    ],
)
def test_invalid_settings_name_their_location(tmp_path, monkeypatch, content, message):
    from agents.model_config import resolve_model_config

    write_settings(tmp_path, monkeypatch, content)

    with pytest.raises(ValueError, match=message):
        resolve_model_config("cli-assistant", **DEFAULTS)


def test_the_api_key_is_read_from_the_configured_variable(monkeypatch):
    from agents.model_config import resolve_api_key

    monkeypatch.setenv("DASHSCOPE_API_KEY", "dashscope-key")

    assert resolve_api_key(ModelConfig(api_key_env="DASHSCOPE_API_KEY")) == "dashscope-key"


def test_a_missing_api_key_names_the_variable(monkeypatch):
    from agents.model_config import resolve_api_key

    monkeypatch.delenv("MODEL_API_KEY", raising=False)

    with pytest.raises(RuntimeError, match="MODEL_API_KEY"):
        resolve_api_key(ModelConfig())


def test_the_agent_class_supplies_its_declared_defaults(monkeypatch):
    import agents.model_config
    from agents.definitions.cli import CliAgent

    # 用例不依赖仓库里真实的配置文件。
    monkeypatch.setattr(agents.model_config, "SETTINGS_FILE", agents.model_config.SETTINGS_FILE.with_name("missing.json"))

    assert CliAgent.model_config() == ModelConfig(model="deepseek-chat", base_url="https://api.deepseek.com")
```

- [ ] **Step 2：给 `ModelConfig` 加上默认值。** 在 `agents/definition.py` 中，四个字段依次为 `model`、`base_url`、`parameters`、`api_key_env`，默认值分别为 `"deepseek-chat"`、`"https://api.deepseek.com"`、空字典、`"MODEL_API_KEY"`。
- [ ] **Step 3：重写 `agents/model_config.py`。** 模块说明写「读取 agents.json，把其中某个 Agent 的配置和类里的默认值合并成 ModelConfig」。

`load_settings` 在文件不存在时返回空字典。文件的内容用标准库 `json` 解析，不是合法的 JSON，或者最外层不是对象时，抛出 `ValueError`，消息写明文件路径。

`resolve_model_config` 先用传入的默认模型名和接口地址构造一个 `ModelConfig`，再取出文件里该 Agent 的一段。这一段不是对象时抛出 `ValueError`，消息写明 Agent 的标识。然后逐个字段合并：

- 字段名不在 `ModelConfig` 的四个字段里，抛出 `ValueError`，消息写明 Agent 的标识和字段名。
- `model`、`base_url`、`api_key_env` 必须是非空字符串，`parameters` 必须是对象，否则抛出 `ValueError`，消息写明 Agent 的标识和字段名。
- 通过检查后，用文件里的值替换默认值。

在合并的位置补一行中文注释，说明文件里写了的字段覆盖类里的默认值。

`resolve_api_key` 接收一个 `ModelConfig`，按它的 `api_key_env` 读取环境变量。没有设置或是空白时，抛出 `RuntimeError`，消息写明变量名。

- [ ] **Step 4：调整 `BaseAgent.model_config()`。** 调用方式不变，仍是 `resolve_model_config(cls.id, default_model=cls.model, default_base_url=cls.base_url)`。确认它不再引用被删除的函数。
- [ ] **Step 5：运行测试命令。** 预期 `tests/test_model_config.py` 的 13 个用例全部通过。`tests/test_builder.py` 中有 2 个用例失败，原因是它们还在使用环境变量和旧的密钥读取方式，任务 2 处理。其余用例通过。

### 任务 2：构建 Agent 时使用配置文件

**文件：**
- 新建：`assistant2/agents.json`
- 修改：`assistant2/agents/definitions/builder.py`
- 修改：`assistant2/tests/test_builder.py`、`tests/test_agent_definitions.py`

- [ ] **Step 1：新建配置文件。** `assistant2/agents.json` 的内容如下，与默认值相同，作为示例。

```json
{
  "cli-assistant": {
    "model": "deepseek-chat",
    "base_url": "https://api.deepseek.com"
  }
}
```

- [ ] **Step 2：改写 `tests/test_builder.py` 中的两个用例，并确认失败。**

```python
def test_the_model_client_is_created_from_the_settings_file(tmp_path, monkeypatch):
    import agents.model_config
    from agents.definitions.builder import build_agent
    from agents.definitions.cli import CliAgent
    from agents.environment import ShellAccess

    created = []
    settings = tmp_path / "agents.json"
    settings.write_text(
        '{"cli-assistant": {"model": "qwen-max", "base_url": "https://dashscope.example/v1",'
        ' "parameters": {"temperature": 0.2}, "api_key_env": "DASHSCOPE_API_KEY"}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(agents.model_config, "SETTINGS_FILE", settings)
    monkeypatch.setattr("agents.definitions.builder.load_environment", lambda: None)
    monkeypatch.setattr(
        "agents.definitions.builder.ChatOpenAI",
        lambda **kwargs: created.append(kwargs) or FakeModel(messages=iter([AIMessage(content="好的")])),
    )
    monkeypatch.setenv("DASHSCOPE_API_KEY", "dashscope-key")

    build_agent(CliAgent, shell_access=ShellAccess.OFF)

    assert created == [
        {
            "model": "qwen-max",
            "api_key": "dashscope-key",
            "base_url": "https://dashscope.example/v1",
            "temperature": 0.2,
        }
    ]


def test_without_a_model_key_the_error_names_the_variable(monkeypatch):
    from agents.definitions.builder import build_agent
    from agents.definitions.cli import CliAgent
    from agents.environment import ShellAccess

    monkeypatch.setattr("agents.definitions.builder.load_environment", lambda: None)
    monkeypatch.delenv("MODEL_API_KEY", raising=False)

    with pytest.raises(RuntimeError, match="MODEL_API_KEY"):
        build_agent(CliAgent, shell_access=ShellAccess.OFF)
```

只运行 `tests/test_builder.py`。预期这两个用例失败，原因是构建模块还在按 Agent 标识读取密钥。

- [ ] **Step 3：修改 `builder.py`。** 导入改为 `resolve_api_key` 的新用法不变，仍是 `from agents.model_config import resolve_api_key`。取密钥的一行改为 `resolve_api_key(model_config)`，即在取得 `model_config` 之后按其中指定的变量名读取。其余保持不变。在取密钥的位置保留中文注释，说明密钥只在这里读取，不写入 Agent 的注册信息。
- [ ] **Step 4：运行测试，确认通过。** 只运行 `tests/test_builder.py`。预期全部用例通过。
- [ ] **Step 5：清理 `tests/test_agent_definitions.py`。** 把自动生效的夹具里清理环境变量的循环，换成只清理 `MODEL_API_KEY` 一行。把“密钥不在注册信息里”的断言里设置的环境变量，从 `CLI_ASSISTANT_API_KEY` 换成 `MODEL_API_KEY`。只运行 `tests/test_agent_definitions.py`。预期全部用例通过。

### 任务 3：全量回归、清理与真实启动

**文件：** 无代码改动。

- [ ] **Step 1：确认旧的环境变量没有残留。** 在 `assistant2/` 下搜索 `ASSISTANT_MODEL`、`CLI_ASSISTANT_`、`MODEL_BASE_URL`、`MODEL_PARAMETERS`、`find_setting`、`setting_prefix`。预期代码和测试中没有任何匹配。
- [ ] **Step 2：运行测试命令。** 预期全部用例通过。记录通过的用例数。
- [ ] **Step 3：真实启动。** 在 `assistant2/` 运行 `printf '你好\n' | .venv/bin/python main.py`。预期输出 `Agent cli-assistant v1 已构建。下游尚未接入，请求未执行。`。这一步不调用模型。
- [ ] **Step 4：确认配置文件生效。** 把 `assistant2/agents.json` 里的 `model` 临时改为 `model-not-configured`，再次运行同一条命令，预期仍然输出构建成功的回执，因为构建 Agent 不调用模型。然后把这一项改回 `deepseek-chat`。这一步只证明配置文件被读取且格式正确，不证明模型名被使用，后者由任务 2 的测试覆盖。

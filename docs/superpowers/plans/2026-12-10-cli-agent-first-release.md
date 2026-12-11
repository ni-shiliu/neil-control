# Agent 定义层实施计划

> 执行本计划时使用 `superpowers:subagent-driven-development` 或 `superpowers:executing-plans`，按复选框记录进度。

**目标**

交付可独立验收的 Agent 定义层。它按来源选择一个确定的 Agent 配置版本，设置 `IncomingRequest.agent_ref`，再将该请求交给注入的接收函数。

**架构**

Agent 注册表管理定义和提示词版本。Agent 层入口在内部调用 LangChain Runnable 选择版本，随后绑定引用并提交请求。下游使用测试接收函数验收。

**技术栈**

Python 3.11 及以上、LangChain 1.5.3、`RunnableLambda`、`ChatPromptTemplate` 和 pytest。

**设计依据**

[Agent 定义层 Spec](../specs/2026-12-10-agent-definition-layer-design.md)

## 范围与交接

本次验收点是带准确 `agent_ref` 的请求成功交给下游接口。以测试配置装配一个 CLI 默认 Agent，模型、提示词、工具和 Skill 的实际配置内容按后续确认填入。

```mermaid
sequenceDiagram
    participant P as 感知层 input_dispatch
    participant A as Agent 定义层
    participant S as 注入的下游接收函数

    P->>A: submit(request)，agent_ref 为空
    Note over A: 内部调用 Runnable 查找并校验 Agent 版本
    alt 选择成功
        Note over A: 构造已填入 agent_ref 的请求副本
        A->>S: submit(request)
        S-->>A: 接收结果
        A-->>P: 接收结果
    else 选择失败
        A-->>P: 选择错误
    end
```

| 文件 | 职责 |
| --- | --- |
| `assistant2/common/contracts.py` | 在公共包中定义跨层版本引用 `AgentRef`。 |
| `assistant2/perception/inputs.py` | 给公共请求增加可选的 `agent_ref` 字段。 |
| `assistant2/agents/definition.py` | 定义可版本化的 Agent、模型、提示词和 Skill 配置。 |
| `assistant2/agents/catalog.py` | 校验和读取已登记定义，按版本构建提示词模板。 |
| `assistant2/agents/entry.py` | 选择并绑定 Agent，向注入的接收函数提交请求。 |
| `assistant2/tests/test_agent_catalog.py`、`assistant2/tests/test_agent_entry.py` | 验证配置、历史版本、请求交接和失败边界。 |

## 任务 1 定义配置并实现版本查找

- [x] **先添加注册表测试。** 对同一个 `agent_id` 提供 v1 和 v2。用确切引用分别读取两份配置，核对模型、工具能力、Skill 和提示词版本。用同一版本数据重新构造注册表后再次读取 v1。增加对重复版本和悬空提示词引用的拒绝测试，并确认固定系统提示词包含字面量花括号时可原样生成一条 `SystemMessage`。

```python
original = catalog.get(AgentRef("cli-assistant", "v1"))
updated = catalog.get(AgentRef("cli-assistant", "v2"))

assert original.skill_refs == (SkillRef("note-taking", "v1"),)
assert updated.skill_refs == (SkillRef("note-taking", "v2"),)
message, = catalog.load_prompt(original.prompt_ref).format_messages()
assert message.content == '按 JSON 输出，例如 {"ok": true}'
```

- [x] **验证预期失败。** 在 `assistant2/` 运行 `python3 -m pytest tests/test_agent_catalog.py -v`。预期旧代码因缺少配置或注册表接口而失败。
- [x] **定义公共类型和版本配置。** `AgentRef(agent_id: str, version: str)` 放在公共契约模块。给冻结的 `IncomingRequest` 添加 `agent_ref: AgentRef | None = None`。`AgentDefinition` 保存 `ref`、角色、`model_config`、`prompt_ref`、`knowledge_scopes`、`capabilities`、`skill_refs`、`middleware_refs` 和 `response_format_ref`。模型配置记录供应商、模型标识和参数。Skill 引用记录 `skill_id` 与版本。
- [x] **实现注册表。** `AgentCatalog` 接收已发布的定义、提示词版本和可选用版本。对版本引用进行唯一性检查，验证提示词引用可解析。`get(ref)` 按确切版本读取定义，`require_selectable(ref)` 验证该引用可用于新请求并返回它。`load_prompt(prompt_ref)` 读取固定版本正文，以 `SystemMessage` 和 `ChatPromptTemplate.from_messages` 构建模板。
- [x] **运行注册表测试。** 重复 `python3 -m pytest tests/test_agent_catalog.py -v`，核对全部通过。

## 任务 2 实现 Agent 选择和提交

- [x] **先添加交接测试。** 通过现有 `build_input_dispatcher()` 注入 Agent 层入口，以 `CliInput` 触发交接。验证接收函数获得一个补齐 `agent_ref` 的 `IncomingRequest`，原请求的文本、主体、来源、请求 ID 和时间沿用。另测未配置来源、缺失版本、停用版本，确认分别可识别且下游调用次数为零。输入文本中写入其他 Agent 名称时，选择仍按来源路由配置执行。
- [x] **验证预期失败。** 在 `assistant2/` 运行 `python3 -m pytest tests/test_agent_entry.py -v`，确认失败来自尚未实现的 Agent 层入口。
- [x] **实现 Runnable 和入口。** `build_agent_entry(*, catalog, routes, submit)` 返回 `Callable[[IncomingRequest[object]], Result]`。用两段 `RunnableLambda` 串联来源查找与版本校验。入口将 `agent_selector.invoke(request.source)` 的结果填入请求，再向注入的 `submit` 交付。下游的接收结果或异常沿调用链返回。

```python
agent_selector = RunnableLambda(select_candidate) | RunnableLambda(catalog.require_selectable)

def receive(request: IncomingRequest[object]) -> Result:
    selected_ref = agent_selector.invoke(request.source)
    bound_request = replace(request, agent_ref=selected_ref)
    return submit(bound_request)
```

- [x] **确认交接边界。** 测试收集实际转交的请求，断言下游只收到一个参数，且绑定仅发生在 Agent 定义层。

```python
entry = build_agent_entry(catalog=catalog, routes={"cli": ref}, submit=received.append)
dispatch = build_input_dispatcher(submit=entry)
dispatch(CliInput(text="  你好  ", principal_id="local:42"))
request, = received

assert request.agent_ref == ref
assert request.payload.text == "  你好  "
assert request.principal_id == "local:42"
```

- [x] **运行完整验收。** 在 `assistant2/` 使用含 LangChain 1.5.3 与 pytest 的 Python 环境运行 `python3 -m pytest tests -v`。核对 Agent 注册与交接测试和现有感知层测试全部通过。

## 任务 3 启动时装配系统默认 CLI Agent

任务 1 和任务 2 交付的 `configure_agent_entry()` 目前没有正式调用方，路由表和 `AgentCatalog` 只在测试里构造。直接启动 CLI 时，`receive()` 走未装配分支，请求不绑定版本。本任务在启动时构造 `AgentCatalog`，登记系统默认 Agent，并在感知层提交第一条请求之前完成装配。Task 与 Plan 层接入、模型调用和 `.env` 的读取都不在本次范围内。

本任务确定的配置如下。

| 项 | 值 |
| --- | --- |
| Agent 版本 | `AgentRef(agent_id="cli-assistant", version="v1")`，角色为 `CLI 对话助手` |
| 来源路由 | `{"cli": AgentRef(agent_id="cli-assistant", version="v1")}` |
| 系统提示词 | `PromptRef(prompt_id="cli-system", version="v1")`，正文为固定文本，不含模板变量 |
| 模型配置 | 供应商读环境变量 `ASSISTANT_MODEL_PROVIDER`，模型标识读 `ASSISTANT_MODEL_ID`。未设置或为空白时分别使用 `deepseek` 和 `deepseek-chat`。本任务只登记，不调用模型 |
| 临时下游 | Task 与 Plan 层接入前，`submit` 把绑定后的请求原样返回，终端把带 `agent_ref` 的请求显示为接收回执 |

| 文件 | 本次处理 |
| --- | --- |
| `assistant2/agents/default_agent.py` | 新建。保存系统默认 Agent 的定义、提示词和模型配置读取，并提供启动装配函数。 |
| `assistant2/perception/app.py` | 在构造分发器之前调用启动装配函数。 |
| `assistant2/tests/test_default_agent.py` | 新建。验证默认 Agent 的登记、模型配置读取和入口装配。 |
| `assistant2/tests/test_main.py` | 增加对启动后回执中 `agent_ref` 的断言。 |

下列测试命令都在 `assistant2/` 下执行。`assistant2/.venv` 含 LangChain 1.5.3 但没有 pytest，所以用 `uv` 的临时环境运行。

- [x] **Step 1: 写默认 Agent 的失败测试。** 新建 `tests/test_default_agent.py`。

```python
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from agents.definition import ModelConfig, PromptRef
from common.contracts import AgentRef
from perception.inputs import CliPayload, IncomingRequest


@pytest.fixture(autouse=True)
def isolated_entry_and_model_env(monkeypatch):
    # 用例结束后把接收入口恢复为未装配状态，并清除模型配置的环境变量。
    monkeypatch.setattr("agents.entry._configured_entry", None)
    for name in ("ASSISTANT_MODEL_PROVIDER", "ASSISTANT_MODEL_ID"):
        monkeypatch.delenv(name, raising=False)


def make_request():
    return IncomingRequest(
        source="cli",
        principal_id="local:42",
        request_id="default-001",
        received_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        payload=CliPayload(text="  你好  "),
    )


def test_default_catalog_registers_a_selectable_cli_agent_with_its_prompt():
    from agents.default_agent import (
        DEFAULT_AGENT_REF,
        DEFAULT_PROMPT_REF,
        DEFAULT_SYSTEM_PROMPT,
        build_default_catalog,
    )

    catalog = build_default_catalog()

    assert DEFAULT_AGENT_REF == AgentRef("cli-assistant", "v1")
    assert catalog.require_selectable(DEFAULT_AGENT_REF) == DEFAULT_AGENT_REF
    definition = catalog.get(DEFAULT_AGENT_REF)
    assert definition.role == "CLI 对话助手"
    assert definition.model_config == ModelConfig(provider="deepseek", model_id="deepseek-chat")
    assert definition.prompt_ref == DEFAULT_PROMPT_REF == PromptRef("cli-system", "v1")
    message, = catalog.load_prompt(definition.prompt_ref).format_messages()
    assert message.content == DEFAULT_SYSTEM_PROMPT


def test_model_config_reads_environment_and_uses_defaults_for_blank_values(monkeypatch):
    from agents.default_agent import load_model_config

    assert load_model_config() == ModelConfig(provider="deepseek", model_id="deepseek-chat")

    monkeypatch.setenv("ASSISTANT_MODEL_PROVIDER", "openai")
    monkeypatch.setenv("ASSISTANT_MODEL_ID", "gpt-4o-mini")
    assert load_model_config() == ModelConfig(provider="openai", model_id="gpt-4o-mini")

    monkeypatch.setenv("ASSISTANT_MODEL_ID", "  ")
    assert load_model_config() == ModelConfig(provider="openai", model_id="deepseek-chat")


def test_configured_entry_binds_the_default_agent_and_returns_the_bound_request():
    from agents.default_agent import DEFAULT_AGENT_REF, configure_default_agent_entry
    from agents.entry import receive

    request = make_request()
    configure_default_agent_entry()

    bound_request = receive(request)

    assert bound_request == replace(request, agent_ref=DEFAULT_AGENT_REF)
    assert request.agent_ref is None


def test_source_without_a_route_is_rejected_instead_of_using_the_default_agent():
    from agents.default_agent import configure_default_agent_entry
    from agents.entry import AgentSourceNotConfiguredError, receive

    configure_default_agent_entry()

    with pytest.raises(AgentSourceNotConfiguredError):
        receive(replace(make_request(), source="cron"))
```

- [x] **Step 2: 运行测试，确认失败。**

运行: `uv run --no-project --isolated --python '>=3.11' --with 'langchain==1.5.3' --with pytest python -m pytest tests/test_default_agent.py -v`

预期: 4 个用例全部失败，错误为 `ModuleNotFoundError: No module named 'agents.default_agent'`。

- [x] **Step 3: 实现 `agents/default_agent.py`。** 模块说明写「系统默认 Agent 的定义、模型配置读取和启动装配」。

常量按上方配置表定义：`DEFAULT_AGENT_ID`、`DEFAULT_AGENT_VERSION`、`DEFAULT_AGENT_REF`、`DEFAULT_AGENT_ROLE`、`DEFAULT_PROMPT_REF`、`DEFAULT_SYSTEM_PROMPT`、`DEFAULT_MODEL_PROVIDER`、`DEFAULT_MODEL_ID`、`MODEL_PROVIDER_ENV`、`MODEL_ID_ENV`。`DEFAULT_SYSTEM_PROMPT` 的正文由实现者撰写，要求是一条面向命令行对话的中文系统指令。

四个函数的签名和职责如下，函数体由签名和测试确定。

| 函数 | 职责 |
| --- | --- |
| `load_model_config() -> ModelConfig` | 从环境变量读取供应商和模型标识，值去掉首尾空白后为空时取默认值。 |
| `build_default_catalog() -> AgentCatalog` | 登记默认 Agent 定义和它的系统提示词，并把 `DEFAULT_AGENT_REF` 列为可选用。 |
| `accept_bound_request(request: IncomingRequest[object]) -> IncomingRequest[object]` | 临时下游。原样返回已绑定版本的请求，文档字符串注明 Task 与 Plan 层接入后替换。 |
| `configure_default_agent_entry() -> None` | 调用 `configure_agent_entry`，传入 `build_default_catalog()`、来源 `"cli"` 到 `DEFAULT_AGENT_REF` 的路由和 `accept_bound_request`。 |

在读取环境变量和临时下游的位置各补一行中文注释，说明执行时机。

- [x] **Step 4: 运行测试，确认通过。**

运行: `uv run --no-project --isolated --python '>=3.11' --with 'langchain==1.5.3' --with pytest python -m pytest tests/test_default_agent.py -v`

预期: 4 个用例全部通过。

- [x] **Step 5: 写启动回执的失败断言。** 在 `tests/test_main.py` 的 `test_main_reads_cli_input_and_displays_the_normalized_request` 末尾增加一行。

```python
    assert "agent_ref=AgentRef(agent_id='cli-assistant', version='v1')" in completed.stdout
```

- [x] **Step 6: 运行测试，确认失败。**

运行: `uv run --no-project --isolated --python '>=3.11' --with 'langchain==1.5.3' --with pytest python -m pytest tests/test_main.py -v`

预期: 失败，标准输出中的回执仍是 `agent_ref=None`。

- [x] **Step 7: 在启动流程中接入装配。** 修改 `perception/app.py` 的 `run()`。导入 `configure_default_agent_entry`，在 `build_cli_adapter(...)` 之前调用它，并补一行中文注释，说明必须在感知层提交第一条请求之前完成装配。`dispatch = build_input_dispatcher(submit=receive)` 保持不变。

- [x] **Step 8: 运行测试，确认通过。**

运行: `uv run --no-project --isolated --python '>=3.11' --with 'langchain==1.5.3' --with pytest python -m pytest tests/test_main.py -v`

预期: 通过。

- [x] **Step 9: 用真实启动命令验证。** 在 `assistant2/` 运行下列命令。

```bash
printf '  你好  \n' | .venv/bin/python main.py
```

预期: 标准输出先出现 `感知层 CLI 已启动`，随后一行的回执以 `payload=CliPayload(text='  你好  '), agent_ref=AgentRef(agent_id='cli-assistant', version='v1'))` 结尾，标准错误为空。

- [ ] **Step 10: 运行完整回归并提交。** 回归已通过（28 个用例）。提交未执行：`assistant2/` 整个目录尚未纳入版本控制，只提交本任务的 4 个文件会得到一个缺少依赖、无法运行的提交。经确认，本次改动暂不提交，保留在工作区。

### 任务 3 调整：Agent 按类定义，由 `receive()` 首次调用时载入

经确认，任务 3 的最终实现与上面的步骤不同，以下说明为准。

- **Agent 按类定义。** `agents/definitions/base.py` 的 `BaseAgent` 是配置基类，子类用类属性声明 `id`、`version`、`role`、`sources`、模型和 `system_prompt`。`agents/definitions/cli.py` 的 `CliAgent` 是目前唯一的 Agent，来源为 `cli`。缺少必要声明的子类在定义时抛出 `TypeError`。
- **扫描目录自动发现。** `agents/definitions/__init__.py` 的 `discover_agents()` 导入该目录下每个模块并收集其中的 Agent 类。`load_agents()` 把全部 Agent 载入内存，返回 `AgentCatalog` 和「来源到 `AgentRef`」的路由表。两个 Agent 声明同一个来源时抛出 `ValueError`。新增 Agent 只需在该目录下加一个文件。
- **载入时机。** `perception/app.py` 保持原样。`agents/entry.py` 的 `receive()` 在首次被调用时调用 `configure_agents_entry()`，之后的请求直接查内存中的路由表。导入写在函数内部，避免与 `definitions` 循环导入。原先“未装配时把请求原样返回”的分支已删除。
- **模型配置。** 类里的 `model_provider`、`model_id` 是默认值，环境变量 `ASSISTANT_MODEL_PROVIDER`、`ASSISTANT_MODEL_ID` 设置后对所有 Agent 生效，空白值视为未设置。
- **提示词标识。** 按规则由 Agent 标识派生，为 `cli-assistant-system`，不再使用 `cli-system`。
- **文件变化。** 新增 `agents/definitions/` 下的三个文件和 `tests/test_agent_definitions.py`（8 个用例）。`agents/default_agent.py` 和 `tests/test_default_agent.py` 已删除，`tests/test_main.py` 的回执断言不变。全量回归共 32 个用例。
- `2026-12-10-perception-agent-handoff.md` 中对应的回执行为说明不再适用。改动暂不提交，保留在工作区。

运行: `uv run --no-project --isolated --python '>=3.11' --with 'langchain==1.5.3' --with pytest python -m pytest tests -v`

预期: 原有 24 个用例和新增 4 个用例共 28 个全部通过。

```bash
git add assistant2/agents/default_agent.py assistant2/perception/app.py assistant2/tests/test_default_agent.py assistant2/tests/test_main.py
git commit -m "build(agents): 启动时装配系统默认 CLI Agent"
```

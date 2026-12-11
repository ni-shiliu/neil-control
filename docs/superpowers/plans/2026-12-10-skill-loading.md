# Skill 加载实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**目标：** 让 CLI Agent 用 Deep Agents 加载项目目录和个人目录里的第三方 skill，并在终端显示模型回复。命令执行由配置项 `SHELL_ACCESS` 控制。

**架构：** Agent 层在 `receive()` 首次被调用时载入 Agent 类。请求进来后，按绑定的版本找到 Agent 类，用 Deep Agents 构建可运行的 Agent 并运行，返回模型回复。skill 目录挂载为 Deep Agents 的文件后端，构建时作为来源传入。`confirm` 状态下，命令执行前暂停，由终端里的审批函数决定批准或拒绝。

**技术栈：** Python 3.11 及以上、LangChain 1.5.3、`deepagents` 0.7.48、pytest、`python-dotenv`。

**设计依据：** [Skill 加载设计](../specs/2026-12-10-skill-loading-design.md)

## 全局约束

- 测试命令统一为下面这条，在 `assistant2/` 下执行，下文记作「测试命令」。

```bash
uv run --no-project --isolated --python '>=3.11' --with 'langchain==1.5.3' --with 'deepagents==0.7.48' --with python-dotenv --with pytest python -m pytest tests -v
```

- 自动测试不调用真实模型，不访问网络，不执行会改动本机的命令。模型用测试替身，命令只用 `echo` 或在临时目录里创建文件。
- 不读取、不输出 `assistant2/.env` 的内容，也不自动修改这个文件。
- 按已确认的决定，改动留在工作区，不提交。
- 代码遵循 `AGENTS.md`：四个空格缩进，常量用 `UPPER_CASE`，启动步骤和跨层调用旁补简短中文注释。

## 文件结构

| 文件 | 职责 | 处理 |
| --- | --- | --- |
| `assistant2/agents/environment.py` | 读取 `.env`，解析 `SHELL_ACCESS`。 | 新建 |
| `assistant2/agents/skill_sources.py` | 确定 skill 目录，把它们挂载为文件后端。 | 新建 |
| `assistant2/agents/approval.py` | 在终端显示待执行的命令并取得批准或拒绝。 | 新建 |
| `assistant2/agents/definitions/builder.py` | 用 Agent 类的配置和 Deep Agents 构建可运行的 Agent。 | 新建 |
| `assistant2/agents/definitions/__init__.py` | 运行 Agent、处理命令审批、缓存构建结果。 | 修改 |
| `assistant2/tests/fake_model.py` | 测试用的假模型，记录收到的消息并按预设内容回复。 | 新建 |
| `assistant2/tests/test_environment.py`、`test_skill_sources.py`、`test_builder.py`、`test_agent_run.py` | 各模块的测试。 | 新建 |
| `assistant2/tests/test_main.py` | 启动测试不再触发模型调用。 | 修改 |

`agents/entry.py`、`perception/` 下的文件和 `agents/definitions/base.py`、`cli.py` 不改动。

## 审查关注点

以下是测试没有直接覆盖、但使用者最可能遇到的情况。每一条都由括号里标注的任务补上测试。

- `SHELL_ACCESS` 写了无效的取值，例如 `yes`，应当在构建 Agent 时得到写明可用取值的错误，而不是悄悄按默认值运行。（任务 2）
- 个人目录 `~/.agents/skills/` 不存在，项目里也没有 skill 时，程序应当正常启动和对话。（任务 3）
- 使用者在审批时拒绝了命令，命令不得执行，Agent 应当收到说明并继续给出回复。（任务 5）
- 模型返回由多个文本段组成的回复，终端应当显示拼接后的完整文字。（任务 5）
- 没有配置模型密钥时，应当得到写明变量名的错误。（任务 4）

---

### 任务 1：安装 Deep Agents

**文件：**
- 修改：`assistant2/.venv`（安装依赖）

- [x] **Step 1：记录安装前的基线。** 在 `assistant2/` 运行测试命令。预期 32 个用例全部通过。
- [x] **Step 2：安装依赖。**

运行：`uv pip install --python .venv/bin/python 'deepagents==0.7.48'`

预期：安装成功，输出中没有错误。

- [x] **Step 3：确认版本。** 在 `assistant2/` 运行 `.venv/bin/python -c "from importlib.metadata import version; print({p: version(p) for p in ('deepagents', 'langchain', 'langchain-core', 'langgraph')})"`。

预期：`deepagents` 为 `0.7.48`，`langchain` 为 `1.5.3`，`langchain-core` 为 `1.9.3`。若 LangChain 的版本被改变，停止并报告，不要继续后面的任务。

- [x] **Step 4：再次运行测试命令。** 预期 32 个用例全部通过，说明新依赖没有影响现有代码。

### 任务 2：读取配置

**文件：**
- 新建：`assistant2/agents/environment.py`
- 测试：`assistant2/tests/test_environment.py`

**接口：**
- 产出：`ShellAccess`（枚举，成员 `OFF`、`CONFIRM`、`AUTO`）、`SHELL_ACCESS_ENV = "SHELL_ACCESS"`、`parse_shell_access(value: str | None) -> ShellAccess`、`load_environment(env_file: Path = ENV_FILE) -> None`，其中 `ENV_FILE` 是 `assistant2/.env` 的路径。

- [x] **Step 1：写失败的测试。** 新建 `tests/test_environment.py`。

```python
import os
from pathlib import Path

import pytest


def test_shell_access_defaults_to_off_when_not_set():
    from agents.environment import ShellAccess, parse_shell_access

    assert parse_shell_access(None) is ShellAccess.OFF
    assert parse_shell_access("   ") is ShellAccess.OFF


@pytest.mark.parametrize("value", ["off", "confirm", "auto", " AUTO "])
def test_shell_access_reads_the_configured_value(value):
    from agents.environment import ShellAccess, parse_shell_access

    assert parse_shell_access(value) is ShellAccess(value.strip().lower())


def test_invalid_shell_access_names_the_allowed_values():
    from agents.environment import parse_shell_access

    with pytest.raises(ValueError, match="SHELL_ACCESS.*off.*confirm.*auto"):
        parse_shell_access("yes")


def test_load_environment_reads_the_env_file(tmp_path, monkeypatch):
    from agents.environment import load_environment

    env_file = tmp_path / ".env"
    env_file.write_text("PROBE_FROM_ENV_FILE=loaded\n", encoding="utf-8")
    monkeypatch.delenv("PROBE_FROM_ENV_FILE", raising=False)

    load_environment(env_file)

    assert os.environ["PROBE_FROM_ENV_FILE"] == "loaded"


def test_load_environment_ignores_a_missing_env_file(tmp_path):
    from agents.environment import load_environment

    load_environment(tmp_path / ".env")
```

- [x] **Step 2：运行测试，确认失败。** 在测试命令末尾把 `tests -v` 换成 `tests/test_environment.py -v` 后运行。预期 8 个用例全部失败，错误为 `ModuleNotFoundError: No module named 'agents.environment'`。
- [x] **Step 3：实现 `agents/environment.py`。** 模块说明写「读取运行 Agent 所需的环境配置」。

`ShellAccess` 的三个成员值分别为 `"off"`、`"confirm"`、`"auto"`。`parse_shell_access` 把取值去掉首尾空白并转为小写后匹配，空白或未设置对应 `OFF`，其余抛出 `ValueError`，消息写明 `SHELL_ACCESS` 只能取 `off`、`confirm`、`auto`。

`load_environment` 在函数内部导入 `dotenv` 并调用 `load_dotenv(env_file)`，不覆盖已经存在的环境变量。文件不存在时不做任何事。在导入处补一行中文注释，说明只在构建真实模型时才需要这个库。

- [x] **Step 4：运行测试，确认通过。** 同 Step 2 的命令。预期 8 个用例全部通过。

### 任务 3：挂载 skill 目录

**文件：**
- 新建：`assistant2/agents/skill_sources.py`
- 测试：`assistant2/tests/test_skill_sources.py`

**接口：**
- 产出：`PERSONAL_SKILLS_DIR: Path`（`~/.agents/skills`）、`PROJECT_SKILLS_DIR: Path`（仓库根目录下的 `skills`）、`PERSONAL_SKILLS_MOUNT = "/skills/personal/"`、`PROJECT_SKILLS_MOUNT = "/skills/project/"`、`skill_directories(*, project_dir: Path = PROJECT_SKILLS_DIR, personal_dir: Path = PERSONAL_SKILLS_DIR) -> list[tuple[str, Path]]`、`build_skill_backend(directories: list[tuple[str, Path]], *, default=None) -> CompositeBackend`。

- [x] **Step 1：写失败的测试。** 新建 `tests/test_skill_sources.py`。

```python
import pytest


def make_skill(directory, name):
    skill = directory / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name} 的说明。\n---\n\n{name} 的正文。\n", encoding="utf-8")


def test_skill_directories_lists_the_personal_directory_before_the_project_directory(tmp_path):
    from agents.skill_sources import PERSONAL_SKILLS_MOUNT, PROJECT_SKILLS_MOUNT, skill_directories

    project, personal = tmp_path / "project", tmp_path / "personal"
    make_skill(project, "project-skill")
    make_skill(personal, "personal-skill")

    assert skill_directories(project_dir=project, personal_dir=personal) == [
        (PERSONAL_SKILLS_MOUNT, personal),
        (PROJECT_SKILLS_MOUNT, project),
    ]


def test_a_missing_directory_is_left_out_and_no_directories_is_allowed(tmp_path):
    from agents.skill_sources import PROJECT_SKILLS_MOUNT, skill_directories

    project = tmp_path / "project"
    make_skill(project, "project-skill")

    assert skill_directories(project_dir=project, personal_dir=tmp_path / "missing") == [
        (PROJECT_SKILLS_MOUNT, project)
    ]
    assert skill_directories(project_dir=tmp_path / "missing", personal_dir=tmp_path / "missing") == []


def test_skill_backend_reads_each_skill_from_its_own_directory(tmp_path):
    from agents.skill_sources import build_skill_backend, skill_directories

    project, personal = tmp_path / "project", tmp_path / "personal"
    make_skill(project, "project-skill")
    make_skill(personal, "personal-skill")

    backend = build_skill_backend(skill_directories(project_dir=project, personal_dir=personal))

    project_text = backend.read_file("/skills/project/project-skill/SKILL.md")
    personal_text = backend.read_file("/skills/personal/personal-skill/SKILL.md")
    assert "project-skill 的正文。" in str(project_text)
    assert "personal-skill 的正文。" in str(personal_text)
```

- [x] **Step 2：运行测试，确认失败。** 只运行 `tests/test_skill_sources.py`。预期 3 个用例失败，错误为缺少模块 `agents.skill_sources`。
- [x] **Step 3：实现 `agents/skill_sources.py`。** 模块说明写「确定 skill 目录，并把它们挂载为 Deep Agents 的文件后端」。

`PROJECT_SKILLS_DIR` 由本文件的位置推出仓库根目录：`Path(__file__).resolve().parents[2] / "skills"`。`skill_directories` 只返回存在的目录，个人目录在前，项目目录在后，这样同名时项目目录的版本生效。

`build_skill_backend` 为每个目录建一条路由，把挂载路径对应到 `FilesystemBackend(root_dir=str(directory))`，`default` 未传入时用 `StateBackend()`，返回 `CompositeBackend(default=default, routes=路由表)`。在返回前补一行中文注释，说明挂载路径的前缀由框架去掉，后端的根目录就是对应的 skill 目录。

- [x] **Step 4：运行测试，确认通过。** 只运行 `tests/test_skill_sources.py`。预期 3 个用例全部通过。

### 任务 4：构建可运行的 Agent

**文件：**
- 新建：`assistant2/agents/definitions/builder.py`
- 新建：`assistant2/tests/fake_model.py`
- 测试：`assistant2/tests/test_builder.py`

**接口：**
- 使用：任务 2 的 `ShellAccess`、`load_environment`，任务 3 的 `skill_directories`、`build_skill_backend`，`BaseAgent` 的 `id`、`system_prompt`、`model_provider`、`model_id`、`model_config()`。
- 产出：`WORK_DIR: Path`（仓库根目录）、`build_agent(agent_class: type[BaseAgent], *, shell_access: ShellAccess, model: BaseChatModel | None = None) -> CompiledStateGraph`。

- [x] **Step 1：写测试用的假模型。** 新建 `tests/fake_model.py`。

```python
from typing import Any

from langchain_core.language_models import fake_chat_models
from langchain_core.messages import AIMessage


class FakeModel(fake_chat_models.GenericFakeChatModel):
    """按给定顺序回复，并记录绑定过的工具名和第一次收到的消息。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.bound_tools: list[str] = []
        self.first_messages: list[Any] = []
        self.message_counts: list[int] = []

    def bind_tools(self, tools: Any, **kwargs: Any) -> "FakeModel":
        self.bound_tools = [tool["name"] if isinstance(tool, dict) else tool.name for tool in tools]
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.message_counts.append(len(messages))
        if not self.first_messages:
            self.first_messages = list(messages)
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def tool_call(name: str, args: dict, call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def text_of(content) -> str:
    """消息内容可以是字符串，也可以是由多个文本段组成的列表。"""
    if isinstance(content, str):
        return content
    return "".join(part.get("text", "") for part in content)


def reply_text(result: dict) -> str:
    return text_of(result["messages"][-1].content)
```

- [x] **Step 2：写失败的测试。** 新建 `tests/test_builder.py`。

```python
import pytest
from langchain_core.messages import AIMessage
from langgraph.types import Command

from fake_model import FakeModel, reply_text, text_of, tool_call


def build(replies, shell_access):
    from agents.definitions.cli import CliAgent
    from agents.definitions.builder import build_agent
    from agents.environment import ShellAccess

    model = FakeModel(messages=iter(replies))
    return build_agent(CliAgent, shell_access=ShellAccess[shell_access], model=model), model


def run(agent, text="你好"):
    return agent.invoke({"messages": [{"role": "user", "content": text}]}, config={"configurable": {"thread_id": "t"}})


def system_prompt(model):
    return text_of(model.first_messages[0].content)


def test_without_shell_access_the_agent_lists_skills_but_cannot_run_commands():
    agent, model = build([AIMessage(content="你好，有什么可以帮你？")], "OFF")

    run(agent)

    # 启动时只列出 skill 的名称和描述，不包含 SKILL.md 的正文。
    assert "music-control" in system_prompt(model)
    assert "execute" not in model.bound_tools
    assert "read_file" in model.bound_tools


def test_the_agent_uses_the_system_prompt_declared_in_the_class():
    from agents.definitions.cli import CliAgent

    agent, model = build([AIMessage(content="好的")], "OFF")

    run(agent)

    assert CliAgent.system_prompt in system_prompt(model)


def test_in_confirm_mode_a_command_waits_for_approval():
    agent, _ = build([tool_call("execute", {"command": "echo approved-output"}, "c1"), AIMessage(content="完成")], "CONFIRM")

    result = run(agent)

    request = result["__interrupt__"][0].value["action_requests"][0]
    assert request["args"]["command"] == "echo approved-output"
    resumed = agent.invoke(Command(resume={"decisions": [{"type": "approve"}]}), config={"configurable": {"thread_id": "t"}})
    tool_messages = [message for message in resumed["messages"] if message.type == "tool"]
    assert any("approved-output" in str(message.content) for message in tool_messages)


def test_in_confirm_mode_a_rejected_command_is_not_executed(tmp_path):
    marker = tmp_path / "marker"
    agent, _ = build([tool_call("execute", {"command": f"touch {marker}"}, "c1"), AIMessage(content="好的，不执行。")], "CONFIRM")
    config = {"configurable": {"thread_id": "t"}}

    result = run(agent)
    resumed = agent.invoke(Command(resume={"decisions": [{"type": "reject"}]}), config=config)

    assert not marker.exists()
    assert any("rejected" in str(message.content) for message in resumed["messages"] if message.type == "tool")
    assert reply_text(resumed) == "好的，不执行。"


def test_in_auto_mode_a_command_runs_without_asking():
    agent, _ = build([tool_call("execute", {"command": "echo auto-output"}, "c1"), AIMessage(content="完成")], "AUTO")

    result = run(agent)

    assert "__interrupt__" not in result
    assert any("auto-output" in str(message.content) for message in result["messages"] if message.type == "tool")


def test_inputs_in_the_same_thread_share_one_conversation():
    agent, model = build([AIMessage(content="第一句回复"), AIMessage(content="第二句回复")], "OFF")
    config = {"configurable": {"thread_id": "same"}}

    agent.invoke({"messages": [{"role": "user", "content": "第一句"}]}, config=config)
    agent.invoke({"messages": [{"role": "user", "content": "第二句"}]}, config=config)

    # 第二次调用时，模型看到的消息从 2 条增加到 4 条，说明前面的对话被保留。
    assert model.message_counts == [2, 4]


def test_without_a_model_key_the_error_names_the_variable(monkeypatch):
    from agents.definitions.cli import CliAgent
    from agents.definitions.builder import build_agent
    from agents.environment import ShellAccess

    monkeypatch.setattr("agents.definitions.builder.load_environment", lambda: None)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    with pytest.raises(RuntimeError, match="DEEPSEEK_API_KEY"):
        build_agent(CliAgent, shell_access=ShellAccess.OFF)
```

- [x] **Step 3：运行测试，确认失败。** 只运行 `tests/test_builder.py`。预期 7 个用例全部失败，错误为缺少模块 `agents.definitions.builder`。
- [x] **Step 4：实现 `agents/definitions/builder.py`。** 模块说明写「用 Agent 类的配置和 Deep Agents 构建可运行的 Agent」。

`WORK_DIR` 由本文件的位置推出仓库根目录：`Path(__file__).resolve().parents[3]`。

`build_agent` 按下面的顺序构建：

1. `model` 未传入时，调用 `load_environment()`，检查环境变量 `"<供应商大写>_API_KEY"`，缺少时抛出 `RuntimeError`，消息写明变量名，然后用 `init_chat_model(agent_class.model_id, model_provider=agent_class.model_provider)` 创建模型。
2. 取 `skill_directories()`。`shell_access` 为 `OFF` 时后端由 `build_skill_backend(directories)` 生成；为 `CONFIRM` 或 `AUTO` 时，默认后端改为 `LocalShellBackend(root_dir=str(WORK_DIR), virtual_mode=True, env={"PATH": os.environ["PATH"]})`，再传给 `build_skill_backend`。
3. 调用 `create_deep_agent`，传入 `model`、`system_prompt=agent_class.system_prompt`、`name=agent_class.id`、`backend`、`checkpointer=InMemorySaver()`。有 skill 目录时传入 `skills=[挂载路径, ...]`。`shell_access` 为 `CONFIRM` 时传入 `interrupt_on={"execute": True}`。

在创建模型的位置补一行中文注释，说明密钥来自 `.env`；在启用本机命令的位置补一行中文注释，说明命令以当前用户身份执行、没有隔离。

- [x] **Step 5：运行测试，确认通过。** 只运行 `tests/test_builder.py`。预期 7 个用例全部通过。

### 任务 5：运行 Agent 并处理命令审批

**文件：**
- 新建：`assistant2/agents/approval.py`
- 修改：`assistant2/agents/definitions/__init__.py`
- 测试：`assistant2/tests/test_agent_run.py`

**接口：**
- 使用：任务 4 的 `build_agent`，任务 2 的 `parse_shell_access`、`SHELL_ACCESS_ENV`，现有的 `discover_agents`、`load_agents`、`configure_agent_entry`。
- 产出：`ask_approval_in_terminal(command: str) -> bool`、`configure_agents_entry(*, approve_command: Callable[[str], bool] | None = None) -> None`、`run_agent(request: IncomingRequest[object]) -> str`。

- [x] **Step 1：写失败的测试。** 新建 `tests/test_agent_run.py`。

```python
from datetime import UTC, datetime

import pytest
from langchain_core.messages import AIMessage

from common.contracts import AgentRef
from perception.inputs import CliPayload, IncomingRequest


class FakeRuntime:
    """第一次调用暂停等待审批，之后的调用返回一条回复。"""

    def __init__(self, command):
        self.command = command
        self.calls = []
        self.replies = 0

    def invoke(self, value, config=None):
        self.calls.append((value, config))
        if len(self.calls) == 1:
            action = {"name": "execute", "args": {"command": self.command}}
            return {"__interrupt__": [type("Interrupt", (), {"value": {"action_requests": [action]}})()], "messages": []}
        self.replies += 1
        content = [{"type": "text", "text": "命令"}, {"type": "text", "text": "已执行。"}]
        return {"messages": [AIMessage(content=content)]}


@pytest.fixture(autouse=True)
def isolated_entry(monkeypatch):
    import agents.definitions

    # 用例结束后把接收入口和已构建的 Agent 恢复为初始状态。
    monkeypatch.setattr("agents.entry._configured_entry", None)
    monkeypatch.setattr(agents.definitions, "_runtimes", {})
    monkeypatch.delenv("SHELL_ACCESS", raising=False)


def make_request(text="播放周杰伦"):
    return IncomingRequest(
        source="cli",
        principal_id="local:42",
        request_id="request-001",
        received_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        payload=CliPayload(text=text),
        agent_ref=AgentRef("cli-assistant", "v1"),
    )


def use_fake_runtime(monkeypatch, command="music_cli.py play"):
    runtime = FakeRuntime(command)
    built = []

    def fake_build(agent_class, *, shell_access):
        built.append((agent_class.id, shell_access))
        return runtime

    # 接收入口通过包里的这个名字构建 Agent，替换它就不会调用真实模型。
    monkeypatch.setattr("agents.definitions.build_agent", fake_build)
    return runtime, built


def test_an_approved_command_is_executed(monkeypatch):
    from agents.definitions import configure_agents_entry
    from agents.entry import receive

    runtime, _ = use_fake_runtime(monkeypatch)
    decisions = []
    configure_agents_entry(approve_command=lambda command: decisions.append(command) or True)

    assert receive(make_request()) == "命令已执行。"
    assert decisions == ["music_cli.py play"]
    value, config = runtime.calls[0]
    assert value["messages"][0]["content"] == "播放周杰伦"
    assert config["configurable"]["thread_id"] == "cli:local:42"
    assert runtime.calls[1][0].resume == {"decisions": [{"type": "approve"}]}


def test_a_rejected_command_is_not_approved(monkeypatch):
    from agents.definitions import configure_agents_entry
    from agents.entry import receive

    runtime, _ = use_fake_runtime(monkeypatch)
    configure_agents_entry(approve_command=lambda command: False)

    assert receive(make_request()) == "命令已执行。"
    assert runtime.calls[1][0].resume == {"decisions": [{"type": "reject"}]}


def test_the_agent_is_built_once_and_uses_the_configured_shell_access(monkeypatch):
    from agents.definitions import configure_agents_entry
    from agents.entry import receive
    from agents.environment import ShellAccess

    _, built = use_fake_runtime(monkeypatch)
    monkeypatch.setenv("SHELL_ACCESS", "confirm")
    configure_agents_entry(approve_command=lambda command: True)

    receive(make_request("第一条"))
    receive(make_request("第二条"))

    assert built == [("cli-assistant", ShellAccess.CONFIRM)]


def test_ask_approval_reads_y_or_n_and_repeats_other_answers(monkeypatch):
    from agents.approval import ask_approval_in_terminal

    answers = iter(["maybe", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

    assert ask_approval_in_terminal("echo hi") is True
```

- [x] **Step 2：运行测试，确认失败。** 只运行 `tests/test_agent_run.py`。预期用例失败，原因是 `agents.definitions` 没有 `run_agent`，或 `configure_agents_entry` 不接受 `approve_command`，或缺少模块 `agents.approval`。
- [x] **Step 3：实现 `agents/approval.py`。** 模块说明写「在终端显示待执行的命令并取得使用者的决定」。

`ask_approval_in_terminal` 先打印一行提示和命令内容，再用 `input` 读取回答，只接受 `y` 和 `n`，其余回答重复询问。回答不区分大小写并去掉首尾空白。

- [x] **Step 4：修改 `agents/definitions/__init__.py`。**

删除 `accept_bound_request`。新增模块变量 `_runtimes: dict[AgentRef, CompiledStateGraph] = {}` 和 `_approve_command`，后者初始值是 `ask_approval_in_terminal`。

`configure_agents_entry` 接受 `approve_command`，为空时用默认的终端审批函数。它先清空 `_runtimes`，再照旧载入 Agent 类，把 `submit` 换成 `run_agent`。

`run_agent` 的步骤：

1. 按 `request.agent_ref` 在 `discover_agents()` 的结果里找到对应的 Agent 类。
2. 该版本还没有构建过时，用 `build_agent(agent_class, shell_access=parse_shell_access(os.environ.get(SHELL_ACCESS_ENV)))` 构建并保存到 `_runtimes`。
3. 用 `{"configurable": {"thread_id": f"cli:{request.principal_id}"}}` 作为配置，把 `request.payload.text` 作为用户消息运行 Agent。
4. 结果里有 `__interrupt__` 时，对其中每个待执行的命令调用 `_approve_command`，把结果组成决定列表，用 `Command(resume={"decisions": 决定列表})` 再次运行，直到不再暂停。
5. 把最后一条消息的内容转成文字返回：内容是字符串时直接返回，是列表时把其中各段的文字拼接起来。

在缓存构建结果的位置补一行中文注释，说明同一个 Agent 版本只构建一次；在处理暂停的位置补一行中文注释，说明批准和拒绝的取值。

- [x] **Step 5：运行测试，确认通过。** 只运行 `tests/test_agent_run.py`。预期全部用例通过。
- [x] **Step 6：改写启动测试，避免在测试中调用真实模型。** 修改 `tests/test_main.py`：把 `test_main_reads_cli_input_and_displays_the_normalized_request` 改名为 `test_main_starts_without_sending_any_input`，把 `input="  你好  \n"` 改为 `input=""`，删除对 `IncomingRequest(`、`CliPayload`、`source='cli'`、`principal_id` 和 `agent_ref` 的断言，只保留下列两条。这样启动测试不发送任何输入，不会触发模型调用。

```python
    assert completed.returncode == 0, completed.stderr
    assert "感知层 CLI 已启动" in completed.stdout
```

- [x] **Step 7：运行全部测试。** 运行测试命令。预期全部用例通过。

### 任务 6：真实启动验证

**文件：** 无代码改动。

- [x] **Step 1：真实启动，确认模型回复。** 在 `assistant2/` 运行 `printf '你好\n' | .venv/bin/python main.py`。

预期：先输出 `感知层 CLI 已启动`，随后输出模型生成的回复文字，输出中不再出现 `IncomingRequest(`。这一步会调用一次真实的模型。如果报错，把错误原文记录下来，不要修改代码去绕过。

- [ ] **Step 2：交给使用者验证 skill。** 以下验证会播放音乐或执行本机命令，由使用者决定是否执行，不在自动验证范围内。

| 设置 | 输入 | 预期 |
| --- | --- | --- |
| 不设置 `SHELL_ACCESS` | `播放周杰伦` | Agent 读取 `music-control` 的 `SKILL.md`，说明它无法运行脚本。 |
| `SHELL_ACCESS=confirm` | `播放周杰伦` | 终端显示待执行的命令，输入 `y` 后开始播放，输入 `n` 后不播放。 |
| `SHELL_ACCESS=yes` | 任意 | 启动后的第一条输入得到写明可用取值的错误。 |

## 执行记录

2026-12-10 范围调整（经确认）：Agent 层只构建 Agent，不运行，下游暂不实现。任务 5 和任务 6 中与此不符的步骤已按下列方式处理，以本记录为准：

- 运行 Agent、处理命令审批、提取回复的代码已从 Agent 层移除，`agents/approval.py` 和 `tests/test_agent_run.py` 已移到废纸篓。
- `configure_agents_entry()` 不再接受 `approve_command`。请求进来后由 `hand_off_request` 构建对应版本的 Agent，登记在内存里，返回“Agent 已构建，请求未执行”的回执。`get_agent(ref)` 按版本取用已构建的 Agent。
- `tests/test_agent_build.py` 取代了运行相关的测试，共 3 个用例，其中一个用例在 Agent 被运行时直接判失败。
- 真实启动不再调用模型，终端显示回执。
- 构建出的 Agent 本身的行为仍由 `tests/test_builder.py` 验证，包括 `confirm` 状态下命令执行前会暂停。
- 改名（经确认）：`agents/definitions/runtime.py` 改为 `builder.py`，函数 `build_agent_runtime` 改为 `build_agent`，测试文件 `tests/test_runtime.py` 改为 `test_builder.py`。原计划正文中的旧名称已同步替换。

2026-12-10 在本会话内执行完毕，全量 54 个测试通过，真实启动时终端显示了模型回复。与计划不同的地方：

- 后端读取文件的方法名是 `read`，不是计划里写的 `read_file`，测试已按实际方法名编写。
- 测试用的假模型用 pydantic 的私有属性保存记录，与计划里的示例代码写法不同，行为一致。
- `tests/test_agent_definitions.py` 里有两个旧用例断言的是改造前的回执行为，已改为验证新行为：首次调用时载入 Agent，之后不重复载入。
- `assistant2/.env` 中没有设置 `SHELL_ACCESS`，当前等同于 `off`，Agent 只能读取 skill，不能运行其中的脚本。
- 改动留在工作区，未提交。

独立审查已完成，全量测试增至 57 个并全部通过。审查指出的问题及处理：

- **已修复，写在 `.env` 里的 `SHELL_ACCESS` 原先不生效。** 原因是代码在读取 `.env` 之前就解析了它。现在先读取 `.env`，再解析取值。
- **已修复，构建 Agent 时原先没有使用环境变量里的模型覆盖配置。** 现在按 `model_config()` 的结果创建模型。
- **已修复，在命令审批提示时按 Ctrl-D 原先会报错。** 现在按拒绝处理，命令不会执行。
- **未处理，一次暂停里有多条待审批命令，或同时有多处暂停时，只处理第一处。** 命令顺序执行时不会出现，留待以后处理。
- **未处理的测试缺口：** 没有测试让假模型通过 Agent 读取 `SKILL.md`，也没有测试同名 skill 在加载层面的覆盖关系。这两项行为已通过其他方式验证过，但没有固化为测试。
- **未处理的小项：** 测试夹具没有恢复审批函数；两处类型标注与计划不一致；构建 Agent 的测试依赖仓库里真实的 `skills/` 目录。

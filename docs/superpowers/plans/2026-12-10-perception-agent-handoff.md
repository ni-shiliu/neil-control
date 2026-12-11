# 感知层到 Agent 层请求交接实施计划

> 实施时使用 `superpowers:executing-plans`，按复选框跟踪。代码改动以本计划获批为准。

**目标**

直接启动 CLI 后，感知层构造的 `IncomingRequest` 能交到 Agent 层的 `receive()`，并得到接收结果。

**设计依据**

沿用 [Agent 定义层设计](../specs/2026-12-10-agent-definition-layer-design.md) 的统一请求契约。本阶段验收请求交接。CLI 输入分流、Agent 实例化和模型调用留待后续设计。

**架构与技术栈**

沿用 Python、现有 CLI 适配器和 `IncomingRequest`。`main()` 启动感知层。感知层把 `receive` 传给 dispatcher，dispatcher 构造完整请求后调用它。现有 LangChain Runnable 选择链由显式装配好的处理函数使用。

```text
main()
  → perception.app.run()
  → CLI 读取文本，适配器生成 CliInput
  → dispatch 构造 IncomingRequest
  → agents.entry.receive(request)
  → 结果返回 CLI
```

## 本阶段拟采用的返回行为

| Agent 入口状态 | `receive(request)` 的行为 |
| --- | --- |
| 尚未装配处理函数 | 把收到的 `IncomingRequest` 原样返回，由 CLI 显示，作为本阶段的接收回执。普通 CLI 请求的 `agent_ref` 仍为 `None`。 |
| 已显式装配处理函数 | 调用已装配的函数，原样返回它的结果。该函数继续按来源查询路由、校验版本、填写 `agent_ref`，再交给已配置的下游。 |

回执表示 Agent 层已收到请求。选中版本以 `agent_ref` 的值为准。本次根据是否已有处理函数选择返回方式，CLI 输入内容全程沿用原值。

## 文件范围

| 文件 | 本次处理 |
| --- | --- |
| `assistant2/agents/entry.py` | 替换 `receive()`。 |
| `assistant2/main.py`、`assistant2/perception/app.py`、`assistant2/perception/input_dispatch.py` | 沿用当前启动、装配与请求构造。 |

下列代码是现有的启动接线。它把 `receive` 函数交给 dispatcher。

```python
dispatch = build_input_dispatcher(submit=receive)
```

用户输入后，dispatcher 创建 `IncomingRequest`，然后通过下列语句调用 `receive`。

```python
return submit(request)
```

## 任务 1 完成 Agent 层接收回执

- [x] 在改动前运行下方终端验证。当前实现会在第一段验证中收到 `Agent 处理入口尚未配置`，因此该段的标准错误断言会失败。
- [x] 将 `assistant2/agents/entry.py` 中的 `receive()` 完整替换为下列实现。

```python
def receive(request: IncomingRequest[object]) -> object:
    """接收感知层交付的统一请求。"""
    entry = _configured_entry
    if entry is None:
        # 尚未装配处理函数时，把收到的请求作为接收回执交还给 CLI。
        return request
    return entry(request)
```

- [x] 用同一条终端验证命令重新运行。确认两条输入都得到回执，且原文中的空格保留。
- [x] 运行显式装配验证。确认已有选择链仍能绑定版本，下游收到的是字段完整的请求副本。

### 终端验证

在 `assistant2/` 下用具备项目依赖的 Python 环境执行以下命令。

```bash
python3 - <<'PY'
import subprocess
import sys

result = subprocess.run(
    [sys.executable, "main.py"],
    input="  你好  \n再来一条\n",
    text=True,
    capture_output=True,
    check=True,
)

assert not result.stderr, result.stderr
assert result.stdout.count("IncomingRequest(") == 2, result.stdout
assert "payload=CliPayload(text='  你好  '), agent_ref=None" in result.stdout
assert "payload=CliPayload(text='再来一条'), agent_ref=None" in result.stdout
print("CLI 的两条输入都已收到 Agent 层的请求回执。")
PY
```

### 显式装配验证

以下命令同样在 `assistant2/` 下运行。定义和路由仅在这次验证进程里显式传入。

```bash
python3 - <<'PY'
from dataclasses import replace
from datetime import UTC, datetime

from agents.catalog import AgentCatalog
from agents.definition import AgentDefinition, ModelConfig, PromptDefinition, PromptRef
from agents.entry import configure_agent_entry, receive
from common.contracts import AgentRef
from perception.inputs import CliPayload, IncomingRequest

agent_ref = AgentRef("handoff-check", "v1")
prompt_ref = PromptRef("handoff-check", "v1")
catalog = AgentCatalog(
    definitions=(
        AgentDefinition(
            ref=agent_ref,
            role="交接验证",
            model_config=ModelConfig(provider="fixture", model_id="fixture"),
            prompt_ref=prompt_ref,
        ),
    ),
    prompts=(PromptDefinition(ref=prompt_ref, text="交接验证"),),
    selectable_refs=(agent_ref,),
)
received = []
configure_agent_entry(catalog=catalog, routes={"cli": agent_ref}, submit=received.append)

request = IncomingRequest(
    source="cli",
    principal_id="local:42",
    request_id="handoff-001",
    received_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
    payload=CliPayload(text="  你好  "),
)
assert receive(request) is None
bound_request, = received
assert bound_request == replace(request, agent_ref=agent_ref)
assert request.agent_ref is None
print("已配置入口会绑定 Agent 版本并提交给下游。")
PY
```

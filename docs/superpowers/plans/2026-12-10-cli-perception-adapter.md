# 感知层统一请求与提交实施计划

> 执行本计划时使用 `superpowers:subagent-driven-development` 或 `superpowers:executing-plans`，按复选框记录进度。

**目标**

在 CLI Runnable 与下游之间增加一个感知层提交入口。它接收来源输入、构造统一请求，并负责调用下游的 `submit(request)`。

**状态与范围**

首版 CLI 链路已实现。Cron Runnable 和调度器留在后续阶段。 [感知层 Spec](../specs/2026-12-10-perception-layer-design.md)

## 目标流程

```mermaid
flowchart LR
    C["CLI 文本"] --> A["CLI Runnable"]
    A -->|CliInput| D["感知层 input_dispatch"]
    D --> U["构造 IncomingRequest"]
    U -->|submit(request)| S["下游接收接口"]
    F["后续 Cron Runnable"] -. 按同一入口交接 .-> D
```

### 单条 CLI 输入的调用顺序

```mermaid
sequenceDiagram
    participant M as main()
    participant A as perception.app.run()
    participant C as CLI 会话
    participant R as CLI Runnable
    participant D as input_dispatch
    participant S as 下游接收接口

    M->>A: 启动感知层
    A->>C: 装配 Runnable 和 dispatch，启动 CLI

    C->>R: invoke(text)
    Note over R: 校验文本，保留原始内容
    R-->>C: CliInput
    Note over C,R: CliInput 保存 text 和 principal_id

    C->>D: dispatch(cli_input)
    Note over D: 提取原文，构造 CliPayload(text)
    Note over D: 设置 source，生成 request_id 和 received_at
    Note over D: 将公共字段和 CliPayload 封装为 IncomingRequest

    D->>S: submit(request)
    S-->>D: 接收结果
    D-->>C: 返回结果，交给终端呈现
```

- **CLI Runnable** 校验文本并生成 `CliInput`，携带原始文本和已确认的主体标识。
- **`input_dispatch`** 统一来源、负载、主体、请求标识和接收时间，然后将一个 `IncomingRequest` 交给下游。下游的返回值或异常沿原调用返回。
- **CLI 循环** 读取输入，将 Runnable 的输出交给 `input_dispatch`，呈现处理结果。
- **`perception.app.run()`** 装配 CLI Runnable、提交入口及实际接收函数。应用的 `main()` 只调用感知层启动入口。

| 文件 | 变更 |
| --- | --- |
| `assistant2/perception/inputs.py` | 定义来源输入 `CliInput`、CLI 负载 `CliPayload` 和公共请求 `IncomingRequest`。 |
| `assistant2/perception/cli/adapter.py` | `build_cli_adapter()` 返回 `Runnable[str, CliInput]`。 |
| `assistant2/perception/input_dispatch.py` | 新增统一请求构造和提交入口，只有这里调用应用注入的 `submit`。 |
| `assistant2/perception/cli/session.py` | 读取文本并将 Runnable 的输出交给注入的 `dispatch`。 |
| `assistant2/perception/app.py` | 分别构建 Runnable 和 `dispatch`，再启动 CLI。 |
| `assistant2/tests/` | 更新 CLI、启动验收，新增中间层交接测试。 |

## 实施步骤

- [x] **先写交接测试并验证失败。** 更新 `test_cli_adapter.py`，用 `build_cli_adapter(principal_id=...)` 构建 Runnable，断言 `.invoke(text)` 得到 `CliInput` 且原始文本、主体保持正确。保留空白和非字符串输入的测试。在 `test_input_dispatch.py` 增加以下核心测试，先跑测试并确认失败来自旧接口或缺少中间层。

```python
from datetime import timedelta


def test_dispatch_builds_and_submits_one_common_request():
    from perception.input_dispatch import build_input_dispatcher
    from perception.inputs import CliInput

    received = []
    receipt = {"accepted": True}

    def submit(request):
        received.append(request)
        return receipt

    dispatch = build_input_dispatcher(submit=submit)
    result = dispatch(CliInput(text="  你好  ", principal_id="local:42"))

    request, = received
    assert result is receipt
    assert request.source == "cli"
    assert request.payload.text == "  你好  "
    assert request.principal_id == "local:42"
    assert request.request_id
    assert request.received_at.utcoffset() == timedelta(0)
```

- [x] **定义输入和公共请求。** 在 `assistant2/perception/inputs.py` 定义以下类型。`source` 由中间层设置，公共请求的负载类型由来源决定。

```python
from dataclasses import dataclass
from datetime import datetime
from typing import Generic, TypeVar


Payload = TypeVar("Payload", covariant=True)


@dataclass(frozen=True)
class CliInput:
    text: str
    principal_id: str


@dataclass(frozen=True)
class CliPayload:
    text: str


@dataclass(frozen=True)
class IncomingRequest(Generic[Payload]):
    source: str
    principal_id: str
    request_id: str
    received_at: datetime
    payload: Payload
```

- [x] **让 CLI Runnable 产出来源输入。** 在 `assistant2/perception/cli/adapter.py` 修改构建函数如下。请求 ID、时间和公共字段都在后续中间层生成。

```python
from langchain_core.runnables import Runnable, RunnableLambda

from perception.inputs import CliInput


def build_cli_adapter(*, principal_id: str) -> Runnable[str, CliInput]:
    def parse(text: str) -> CliInput:
        if not isinstance(text, str):
            raise TypeError("CLI 输入必须是字符串。")
        if not text.strip():
            raise ValueError("CLI 输入不能为空。")

        return CliInput(text=text, principal_id=principal_id)

    return RunnableLambda(parse)
```

- [x] **在中间层构造请求并提交。** 新增 `assistant2/perception/input_dispatch.py`。首版入口接收 `CliInput`，后续 Cron 接入时增加该来源的转换分支，继续复用 `IncomingRequest` 与 `submit`。

```python
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TypeVar
from uuid import uuid4

from .inputs import CliInput, CliPayload, IncomingRequest


Result = TypeVar("Result")


def build_input_dispatcher(
    *, submit: Callable[[IncomingRequest[object]], Result]
) -> Callable[[CliInput], Result]:
    def dispatch(cli_input: CliInput) -> Result:
        request = IncomingRequest(
            source="cli",
            principal_id=cli_input.principal_id,
            request_id=str(uuid4()),
            received_at=datetime.now(UTC),
            payload=CliPayload(text=cli_input.text),
        )
        return submit(request)

    return dispatch
```

- [x] **把 CLI 接到中间层。** 将 `run_cli` 的接口改为 `run_cli(adapter: Runnable[str, CliInput], *, dispatch: Callable[[CliInput], object]) -> None`。输入循环中的调用顺序为：

```python
cli_input = adapter.invoke(text)
result = dispatch(cli_input)
```

在 `perception.app.run()` 内装配：

```python
def run() -> None:
    print("感知层 CLI 已启动")
    adapter = build_cli_adapter(principal_id=f"local:{geteuid()}")
    dispatch = build_input_dispatcher(submit=lambda request: request)
    run_cli(adapter, dispatch=dispatch)
```

首版继续用当前本地主体标识和回显接收函数验收。输入错误时 CLI 呈现错误并等下一条输入，EOF 正常退出。

- [x] **运行完整验收。** 中间层测试覆盖唯一请求 ID、UTC 接收时间、下游异常传回和一次提交。CLI 测试用实际 Runnable 和实际中间层验证无效输入到不了下游、下游结果能在终端呈现。更新 `test_main.py` 以检查 `IncomingRequest` 的 `payload=CliPayload(...)`，并验证 `python3 main.py` 仍能启动。

```sh
cd assistant2
uv run --no-project --isolated --python '>=3.11' --with 'langchain-core==1.9.3' --with pytest python -m pytest tests -v
```

# 感知层设计

首版采用单进程 CLI 和 LangChain Runnable。感知层负责把 CLI 文本转换成带来源和主体标识的统一请求，再调用下游接收接口。 [总体设计](2026-12-10-langchain-agent-system-design.md) · [各层主要功能](../../../assistant2/architecture/architecture.md#各层主要功能)

## 运行方式

CLI 调用 `build_cli_adapter(principal_id=...)` 取得 LangChain Runnable，再用 `.invoke(text)` 得到校验后的 `CliInput`。CLI 将 `CliInput` 交给感知层的 `input_dispatch`，由它构造 `IncomingRequest` 并调用 `submit(request)`。整个流程在同一个 Python 进程内执行。 [LangChain Runnable](https://reference.langchain.com/python/langchain-core/runnables/base/Runnable)

```mermaid
flowchart LR
    C["CLI 文本"] --> R["LangChain Runnable"]
    R -->|CliInput| D["input_dispatch"]
    D -->|构造 IncomingRequest 并提交| S["下游接收接口"]
    S -. 接收结果 .-> C
```

| 部件 | 单一职责 |
| --- | --- |
| 应用入口 | `main()` 启动感知层。 |
| 感知层启动入口 | 装配主体和接收函数，构建适配器并启动 CLI。 |
| CLI 入口 | 读取文本，将来源输入交给 `input_dispatch`，再呈现结果。 |
| CLI Runnable | 校验文本并返回包含原文和主体标识的 `CliInput`。 |
| 统一请求提交入口 | 把 `CliInput` 转成 `IncomingRequest`，调用下游接收接口。 |
| 下游接收端 | 接收统一请求，返回后续处理的接收结果。 |

## 请求契约

| 字段 | 来源 |
| --- | --- |
| `payload` | 输入来源的负载。CLI 使用 `CliPayload(text=...)` 保留原始文本。 |
| `source` | `input_dispatch` 根据来源输入设置。CLI 当前使用 `cli`。 |
| `principal_id` | 感知层装配时提供的已确认主体标识。主体来源在接线前确认。 |
| `request_id` | `input_dispatch` 为每次通过校验的提交生成独立标识。 |
| `received_at` | 构造请求时取得的 UTC 时间。 |
| `agent_ref` | 接入 Agent 定义层后使用的可选字段。感知层创建请求时为 `None`，Agent 定义层选定版本后补齐。 [Agent 定义层 Spec](2026-12-10-agent-definition-layer-design.md) |

空白输入和非字符串输入在 Runnable 中报错。下游接收结果由 `input_dispatch` 返回给 CLI。下游抛出的异常沿调用链传回 CLI，由 CLI 呈现错误。

## 首版交付与验收

首版通过 `python3 main.py` 启动 CLI。验收检查 Runnable 返回 `CliInput`，`input_dispatch` 构造并向接收端提交 `IncomingRequest`，其中包含来源、主体、唯一标识、接收时间和原始文本。空白文本与错误类型应在进入 `input_dispatch` 前失败。测试接收端的确认及异常沿调用链返回。定时触发和外部事件适配器由后续工作接入。

## 后续扩展 Cron 来源

Cron 作为与 CLI 并列的输入来源接入。调度器根据计划产生到期事件。Cron Runnable 校验到期事件并返回对应的来源输入。`input_dispatch` 接收该输入，构造统一请求，再调用与 CLI 相同的下游接口。Agent 选择、任务生成和执行决定由下游各层负责。

```mermaid
flowchart LR
    C["CLI 文本"] --> A["CLI Runnable"]
    T["调度器到期事件"] --> B["Cron Runnable"]
    A -->|CliInput| D["input_dispatch"]
    B -->|定时来源输入| D
    D -->|统一请求| S["下游接收接口"]
```

### 请求契约如何扩展

统一请求由公共字段和按 `source` 区分的负载组成。感知层填充 `request_id`、`source`、`principal_id` 和 `received_at`，Agent 定义层在后续交接中填充 `agent_ref`。CLI 负载承载原始 `text`。接入 Cron 时，在中间层增加结构化的定时事件负载。

| Cron 数据 | 来源与用途 |
| --- | --- |
| `source` | `input_dispatch` 根据定时来源输入标为 `cron`。 |
| `principal_id` | 从应用可信的定时任务登记中取得，表示该计划代表谁提交请求。适配器依据同一登记查验触发来源。 |
| `schedule_id` | 关联产生本次触发的已登记计划。 |
| `scheduled_at` | 本次计划触发时刻，统一表达为 UTC 时间。`received_at` 记录感知层实际接收的时间，两者支持识别延迟。 |
| `source_event_id` | 标识一次计划触发。优先使用调度源范围和调度器提供的稳定触发标识。调度器没有此标识时，用调度源范围、`schedule_id` 和 `scheduled_at` 构造。同一次触发重投沿用该标识，下游可据此去重。 |
| `parameters` | 可选的结构化输入，按定时任务登记的参数契约校验后随请求传递。 |

Cron Runnable 保留定时事件的校验规则。`input_dispatch` 复用与 CLI 相同的下游提交接口。下游返回接收结果，调度器可以据此记录本次投递状态。调度器的选择、停机漏触发的处理和投递失败的重试策略，留待 Cron 接入时确认。

### Cron 接入验收

1. 注入一个有效到期事件，下游收到 `source=cron` 的统一请求，能够区分计划触发时间和实际接收时间。
2. 重投同一次触发，`source_event_id` 一致。同一计划的两次不同触发可区分。
3. 未登记或来源校验失败的触发在交给下游前被拒绝。
4. CLI 文本和 Cron 事件可交给同一个下游接收接口，调用方按 `source` 读取各自的负载。

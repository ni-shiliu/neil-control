# 模型配置设计

状态为待评审。Agent 使用的模型通过一个 JSON 配置文件确定，每个 Agent 在文件里有一段配置，构建 Agent 时读取对应的一段。模型采用 OpenAI 兼容接口的方式，用接口地址、模型名和调用参数描述。接口密钥不写进 JSON，继续放在 `.env` 里。 [Agent 定义层 Spec](2026-12-10-agent-definition-layer-design.md) · [Skill 加载设计](2026-12-10-skill-loading-design.md)

## 1. 配置文件

文件位于 `assistant2/agents.json`。它不含密钥，可以提交到版本库。文件不存在时，所有 Agent 都使用默认配置。

```json
{
  "cli-assistant": {
    "model": "deepseek-chat",
    "base_url": "https://api.deepseek.com",
    "parameters": {"temperature": 0.3}
  },
  "cron-assistant": {}
}
```

文件是一个 JSON 对象，键是 Agent 的标识，与 Agent 类里声明的 `id` 一致，值是这个 Agent 的配置。值为空对象时，表示全部使用默认配置。

## 2. 配置项

| 配置项 | 含义 | 默认值 |
| --- | --- | --- |
| `model` | 模型名 | Agent 类里声明的值，当前是 `deepseek-chat` |
| `base_url` | 接口地址 | Agent 类里声明的值，当前是 DeepSeek 的官方地址 |
| `parameters` | 额外的调用参数，例如温度、最大输出长度、超时时间 | 不传任何额外参数 |
| `api_key_env` | 保存接口密钥的环境变量名 | `MODEL_API_KEY` |

`api_key_env` 只写变量名，不写密钥本身。不同的 Agent 使用不同的模型服务时，可以为它们指定不同的变量。

## 3. 读取规则

- **按字段取值。** JSON 里写了的字段使用 JSON 里的值，没有写的字段使用 Agent 类里声明的默认值。
- **按 Agent 取配置。** 文件里没有出现的 Agent，使用全部默认配置。
- **读取时机。** 构建 Agent 时读取配置文件，每次构建都重新读取，修改配置后重新启动即可生效。
- **不在 JSON 里的配置。** Agent 的角色、系统提示词和接收的请求来源仍然写在 Agent 类里。是否允许执行本机命令仍由 `.env` 里的 `SHELL_ACCESS` 控制。

## 4. 配置类

`ModelConfig` 是保存模型配置的类，字段为 `model`、`base_url`、`parameters` 和 `api_key_env`，每个字段都有默认值。Agent 的基类负责把 JSON 里对应的一段和类里的默认值合并成一个 `ModelConfig`。

密钥不写入 `ModelConfig`，也不写入 Agent 的注册信息。它只在构建 Agent 时按 `api_key_env` 指定的变量名读取。

## 5. 错误处理

| 情况 | 结果 |
| --- | --- |
| 配置文件不是合法的 JSON | 构建 Agent 时报错，写明文件路径 |
| 某个 Agent 的配置不是 JSON 对象，例如写成了数组 | 构建 Agent 时报错，写明 Agent 的标识 |
| 配置里出现不认识的字段名 | 构建 Agent 时报错，写明 Agent 的标识和字段名 |
| 字段的值的类型不对，例如 `model` 写成了数字 | 构建 Agent 时报错，写明 Agent 的标识和字段名 |
| `api_key_env` 指定的环境变量没有设置 | 构建 Agent 时报错，写明变量名 |
| 调用参数里有模型客户端不认识的参数名 | 构建 Agent 时报错，由客户端的错误信息指出参数名 |
| 接口地址或密钥不正确 | 构建 Agent 不报错。运行 Agent 时由模型服务返回错误，属于下游的处理范围 |

错误在终端上显示为“提交失败：”加上具体原因，程序不退出。

## 6. 迁移

- 之前的环境变量 `MODEL`、`MODEL_BASE_URL`、`MODEL_PARAMETERS`，以及每个 Agent 专用的变量（例如 `CLI_ASSISTANT_MODEL`）不再读取，由 `agents.json` 取代。
- `assistant2/.env` 里的 `MODEL_API_KEY` 保持不变。
- 本次新增一个 `assistant2/agents.json` 作为示例，其中 `cli-assistant` 的配置与默认值相同。

## 7. 验收

1. 配置文件不存在时，Agent 使用类里声明的默认模型和接口地址。
2. 配置文件里为某个 Agent 写了模型名和接口地址后，构建该 Agent 时使用这两个值。
3. 配置文件里出现的 Agent 配置为空对象时，使用全部默认配置。
4. `parameters` 写了 JSON 对象时，其中的参数传给模型客户端。
5. `api_key_env` 指定了其他变量名时，按这个变量名读取密钥。
6. 配置文件不是合法的 JSON、Agent 的配置不是对象、出现不认识的字段名、字段的类型不对，这四种情况各自得到写明位置的错误。
7. 密钥不写入 `ModelConfig`，也不写入 Agent 的注册信息。
8. 自动测试使用临时目录里的配置文件，不创建真实的模型客户端，不调用模型。

## 8. 不在本次范围

- 把角色、系统提示词和接收的请求来源也放进配置文件。
- 用环境变量覆盖配置文件。
- 只提供自有接口、不兼容 OpenAI 的模型服务。
- 运行 Agent 时对模型调用错误的处理。

## 9. 已确认的决定与我补充的约定

已确认：

- 配置放在 JSON 文件里，每个 Agent 一段，构建时直接读取。
- 接口密钥留在 `.env`，不写进 JSON。

你没有偏好、由我确定的约定：

- JSON 里只放模型相关的配置，其余仍写在 Agent 类里。
- 不保留环境变量覆盖。
- JSON 的键使用 Agent 的标识，例如 `cli-assistant`，字段名使用小写字母加下划线，与代码保持一致。

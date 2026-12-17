# Claude Code、LangChain 与 Deep Agents 的官方记忆方案

想接着刚才的对话，需要恢复同一会话的历史。想在新会话里继续使用旧偏好，需要读取跨会话记忆。对话太长时，框架还需要为本轮模型调用裁剪或摘要历史。以下流程图根据官方文档重绘，分别标出这些机制如何工作。

## Claude Code · 会话续接与项目记忆

[Claude Code 记忆详解](claude-code-memory-reference.md)包含官方分级、实际存储路径、压缩后保留规则，以及清空和异常恢复的流程图。

![Claude Code 按会话 ID 恢复历史。项目规则与自动记忆跨会话保存，会话启动加载索引，主题详情按需读取。](assets/memory-claude-code.svg)

**会话历史。** Claude Code 用会话 ID 管理可继续的对话。CLI 可以用 `--continue` 接续最近符合条件的会话，也可以用 `--resume <session-id>` 指定会话。Agent SDK 的会话记录默认保存在本地。跨机器恢复可以通过 SDK 的会话存储适配器同步会话记录。 [Claude Code 会话管理](https://code.claude.com/docs/en/sessions) · [Agent SDK 会话存储](https://code.claude.com/docs/en/agent-sdk/session-storage)

**跨会话记忆。** `CLAUDE.md` 用于维护规则和项目约定。Auto Memory 用于保存 Claude 从工作中提炼的偏好、纠正和经验。自动记忆按仓库保存在本机，同一仓库下的 worktree 共享一个自动记忆目录。 [规则文件与自动记忆](https://code.claude.com/docs/en/memory#claudemd-vs-auto-memory) · [存储位置](https://code.claude.com/docs/en/memory#storage-location)

**加载与写入。** 自动记忆启用时，启动先载入 `MEMORY.md` 的前 200 行或 25 KB，以先到的限制为准。主题文件由 Claude 在需要时打开。会话中可以更新 Markdown 笔记，用户可以通过 `/memory` 查看、编辑或切换自动记忆。会话历史和记忆文件分别保留，历史清理按配置处理。 [索引和按需读取](https://code.claude.com/docs/en/memory#how-it-works) · [查看和编辑](https://code.claude.com/docs/en/memory#view-and-edit-with-memory)

**压缩。** 上下文接近上限时，Claude Code 会压缩会话历史，也支持手动 `/compact`。项目根目录的 `CLAUDE.md`、无路径限制的规则和自动记忆会重新加载，较早的对话细节由摘要承担。 [压缩后的上下文](https://code.claude.com/docs/en/context-window#what-survives-compaction)

## LangChain / LangGraph · Checkpointer 与 Store

![LangChain 和 LangGraph 使用 Checkpointer 按线程保存图状态，使用 Store 按命名空间与键保存跨线程记忆。](assets/memory-langchain.svg)

**短期记忆。** LangChain Agent 将消息保存在图状态里。为图配置 checkpointer 后，每次调用用 `thread_id` 找到对应状态。带新输入调用会基于已存状态开始新一轮。继续中断或重放检查点有各自的调用方式。部署时由 checkpointer 后端决定进程退出后能否恢复。 [短期记忆](https://docs.langchain.com/oss/python/langchain/short-term-memory) · [线程与续接](https://docs.langchain.com/oss/python/langgraph/checkpointers#threads)

**长期记忆。** LangGraph Store 用 `namespace + key` 标识 JSON 文档。应用可用用户、项目或组织标识构造命名空间，通过 `put` 写入、`get` 精确读取、`search` 查询。配置 embedding 后可按语义召回。进程内后端适合开发，跨进程长期保存需要持久后端。 [长期记忆](https://docs.langchain.com/oss/python/langchain/long-term-memory) · [Store 与命名空间](https://docs.langchain.com/oss/python/langgraph/stores#basic-usage) · [语义检索](https://docs.langchain.com/oss/python/langgraph/stores#semantic-search)

**写入时机。** 应用可以让 Agent 在本轮调用工具写入，也可以在后台从若干次会话提取和整理。前者的更新能被下一轮立即读到，也容易反馈给用户。后者把整理移出回复链路，更新会晚一些。 [记忆写入策略](https://docs.langchain.com/oss/python/concepts/memory#writing-memories)

**历史过长。** 官方给出的做法包括发送前裁剪、从图状态移除旧消息，以及用 `SummarizationMiddleware` 将早期历史替换为摘要。读取窗口与保留多少原始记录是两个独立的决定。 [消息裁剪、删除和摘要](https://docs.langchain.com/oss/python/langchain/short-term-memory#common-patterns)

## Deep Agents · 图状态与文件式记忆

![Deep Agents 将会话消息和观察保存在图状态中，并用可配置的文件后端保存跨会话记忆。](assets/memory-deep-agents.svg)

**会话内状态。** Deep Agents 在图状态中管理消息和本轮工具观察，通过 LangGraph 检查点续接线程。上下文管理可摘要历史，也可把大块工具输出卸载到文件，后续需要时再读取。 [Deep Agents 上下文管理](https://docs.langchain.com/oss/python/deepagents/context-engineering) · [Deep Agents 记忆](https://docs.langchain.com/oss/python/deepagents/memory)

**跨会话文件。** 构建 Agent 时用 `memory=` 指定要加载的记忆文件，可以另外配置 `skills=` 提供按需加载的工作说明。文件存储由后端决定。官方示例用 `CompositeBackend` 把临时文件交给 `StateBackend`，把记忆目录路由到 `StoreBackend`，并按可信用户身份选择命名空间。 [记忆如何工作](https://docs.langchain.com/oss/python/deepagents/memory#how-memory-works) · [用户级隔离](https://docs.langchain.com/oss/python/deepagents/memory#user-scoped-memory)

**写入与权限。** 允许写入的记忆可以由 Agent 在会话中编辑，也可以由后台任务归纳多个会话。官方建议默认按用户隔离偏好，将共享政策设为只读，并对共享记忆的写入使用审批或后端策略。 [后台归纳](https://docs.langchain.com/oss/python/deepagents/memory#background-consolidation) · [读写权限](https://docs.langchain.com/oss/python/deepagents/memory#read-only-vs-writable-memory)

## 对照

| 关心的问题 | Claude Code | LangChain / LangGraph | Deep Agents |
| --- | --- | --- | --- |
| 怎样继续刚才的对话 | 读取指定会话 ID 的记录 | 用 `thread_id` 读取检查点 | 在 Agent 图中读取同一线程的检查点 |
| 怎样让新会话沿用偏好 | 加载仓库的自动记忆索引，按需读主题文件 | 按身份范围查询 Store | 按记忆文件路径读取后端存储 |
| 大量历史怎样交给模型 | 压缩会话，按规则重新加载固定上下文 | 应用配置裁剪、摘要或更新图状态 | 利用图内摘要与大结果卸载 |
| 谁决定写入 | Claude 更新笔记，用户可编辑或关闭 | 应用设置提取、写入时机和权限 | Agent 工具或后台归纳，后端控制范围和权限 |

**同一个例子。** 用户说「以后简报给我英文版」。继续原会话时，可以从会话历史知道这句话。开启新会话时，Claude Code 可以从 Auto Memory 召回它，LangChain 应用可以读取此前写入 Store 的偏好记录，Deep Agents 可以读取此前保存在对应用户范围内的记忆文件。三种机制都需要先把偏好写入跨会话记忆，才能在新会话中取回它。 [Claude Code Auto Memory](https://code.claude.com/docs/en/memory#auto-memory) · [LangChain 长期记忆](https://docs.langchain.com/oss/python/langchain/long-term-memory) · [Deep Agents 用户记忆](https://docs.langchain.com/oss/python/deepagents/memory#user-scoped-memory)

# DevOps V2：飞书对话与 Claude 会话

## 目标

让 Claude 在生成 Jenkins 故障报告后继续回答追问，并能引用排查中查过、但没有写进报告的证据。当前 V2 调用 Claude 后只返回报告文本，下一条飞书消息会重新路由。新设计把报告视为一轮对话的输出，后续消息可以恢复原 Claude 会话。

## 会话归属

| 输入 | 会话归属 | 本轮发言人 |
| --- | --- | --- |
| 飞书群消息 | 按机器人和 `chat_id` 定位。同一群的成员共用一个 `claude_session_id`。 | 飞书事件中的发送者 `open_id` |
| 飞书私聊消息 | 按机器人和用户 `open_id` 定位。每位用户有独立的私聊会话。 | 飞书事件中的发送者 `open_id` |
| Jenkins 故障通知 | 按 `NOTIFY_CHAT_ID` 定位。群 ID 对应群会话，用户 `open_id` 对应该用户的私聊会话。 | Jenkins 系统事件 |

会话键包含入口共用的机器人身份和会话类型。同一个用户在不同群以及私聊中的对话分别拥有自己的会话。群内共享的范围是机器人实际收到的消息和发到该群的 Jenkins 事件。

## 每轮如何执行

1. 群消息、私聊消息和 Jenkins 事件由 V2 统一投递到持久化队列。每个会话按入队顺序执行，一个会话同时只运行一轮，不同会话可以并行。
2. 第一次运行时，从 Claude SDK 的 `ResultMessage.session_id` 取得会话 ID，在 SQLite 中保存会话键与该 ID 的映射。下一轮用 `ClaudeAgentOptions(resume=session_id)` 恢复，只发送本轮输入和发言人信息。
3. Jenkins 事件包含项目、Job 和确切的构建号。应用加载构建元数据与 changeSet，Claude 用本地 `jenkins` 工具的 `log` 操作按需读取日志，再结合 Git 证据分析。报告卡片绑定该次构建，回复旧卡片时仍以卡片指向的构建为准。
4. 本地 `jenkins` 工具通过 Jenkins REST API 查询。使用 `jobs` 查询各配置账号实际可见的 Job，使用 `projects` 查看机器人配置的项目。通过 `latest_failure` 或 `build` 可确认要分析的构建。该工具无需在 Jenkins 上安装插件。
5. Claude 根据原始消息决定是否调用 `trigger_jenkins_build`。工具校验本轮用户消息的显式命令 `/build <alias>`，也接受 `/rebuild`、`/打包` 和唯一匹配的 Jenkins Job 名。队列先记录提交尝试，重复调用或重启恢复时不会重新提交同一条消息。
6. 每个会话使用固定的 Claude 工作目录。原会话需要访问不同仓库时，由应用根据本轮的项目与版本提供所需证据。SQLite 和 Claude SDK 的会话文件都放在持久卷上。会话文件丢失时，明确提示原调查记录无法恢复。

Claude SDK 的 ID 是恢复会话的索引，实际对话记录保存在 SDK 的会话文件中。参见 [Claude SDK 会话恢复示例](https://platform.claude.com/cookbook/claude-agent-sdk-04-migrating-from-openai-agents-sdk)。

运行时使用 Claude Agent SDK 的凭据。服务默认把 SQLite、会话文件和固定工作目录写到 `data/sessions/`，可用 `SESSION_DIR` 覆盖。移动存储目录时需要同时保留 SQLite 和 `claude/projects/`。首次恢复会话时，服务会把唯一匹配的旧 transcript 复制到当前工作目录对应的位置。一个目录由一个机器人进程使用。

## Jenkins 环境配置

在 `jenkins.config`（JSON 格式）里按环境保存 Jenkins 地址、用户名和 API Token，可从 `jenkins.config.example` 复制。多个项目在 `codebase_configs.json` 里写同一个 `"jenkins_env": "test"`，并保留各自的 `jenkins_job_name`。Claude 可以根据项目别名、Job、分支和仓库文件了解工程。

迁移现有项目时，把三个 `jenkins_url`、`jenkins_user`、`jenkins_token` 字段移到对应环境，再添加 `jenkins_env`。旧项目仍可保留内联配置。默认从项目配置旁加载 `jenkins.config`，也可以通过 `JENKINS_CONFIG_PATH` 指定其他位置。更改配置后重启机器人。Docker Compose 默认以只读方式挂载该文件。

## 示例与验收

- Jenkins 向群里报告 `API #842`。小陈问「排除了哪些原因？」，小李接着问「具体是哪段代码？」。三轮使用同一个 Claude 会话，模型收到两个不同的飞书发言人，并能引用首轮工具查到但未写进报告的证据。
- 群里随后收到 `#843`。回复 `#842` 的旧卡片时，本轮仍绑定到 `#842`。Webhook 与用户消息同时到达时，按入队顺序处理。
- 小陈私聊机器人连续提问，两轮使用同一个私聊会话。小陈的私聊、小李的私聊、当前群和另一个群分别使用不同的会话。Jenkins 通知单独发给小陈时，进入小陈的私聊会话。
- 重启后，群聊和私聊都能恢复到对应的 Claude 会话。会话文件缺失时，用户会收到明确提示。

首期先跑通「Webhook 生成报告 → 两位群成员追问 → 重启后续问」，再用同一条执行路径验证私聊隔离。无引用的消息如何推断具体构建，以及自动修改代码、提交和审批合并，留待后续设计。

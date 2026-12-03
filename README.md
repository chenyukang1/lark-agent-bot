# Lark Agent Bot

<p align="center">
  <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a>
</p>

Assist development and operations personnel in identifying and troubleshooting CI/CD and code build issues.

## Background

As business operations expand, code repositories grow in size, and the complexity of code builds increases. Development and operations staff must spend a significant amount of time diagnosing and resolving code build issues.

lark-agent-bot provides an efficient way to troubleshoot CI/CD issues.

## Architecture

![Lark Agent Bot architecture: Jenkins webhook, agent analysis, Lark reports, and developer feedback](docs/architecture.png)

The system connects Jenkins build events with agent-assisted codebase analysis and Lark notifications:

1. **webhook**: Jenkins sends build events to the webhook service to start troubleshooting.
2. **analysis**: The agent coordinates the investigation and delegates codebase analysis to a sub-agent. LLMs, tools, and task-specific prompts help examine build logs and relevant code changes to identify likely causes and suggest fixes.
3. **report**: The analysis results are delivered through the Lark bot so developers can review the findings in their chat workflow.
4. **feedback**: Developers review the report, address the issue, and trigger a new Jenkins build to verify the fix.

The failure webhook analyzes the exact `build_number` in the event. The rebuild card
tracks the Jenkins queue item to the resulting build and marks the card resolved only
when that build finishes with `SUCCESS`. A `FAILURE`, `ABORTED`, or cancelled queue
leaves the card open. Rebuild attempts and outcomes are stored in SQLite at
`BUILD_TRACKER_DB` (default: `logs/builds.sqlite3`); pending attempts resume when the
bot restarts. Keep this database on persistent storage when running in a container.

For externally reachable webhooks, set `WEBHOOK_TOKEN` and configure Jenkins to send
the same value in the `X-Webhook-Token` header for both build event endpoints. Without
this setting, restrict webhook access at the network layer.

## Get-started

See [Lark samples](https://github.com/larksuite/lark-samples.git) for bot and application development references.

### Prerequisites

- Python 3.14+
- Lark Bot App ID [Quickly develop a bot](https://github.com/larksuite/lark-samples.git)
- Lark Bot App Secret [Quickly develop a bot](https://github.com/larksuite/lark-samples.git)
- Lark Card ID [Card Kit](https://open.feishu.cn/cardkit?from=open_docs_header)

### Run bootstrap script

```bash
./bootstrap.sh
```

### Talk to the bot

For GitHub projects, set `"github_repository": "owner/repo"` in
`codebase_configs.json`. Private repositories also require `GITHUB_TOKEN` with
**Contents: read** access. In `user_mapping.json`, use the numeric GitHub commit
`author.id` as a string key and map it to a Feishu `user_id` or the bot's
`open_id` (`ou_...`). Mapping a `user_id` requires contacts read access and
`contact:user.employee_id:readonly` to resolve the `open_id` used for cards.

V2 build failure notifications and Jenkins DDL reminders use this mapping.
If GitHub cannot resolve the author or the mapping is missing, no personal
notification is sent; the build failure report still appears. Projects without
`github_repository` continue using the existing email mapping.

Troubleshoot CI/CD issues through natural language conversations with a Lark bot.

![jenkins-failure](docs/devops_report.jpeg)

## 许可

- Apache 2.0

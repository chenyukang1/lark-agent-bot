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

Troubleshoot CI/CD issues through natural language conversations with a Lark bot.

![jenkins-failure](docs/devops_report.jpeg)

## 许可

- Apache 2.0

# Lark Agent Bot

帮助研发与运维人员定位和排查 CI/CD 及代码构建问题。

## 项目背景

随着业务规模扩大，代码仓库不断增长，代码构建的复杂度也随之提升。研发与运维人员需要投入大量时间来诊断和解决构建问题。

lark-agent-bot 提供了一种高效排查 CI/CD 问题的方式。

## 系统架构

![Lark Agent Bot 架构：Jenkins Webhook、智能体分析、飞书报告与开发者反馈](docs/architecture.png)

系统将 Jenkins 构建事件、智能体辅助的代码库分析和飞书通知串联起来：

1. **事件接收（webhook）**：Jenkins 将构建事件发送到 Webhook 服务，启动问题排查流程。
2. **问题分析（analysis）**：主智能体协调排查流程，并将代码库分析委派给子智能体。结合大语言模型、工具和面向特定任务的提示词，检查构建日志及相关代码变更，定位可能的原因并提出修复建议。
3. **报告推送（report）**：通过飞书机器人发送分析结果，方便开发者在聊天中查看排查结论。
4. **开发者反馈（feedback）**：开发者查看报告、修复问题，并触发新的 Jenkins 构建以验证修复结果。

## 快速开始

机器人与应用开发可参考 [Lark 示例项目](https://github.com/larksuite/lark-samples.git)。

### 前置条件

- Python 3.14+
- 飞书机器人 App ID，参见[快速开发机器人](https://github.com/larksuite/lark-samples.git)
- 飞书机器人 App Secret，参见[快速开发机器人](https://github.com/larksuite/lark-samples.git)
- 飞书卡片 ID，参见[卡片搭建工具 Card Kit](https://open.feishu.cn/cardkit?from=open_docs_header)

### 运行启动脚本

```bash
./bootstrap.sh
```

### 与机器人对话

通过与飞书机器人进行自然语言对话，排查 CI/CD 问题。

![Jenkins 构建失败分析报告](docs/devops_report.jpeg)

## 许可

- Apache 2.0

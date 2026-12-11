import asyncio
import json
import re
from dataclasses import dataclass

from app.lark.users import resolve_commit_open_id

ANALYSIS_PROMPT = """
本次涉及到的信息如下：
git提交范围为 {commit_range},
本次构建的 Jenkins changeSet 提交为 {commits},
构建错误日志为 {build_errors}\n\n
服务器启动日志为 {server_errors}\n\n

严格按照以下 Markdown 格式输出最终结论。禁止添加任何“好的”、“没问题”等前后寒暄词，直接填表输出：

## 🚨 Jenkins构建信息
- **Job / 构建号**：{jenkins_job_name} #{build_number}
- **构建链接**：[Jenkins 构建日志]({build_url}/console)
- **构建耗时**：{duration_ms}ms
- **失败现象**：[一句话描述编译失败/测试失败/部署失败等]
- **核心报错类型**：[例如：TypeError / DependencyResolutionException]
- **相关提交 (Commit)**：[有证据时填写 7 位 Commit ID 和作者；证据不足时写“无法确定”]
- **定位证据**：[引用关键报错行、相关文件路径和对应提交的实际改动；缺失时说明缺失项]

---

## 🔍 代码级根因分析
> [用1-2大白话解释：XX同学在本次提交中修改了 XXX 文件，将原本的 XXX 删除了/改写成了 XXX。但是，这导致了 [结合第一步报错说明具体原因]，从而导致 Jenkins 编译/打包被阻断。]

## 🛠️ 建议修复方案
- **修复建议**：[给出具体的修改建议。如果是代码问题，请在此处提供一个明晰的修改后示例代码块]

只有在提交和报错之间有明确代码证据时，才在回答末尾另起一行输出元数据标签（后台会据此提醒提交人）：
{metadata_format}
"""

LEGACY_METADATA = '$$METADATA:{"email": "相关 Git 作者邮箱", "name": "相关 Git 作者姓名"}$$'
GITHUB_METADATA = '$$METADATA:{"commit_sha": "从本次 changeSet 复制的完整提交 SHA"}$$'
METADATA_TAG = re.compile(r"\$\$METADATA:([^\r\n]*?)\$\$")


@dataclass(frozen=True)
class GitHubBuildReport:
    content: str
    author_open_id: str = ""


def build_analysis_prompt(
    payload: dict, *, logs_via_mcp: bool = False, logs_via_tool: bool = False
) -> str:
    if logs_via_mcp:
        build_errors = "调用 Jenkins MCP 读取控制台，定位与失败相关的日志。"
        server_errors = "按需从同一控制台日志查找启动异常。"
    elif logs_via_tool:
        build_errors = "调用 jenkins 工具的 log 操作读取控制台，定位与失败相关的日志。"
        server_errors = "按需从同一次 log 结果查找启动异常。"
    else:
        build_errors = payload["build_errors"]
        server_errors = payload["server_errors"]
    return ANALYSIS_PROMPT.format(
        jenkins_job_name=payload["jenkins_job_name"],
        build_number=payload["build_number"],
        build_url=payload["build_url"],
        duration_ms=payload["duration_ms"],
        commit_range=payload["commit_range"],
        commits=json.dumps(payload.get("commits", []), ensure_ascii=False),
        build_errors=build_errors,
        server_errors=server_errors,
        metadata_format=GITHUB_METADATA if payload.get("github_repository") else LEGACY_METADATA,
    )


async def format_build_report(payload: dict, content: str) -> str | GitHubBuildReport:
    github_repository = payload.get("github_repository")
    commits = payload.get("commits", [])
    # 按报告首标题裁掉模型额外输出的引导语，保留正文和末尾元数据。
    report_start = content.find("## 🚨 Jenkins构建信息")
    if report_start >= 0:
        content = content[report_start:]
    if not github_repository:
        return content

    tags = list(METADATA_TAG.finditer(content))
    report = METADATA_TAG.sub("", content).strip()
    if len(tags) != 1 or content[tags[0].end() :].strip():
        return GitHubBuildReport(report)
    try:
        metadata = json.loads(tags[0][1])
    except json.JSONDecodeError:
        return GitHubBuildReport(report)
    sha = metadata.get("commit_sha") if isinstance(metadata, dict) else None
    change_set_shas = {item["id"].lower() for item in commits}
    if not isinstance(sha, str) or sha.lower() not in change_set_shas:
        return GitHubBuildReport(report)
    open_id = await asyncio.to_thread(resolve_commit_open_id, github_repository, sha.lower())
    return GitHubBuildReport(report, open_id)

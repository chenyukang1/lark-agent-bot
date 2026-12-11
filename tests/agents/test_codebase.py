import json
import unittest
from unittest.mock import patch

from app.agents.devops.router import DevopsRouterDecision
from app.agents.devops.v2.specialists.codebase import (
    build_analysis_prompt,
    format_build_report,
)
from app.lark.handlers import parse_agent_output


def payload(**overrides) -> dict:
    values = {
        "jenkins_job_name": "test-job",
        "build_number": 42,
        "build_url": "https://example.com/42",
        "duration_ms": 1000,
        "commit_range": "abc1234..def5678",
        "commits": [],
        "build_errors": "build failed",
        "server_errors": "",
    }
    values.update(overrides)
    return values


REPORT = (
    "## 🚨 Jenkins构建信息\n"
    "- **Job / 构建号**：test-job #42\n\n"
    "## 🔍 代码级根因分析\n编译失败\n\n"
    "## 🛠️ 建议修复方案\n修复代码\n"
    '$$METADATA:{"email": "dev@example.com", "name": "Developer"}$$'
)


class BuildReportFormatTest(unittest.IsolatedAsyncioTestCase):
    async def test_removes_preamble_before_report(self):
        for preamble in (
            (
                "Based on my extensive investigation, I now have enough information "
                "to provide my analysis. Here is the final report:\n\n"
            ),
            "好的，以下是分析报告：\n\n",
            "\n\n",
        ):
            with self.subTest(preamble=preamble):
                self.assertEqual(
                    await format_build_report(payload(), preamble + REPORT), REPORT
                )

    async def test_preserves_report_without_preamble(self):
        self.assertEqual(await format_build_report(payload(), REPORT), REPORT)

    async def test_preserves_output_without_report_header(self):
        for content in ("无法完成分析，请检查仓库权限。", ""):
            with self.subTest(content=content):
                self.assertEqual(await format_build_report(payload(), content), content)

    async def test_github_notification_uses_resolved_change_set_author(self):
        sha = "a" * 40
        report = "## 🚨 Jenkins构建信息\n编译失败"
        decision = DevopsRouterDecision(intent="troubleshoot", alias="stage")
        report_payload = payload(github_repository="org/repo", commits=[{"id": sha}])
        with patch(
            "app.agents.devops.v2.specialists.codebase.resolve_commit_open_id"
        ) as resolve:
            for found_sha, open_id in ((sha, "ou_author"), (sha, ""), ("b" * 40, "")):
                with self.subTest(found_sha=found_sha, open_id=open_id):
                    resolve.reset_mock()
                    resolve.return_value = open_id
                    content = await format_build_report(
                        report_payload,
                        report + '\n$$METADATA:{"commit_sha": "' + found_sha + '"}$$',
                    )
                    output = parse_agent_output((decision, content))

                    self.assertEqual(output.report_content, report)
                    self.assertEqual(output.open_id, open_id or None)
                    if open_id:
                        self.assertIn(
                            f'<at user_id="{open_id}">',
                            json.loads(output.notify_content)["text"],
                        )
                    else:
                        self.assertIsNone(output.notify_content)
                    if found_sha == sha:
                        resolve.assert_called_once_with("org/repo", sha)
                    else:
                        resolve.assert_not_called()


class AnalysisPromptTest(unittest.TestCase):
    def test_embeds_build_context_and_evidence_fields(self):
        prompt = build_analysis_prompt(payload())
        self.assertIn("test-job #42", prompt)
        self.assertIn("定位证据", prompt)
        self.assertIn("build failed", prompt)

    def test_optional_log_source_hints_replace_inline_errors(self):
        for kwargs, hint in (
            ({"logs_via_mcp": True}, "Jenkins MCP"),
            ({"logs_via_tool": True}, "jenkins 工具的 log 操作"),
        ):
            with self.subTest(kwargs=kwargs):
                prompt = build_analysis_prompt(
                    {key: value for key, value in payload().items()
                     if key not in ("build_errors", "server_errors")},
                    **kwargs,
                )
                self.assertIn(hint, prompt)

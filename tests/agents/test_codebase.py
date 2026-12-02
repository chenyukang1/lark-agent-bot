import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.agents.devops.router import DevopsRouterDecision
from app.agents.devops.v2.specialists.codebase import CodebaseAgent
from app.lark.handlers import parse_agent_output


class CodebaseOutputTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.agent = CodebaseAgent.__new__(CodebaseAgent)
        self.agent._sub_agent = SimpleNamespace(run=AsyncMock())
        self.payload = json.dumps(
            {
                "project_path": "/unused",
                "git_branch": "main",
                "jenkins_job_name": "test-job",
                "build_number": 42,
                "build_url": "https://example.com/42",
                "duration_ms": 1000,
                "commit_range": "abc1234..def5678",
                "build_errors": "build failed",
                "server_errors": "",
            }
        )
        repository = patch("app.agents.devops.v2.specialists.codebase.GitRepository")
        repository.start()
        self.addCleanup(repository.stop)
        self.report = (
            "## 🚨 Jenkins构建信息\n"
            "- **Job / 构建号**：test-job #42\n\n"
            "## 🔍 代码级根因分析\n编译失败\n\n"
            "## 🛠️ 建议修复方案\n修复代码\n"
            '$$METADATA:{"email": "dev@example.com", "name": "Developer"}$$'
        )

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
                self.agent._sub_agent.run.return_value = preamble + self.report
                self.assertEqual(
                    await self.agent.codebase_analysis(self.payload), self.report
                )

    async def test_preserves_report_without_preamble(self):
        self.agent._sub_agent.run.return_value = self.report
        self.assertEqual(await self.agent.codebase_analysis(self.payload), self.report)
        prompt = self.agent._sub_agent.run.call_args.kwargs["prompt"]
        self.assertIn("test-job #42", prompt)
        self.assertIn("定位证据", prompt)

    async def test_preserves_output_without_report_header(self):
        for content in ("无法完成分析，请检查仓库权限。", ""):
            with self.subTest(content=content):
                self.agent._sub_agent.run.return_value = content
                self.assertEqual(
                    await self.agent.codebase_analysis(self.payload), content
                )

    async def test_github_notification_uses_resolved_change_set_author(self):
        sha = "a" * 40
        report = "## 🚨 Jenkins构建信息\n编译失败"
        payload = json.loads(self.payload)
        payload.update(github_repository="org/repo", commits=[{"id": sha}])
        decision = DevopsRouterDecision(intent="troubleshoot", alias="stage")
        with patch("app.agents.devops.v2.specialists.codebase.resolve_commit_open_id") as resolve:
            for found_sha, open_id in ((sha, "ou_author"), (sha, ""), ("b" * 40, "")):
                with self.subTest(found_sha=found_sha, open_id=open_id):
                    resolve.reset_mock()
                    resolve.return_value = open_id
                    self.agent._sub_agent.run.return_value = (
                        report + '\n$$METADATA:{"commit_sha": "' + found_sha + '"}$$'
                    )
                    content = await self.agent.codebase_analysis(json.dumps(payload))
                    output = parse_agent_output((decision, content))

                    self.assertEqual(output.report_content, report)
                    self.assertEqual(output.open_id, open_id or None)
                    if open_id:
                        self.assertIn(f'<at user_id="{open_id}">', json.loads(output.notify_content)["text"])
                    else:
                        self.assertIsNone(output.notify_content)
                    if found_sha == sha:
                        resolve.assert_called_once_with("org/repo", sha)
                    else:
                        resolve.assert_not_called()

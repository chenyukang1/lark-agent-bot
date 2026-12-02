import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.agents.devops.dependency_index import DependencyRelation
from app.agents.devops.v2.specialists.codebase import CodebaseAgent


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

    async def test_includes_only_related_dependency_leads_in_prompt(self):
        self.agent._sub_agent.run.return_value = self.report
        relation = DependencyRelation(
            consumer_alias="consumer",
            provider_alias="provider",
            interface_name="OrderApi.create",
            protocol_or_usage="OpenFeign HTTP",
            summary="Create orders",
            evidence=("src/OrderClient.java:12",),
            confidence=0.9,
        )
        self.agent._dependency_index = SimpleNamespace(
            relations_for=lambda alias: [relation] if alias == "stage" else []
        )
        payload = json.loads(self.payload)
        payload["alias"] = "stage"

        await self.agent.codebase_analysis(json.dumps(payload))

        prompt = self.agent._sub_agent.run.call_args.kwargs["prompt"]
        self.assertIn("OrderApi.create", prompt)
        self.assertIn("src/OrderClient.java:12", prompt)

    async def test_includes_provider_commit_candidates_in_prompt(self):
        self.agent._sub_agent.run.return_value = self.report
        relation = DependencyRelation(
            consumer_alias="stage",
            provider_alias="backend",
            interface_name="OrderApi.create",
            protocol_or_usage="OpenFeign HTTP",
            summary="Create orders",
            evidence=("src/OrderClient.java:12",),
            confidence=0.9,
        )
        self.agent._dependency_index = SimpleNamespace(
            relations_for=lambda alias: [relation] if alias == "stage" else []
        )
        provider_commits = [
            {
                "provider_alias": "backend",
                "interfaces": ["OrderApi.create"],
                "available": True,
                "commits": [
                    {
                        "commit": "abc1234",
                        "author": "Backend Dev",
                        "email": "backend@example.com",
                        "files": ["src/OrderController.java"],
                    }
                ],
            }
        ]
        payload = json.loads(self.payload)
        payload["alias"] = "stage"

        with patch(
            "app.agents.devops.v2.specialists.codebase.collect_provider_evidence",
            return_value=provider_commits,
        ):
            await self.agent.codebase_analysis(json.dumps(payload))

        prompt = self.agent._sub_agent.run.call_args.kwargs["prompt"]
        self.assertIn("Backend Dev", prompt)
        self.assertIn("src/OrderController.java", prompt)

    async def test_marks_absent_dependency_leads_in_prompt(self):
        self.agent._sub_agent.run.return_value = self.report
        self.agent._dependency_index = SimpleNamespace(relations_for=lambda alias: [])
        payload = json.loads(self.payload)
        payload["alias"] = "stage"

        await self.agent.codebase_analysis(json.dumps(payload))

        prompt = self.agent._sub_agent.run.call_args.kwargs["prompt"]
        self.assertIn("无可用跨仓库依赖线索", prompt)
        self.assertIn("无可用跨仓库候选提交", prompt)

    async def test_preserves_output_without_report_header(self):
        for content in ("无法完成分析，请检查仓库权限。", ""):
            with self.subTest(content=content):
                self.agent._sub_agent.run.return_value = content
                self.assertEqual(
                    await self.agent.codebase_analysis(self.payload), content
                )

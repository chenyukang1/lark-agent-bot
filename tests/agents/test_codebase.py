import json
import unittest
from unittest.mock import MagicMock, patch

from app.agents.devops.v2.agent import DevopsAgentV2
from app.config import Config
from app.lark import handlers


class CodebaseOutputTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        config = Config(jenkins=[], project=[], jenkins_job=[])
        self.enterContext(patch("app.agents.devops.v2.agent.get_config", return_value=config))
        pool = self.enterContext(patch("app.agents.devops.v2.tools.JENKINS_CLIENT_POOL"))
        self.client = pool.get_jenkins_client.return_value
        self.sha = "a" * 40
        self.client.get_failed_build_info.return_value = json.dumps({
            "project_path": "/unused", "build_number": 42, "commits": [{"id": self.sha}],
        })
        self.repo = self.enterContext(patch("app.agents.devops.v2.tools.GitRepository")).return_value
        self.repo.commit_author.return_value = ("Developer", "dev@example.com")
        self.repo.commit_changes.return_value = ("-old\n+new", {"file.py"})
        self.enterContext(patch("app.agents.devops.v2.agent.GitRepository")).return_value.github_repository.return_value = "org/repo"
        self.resolve = self.enterContext(patch("app.agents.devops.v2.agent.resolve_open_id", return_value="ou_author"))
        self.run = self.enterContext(patch("app.agents.devops.v2.agent.query.run"))
        self.report = "## 🚨 Jenkins构建信息\n编译失败\n## 🔍 代码级根因分析\n## 🛠️ 建议修复方案"
        self.tag = f'\n$$METADATA:{{"commit_sha": "{self.sha}"}}$$'

    async def analyze(self):
        return await DevopsAgentV2().analyze_failed_build("stage", 42, MagicMock())

    async def test_removes_preamble_but_preserves_plain_answer(self):
        for content, expected in (("好的，以下是报告：\n" + self.report, self.report),
                                  (self.report, self.report), ("无法完成分析", "无法完成分析")):
            with self.subTest(content=content):
                self.run.return_value = content
                self.assertEqual((await self.analyze()).report_content, expected)

    async def test_only_checked_change_set_commit_can_notify(self):
        async def inspect(request, prompt):
            denied = await request.show_commit({"sha": "b" * 40})
            self.assertTrue(denied["is_error"])
            self.repo.commit_changes.assert_not_called()
            evidence = await request.show_commit({"sha": self.sha})
            self.assertIn("Developer", evidence["content"][0]["text"])
            return self.report + self.tag

        self.run.side_effect = inspect
        output = await self.analyze()
        self.assertEqual(output.report_content, self.report)
        self.resolve.assert_called_once_with("org/repo", self.sha)
        with patch.object(handlers, "get_lark_client") as lark, patch.dict(handlers.card_states, clear=True):
            client = lark.return_value
            client.send_rebuild_card.return_value.data.message_id = "om_rebuild"
            handlers.handle_agent_output("om_card", "chat_id", "chat", output, source_build_number=42)
            self.assertIn("ou_author", client.send_message.call_args.args[0].content)
            self.assertEqual(handlers.card_states["om_rebuild"]["alias"], "stage")
            self.assertEqual(handlers.card_states["om_rebuild"]["source_build_number"], 42)

    async def test_unverified_or_invalid_metadata_never_notifies(self):
        for tag in (self.tag, self.tag.replace(self.sha, "b" * 40), self.tag * 2, self.tag + "\ntext", "$$METADATA:bad$$"):
            with self.subTest(tag=tag):
                self.run.return_value = self.report + tag
                output = await self.analyze()
                self.assertIsNone(output.open_id)
                self.assertNotIn("METADATA", output.report_content)
        self.resolve.assert_not_called()

    async def test_no_failed_build_returns_jenkins_message_without_model(self):
        self.client.get_failed_build_info.return_value = "构建 #42 的状态不是 FAILURE: SUCCESS"
        self.assertEqual((await self.analyze()).report_content, self.client.get_failed_build_info.return_value)
        self.run.assert_not_awaited()

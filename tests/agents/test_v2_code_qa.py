import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from claude_agent_sdk import ResultMessage

from app.agents.devops.v2 import query
from app.agents.devops.v2.agent import DevopsAgentV2
from app.agents.devops.v2.tools import REPORT_SKILL
from app.config import Config


class UnifiedChatTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.agent = DevopsAgentV2()
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = Config(
            jenkins=[],
            project=[{"name": "api", "path": str(self.repo), "semantics_hit_rule": "接口服务"}],
            jenkins_job=[{"name": "api-job", "project": "api", "env": "test", "git_branch": "main"}],
        )
        self.enterContext(patch("app.agents.devops.v2.agent.get_config", return_value=self.config))
        self.enterContext(patch.dict(query._sessions, clear=True))
        self.pool = self.enterContext(patch("app.agents.devops.v2.tools.JENKINS_CLIENT_POOL"))
        self.client = self.pool.get_jenkins_client.return_value
        self.server = self.enterContext(patch.object(query, "create_sdk_mcp_server", wraps=query.create_sdk_mcp_server))
        self.options = []

    async def chat(self, text, action=None, user="user"):
        async def model(prompt, options):
            self.options.append(options)
            tools = {t.name: t.handler for t in self.server.call_args.kwargs["tools"]}
            if action:
                await action(prompt, tools, options)
            yield ResultMessage("success", 1, 1, False, 1, "session", result="answer")

        with patch.object(query, "query", model):
            if isinstance(text, bytes):
                return await self.agent.handle_image_query("chat", user, text, MagicMock())
            return await self.agent.handle_user_query("chat", user, text, MagicMock())

    async def test_chat_and_code_share_prompt_and_resume_only_same_user(self):
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        (self.repo / "api.py").write_text("def handler(): pass\n")
        subprocess.run(["git", "add", "api.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.com",
                        "-c", "commit.gpgsign=false", "commit", "-qm", "test"], cwd=self.repo, check=True)

        async def search(prompt, tools, options):
            self.assertEqual(prompt, "接口在哪实现？")
            version = await tools["resolve_revision"]({"alias": "api"})
            sha = json.loads(version["content"][0]["text"])["sha"]
            result = await tools["search_code"]({"alias": "api", "sha": sha, "query": "handler"})
            self.assertIn("api.py:L1", result["content"][0]["text"])

        general = await self.chat("什么是 CI？")
        code = await self.chat("接口在哪实现？", search)
        await self.chat("你好", user="other")
        self.assertEqual([o.resume for o in self.options], [None, "session", None])
        self.assertEqual(len({o.system_prompt for o in self.options}), 1)
        self.assertIn("接口服务", self.options[0].system_prompt)
        self.assertNotIn(str(self.repo), self.options[0].system_prompt)
        self.assertEqual(general.report_type, "general_qa")
        self.assertEqual((code.report_type, code.alias, code.report_content), ("code_qa", "api", "answer"))
        self.pool.get_jenkins_client.assert_not_called()

    async def test_unknown_project_lists_configured_choices(self):
        async def search(prompt, tools, options):
            result = await tools["resolve_revision"]({"alias": "unknown"})
            self.assertTrue(result["is_error"])
            self.assertIn("api", result["content"][0]["text"])

        await self.chat("unknown 项目的入口？", search)

    async def test_failure_requires_skill_and_binds_requested_number(self):
        self.client.get_failed_build_info.return_value = json.dumps({
            "build_number": 42, "project_path": str(self.repo), "build_errors": "compile error",
        })

        async def diagnose(prompt, tools, options):
            self.assertEqual(options.skills, [REPORT_SKILL])
            self.assertIn(REPORT_SKILL, options.system_prompt)
            self.assertNotIn("## 🚨 Jenkins构建信息", options.system_prompt)
            root = Path(options.plugins[0]["path"])
            self.assertEqual(json.loads((root / ".claude-plugin/plugin.json").read_text())["name"], "devops")
            self.assertTrue((root / "skills/jenkins-failure-report/SKILL.md").is_file())
            args = {"job": "test:api-job", "build_number": 42}
            self.assertTrue((await tools["get_failed_build"](args))["is_error"])
            self.pool.get_jenkins_client.assert_not_called()
            hook = options.hooks["PostToolUse"][0].hooks[0]
            await hook({"tool_input": {"skill": REPORT_SKILL}}, "id", {})
            self.assertTrue((await tools["trigger_build"]({"job": args["job"]}))["is_error"])
            data = await tools["get_failed_build"](args)
            self.assertIn("compile error", data["content"][0]["text"])
            self.assertNotIn(str(self.repo), data["content"][0]["text"])

        result = await self.chat("test:api-job #42 打包失败", diagnose)
        self.assertEqual((result.report_type, result.alias), ("troubleshoot", "test:api-job"))
        self.client.get_failed_build_info.assert_called_once_with(42)
        self.client.get_latest_failed_build_info.assert_not_called()
        self.client.trigger_jenkins_build.assert_not_called()

    async def test_image_can_diagnose_latest_failure_but_cannot_submit(self):
        self.client.get_latest_failed_build_info.return_value = "当前没有失败构建记录"

        async def diagnose(prompt, tools, options):
            self.assertNotIn("trigger_build", tools)
            message = await anext(prompt)
            self.assertEqual(message["message"]["content"][1]["source"]["media_type"], "image/png")
            await options.hooks["PostToolUse"][0].hooks[0]({"tool_input": {"skill": REPORT_SKILL}}, "id", {})
            await tools["get_failed_build"]({"job": "test:api-job"})

        result = await self.chat(b"\x89PNG\r\n\x1a\n", diagnose)
        self.assertEqual(result.report_content, "当前没有失败构建记录")
        self.client.get_latest_failed_build_info.assert_called_once_with()

    async def test_package_uses_jenkins_result_and_submits_once(self):
        self.client.trigger_jenkins_build.return_value = "触发 Jenkins 打包失败: 正在执行"

        async def submit(prompt, tools, options):
            trigger = tools["trigger_build"]
            self.assertTrue((await trigger({"job": "api-job"}))["is_error"])
            self.pool.get_jenkins_client.assert_not_called()
            await trigger({"job": "test:api-job"})
            self.assertTrue((await trigger({"job": "test:api-job"}))["is_error"])

        result = await self.chat("请打包 test:api-job", submit)
        self.assertEqual(result.report_type, "package")
        self.assertEqual(result.report_content, self.client.trigger_jenkins_build.return_value)
        self.client.trigger_jenkins_build.assert_called_once_with()

    async def test_model_error_after_submission_preserves_queue_receipt(self):
        self.client.trigger_jenkins_build.return_value = "已触发 Jenkins 打包任务，队列 ID：123"

        async def submit(prompt, tools, options):
            await tools["trigger_build"]({"job": "test:api-job"})
            raise RuntimeError("model unavailable")

        result = await self.chat("请打包 test:api-job", submit)
        self.assertEqual(result.report_content, self.client.trigger_jenkins_build.return_value)
        self.client.trigger_jenkins_build.assert_called_once_with()

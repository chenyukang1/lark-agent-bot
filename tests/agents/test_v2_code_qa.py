import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.agents.devops.router import DevopsRouterDecision
from app.agents.devops.v2.agent import DevopsAgentV2
from app.config import CodebaseConfig


def _config(alias: str) -> CodebaseConfig:
    return CodebaseConfig(
        alias=alias,
        project_path=f"/tmp/{alias}",
        git_branch="main",
        semantics_hit_rule=alias,
    )


class CodeQaTest(unittest.IsolatedAsyncioTestCase):
    def _agent(self, decision: DevopsRouterDecision) -> DevopsAgentV2:
        agent = DevopsAgentV2.__new__(DevopsAgentV2)
        agent.router = MagicMock()
        agent.router.route.return_value = decision
        self.answer = self.enterContext(patch("app.agents.devops.v2.query.code_qa", return_value="answer"))
        return agent

    async def test_code_question_uses_requested_codebase(self):
        config = _config("api")
        agent = self._agent(DevopsRouterDecision(intent="code_qa", alias="api"))
        progress = MagicMock()

        with patch(
            "app.agents.devops.v2.agent.get_config",
            return_value=SimpleNamespace(codebase={"api": config}),
        ):
            decision, content = await agent.handle_user_query(
                "chat", "user", "接口在哪实现？", progress
            )

        self.assertEqual(decision.intent, "code_qa")
        self.assertEqual(content, "answer")
        self.answer.assert_awaited_once_with("接口在哪实现？", config)

    async def test_code_question_without_alias_uses_only_codebase(self):
        config = _config("api")
        agent = self._agent(DevopsRouterDecision(intent="code_qa"))
        progress = MagicMock()

        with patch(
            "app.agents.devops.v2.agent.get_config",
            return_value=SimpleNamespace(codebase={"api": config}),
        ):
            _, content = await agent.handle_user_query(
                "chat", "user", "接口在哪实现？", progress
            )

        self.assertEqual(content, "answer")
        self.answer.assert_awaited_once_with("接口在哪实现？", config)

    async def test_code_question_without_alias_asks_for_project(self):
        configs = {"api": _config("api"), "web": _config("web")}
        agent = self._agent(DevopsRouterDecision(intent="code_qa"))
        progress = MagicMock()

        with patch(
            "app.agents.devops.v2.agent.get_config",
            return_value=SimpleNamespace(codebase=configs),
        ):
            _, content = await agent.handle_user_query(
                "chat", "user", "接口在哪实现？", progress
            )

        self.assertIn("api", content)
        self.assertIn("web", content)
        self.answer.assert_not_awaited()

    async def test_code_question_with_unknown_alias_lists_projects(self):
        configs = {"api": _config("api"), "web": _config("web")}
        agent = self._agent(DevopsRouterDecision(intent="code_qa", alias="unknown"))
        progress = MagicMock()

        with patch(
            "app.agents.devops.v2.agent.get_config",
            return_value=SimpleNamespace(codebase=configs),
        ):
            _, content = await agent.handle_user_query(
                "chat", "user", "接口在哪实现？", progress
            )

        self.assertIn("unknown", content)
        self.assertIn("api", content)
        self.assertIn("web", content)
        self.answer.assert_not_awaited()

import json
import threading
import unittest
from unittest.mock import patch

from claude_agent_sdk import ResultMessage
from github import GithubException
from mcp.shared.memory import create_connected_server_and_client_session

from app.agents.devops.v2 import query
from app.agents.devops.v2.tools import DevopsTools
from app.config import Config


class GitHubToolsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.context = DevopsTools(Config(
            jenkins=[], jenkins_job=[{"name": "api", "project": "api", "env": "test", "git_branch": "main"}],
            project=[{"name": "api", "path": "/private/api", "semantics_hit_rule": "接口服务"}],
        ))
        self.tools = {t.name: t.handler for t in self.context.definitions(allow_build=True)}
        self.git = self.enterContext(patch("app.agents.devops.v2.tools.GitRepository"))
        self.git.return_value.github_repository.return_value = "org/api"
        self.enterContext(patch.dict("os.environ", {"GITHUB_TOKEN": "test-token"}))
        self.request = self.enterContext(patch("github.Requester.Requester.requestJsonAndCheck"))
        self.sha = "a" * 40
        self.commit = {
            "sha": self.sha, "html_url": "https://github.com/org/api/commit/" + self.sha,
            "author": {"id": 123, "login": "alice"}, "commit": {"message": "fix\nprivate details"},
            "files": [{"filename": "main.py", "status": "modified", "additions": 2,
                       "deletions": 1, "patch": "private patch"}],
        }

    async def read(self, name, **args):
        result = await self.tools[name](args)
        self.assertFalse(result["is_error"], result)
        return json.loads(result["content"][0]["text"])

    async def test_injected_mcp_tools_reject_invalid_parameters(self):
        async def model(prompt, options):
            server = options.mcp_servers["devops"]["instance"]
            async with create_connected_server_and_client_session(server) as client:
                names = {t.name for t in (await client.list_tools()).tools if t.name.startswith("github_")}
                self.assertEqual(names, {
                    "github_list_branches", "github_list_commits", "github_get_commit",
                    "github_list_pull_requests", "github_get_pull_request",
                })
                for name in names:
                    self.assertIn(f"mcp__devops__{name}", options.allowed_tools)
                for args in ({"number": 0}, {"number": 1, "repository": "other/repo"}):
                    result = await client.call_tool("github_get_pull_request", {"alias": "api", **args})
                    self.assertTrue(result.isError)
                self.request.assert_not_called()
                self.request.return_value = ({}, [self.commit])
                result = await client.call_tool("github_list_commits", {"alias": "api"})
                self.assertFalse(result.isError)
                self.assertIn(self.sha, result.content[0].text)
            yield ResultMessage("success", 1, 1, False, 1, "session", result="answer")

        with patch.object(query, "query", model), patch.dict(query._sessions, clear=True):
            await query.run(self.context, "查 api 项目最新提交", thread_id="chat")
        self.assertEqual(self.context.code_alias, "api")

    async def test_branches_scoped_to_configured_remote_off_event_loop(self):
        main_thread = threading.get_ident()

        def respond(verb, url, **kwargs):
            self.assertNotEqual(threading.get_ident(), main_thread)
            self.assertEqual((verb, url), ("GET", "/repos/org/api/branches"))
            self.assertEqual(kwargs["parameters"], {"per_page": 20, "page": 2})
            return {}, [{"name": "main", "commit": {"sha": self.sha}}]

        self.request.side_effect = respond
        data = await self.read("github_list_branches", alias="api", page=2)
        self.assertEqual(data["branches"], [{"name": "main", "sha": self.sha}])
        self.assertEqual(data["repository"], "org/api")
        self.git.assert_called_once_with("/private/api")
        with patch("app.agents.devops.v2.tools.JENKINS_CLIENT_POOL") as pool:
            self.assertTrue((await self.tools["trigger_build"]({"job": "test:api"}))["is_error"])
            pool.get_jenkins_client.assert_not_called()

    async def test_history_and_commit_details_are_bounded(self):
        self.request.return_value = ({}, [self.commit])
        data = await self.read("github_list_commits", alias="api", ref="feature/x", path="main.py")
        self.assertEqual(self.request.call_args.kwargs["parameters"],
                         {"sha": "feature/x", "path": "main.py", "per_page": 20})
        self.assertEqual(data["commits"][0]["author"], "alice")
        self.assertNotIn("private", str(data))
        self.commit["files"] *= 55
        self.request.return_value = ({}, self.commit)
        detail = await self.read("github_get_commit", alias="api", sha=self.sha)
        self.assertEqual(detail["author_id"], 123)
        self.assertEqual(len(detail["files"]), 50)
        self.assertTrue(detail["truncated"])
        self.assertNotIn("private", str(detail))

    async def test_pull_requests_include_merge_state_and_file_stats(self):
        pr = {
            "number": 7, "title": "fix", "html_url": "https://github.com/org/api/pull/7",
            "head": {"ref": "fix", "sha": self.sha}, "base": {"ref": "main"},
            "user": {"login": "alice"}, "state": "closed", "merged_at": "2026-01-01T00:00:00Z",
        }
        self.request.side_effect = [({}, [pr]), ({}, pr), ({}, self.commit["files"])]
        data = await self.read("github_list_pull_requests", alias="api", base="main", state="closed")
        self.assertEqual(data["pull_requests"][0]["state"], "merged")
        self.assertEqual(self.request.call_args.kwargs["parameters"]["base"], "main")
        detail = await self.read("github_get_pull_request", alias="api", number=7)
        self.assertEqual(detail["files"][0]["path"], "main.py")
        self.assertNotIn("private patch", str(detail))
        self.assertEqual(self.request.call_args.args[:2], ("GET", "/repos/org/api/pulls/7/files"))

    async def test_build_limits_github_to_change_set_without_granting_notification(self):
        self.context.skill_loaded = True
        self.context.build = {"project_path": "/build", "commits": [{"id": self.sha}]}
        self.assertTrue((await self.tools["github_list_branches"]({"alias": "api"}))["is_error"])
        self.assertTrue((await self.tools["github_get_commit"]({"sha": "b" * 40}))["is_error"])
        self.request.assert_not_called()
        self.request.return_value = ({}, self.commit)
        data = await self.read("github_get_commit", sha=self.sha)
        self.assertEqual(data["sha"], self.sha)
        self.git.assert_called_once_with("/build")
        self.assertFalse(self.context.checked_commits)

    async def test_missing_project_non_github_and_api_errors_are_safe(self):
        branches = self.tools["github_list_branches"]
        self.assertTrue((await branches({"alias": "other/repo"}))["is_error"])
        self.git.assert_not_called()
        self.git.return_value.github_repository.return_value = ""
        self.assertTrue((await branches({"alias": "api"}))["is_error"])
        self.request.assert_not_called()
        self.git.return_value.github_repository.return_value = "org/api"
        for exc in (GithubException(403, {"message": "private"}, {}), TimeoutError("private")):
            self.request.side_effect = exc
            result = await branches({"alias": "api"})
            self.assertTrue(result["is_error"])
            self.assertNotIn("private", str(result))

import json
import unittest
from unittest.mock import MagicMock, patch

from app.agents.devops.v2.agent import DevopsAgentV2
from app.config import CodebaseConfig, Config, JenkinsCredentials
from app.tools.jenkins import JenkinsBuildException, JenkinsClient


class GitHubCodebaseConfig(CodebaseConfig):
    github_repository: str


class ExactBuildTest(unittest.IsolatedAsyncioTestCase):
    async def test_agent_analyzes_requested_build_without_routing(self):
        config = Config(jenkins=[], project=[], jenkins_job=[])
        with (
            patch("app.agents.devops.v2.agent.get_config", return_value=config),
            patch("app.agents.devops.v2.tools.JENKINS_CLIENT_POOL") as pool,
            patch("app.agents.devops.v2.agent.query.run", return_value="report") as run,
        ):
            client = pool.get_jenkins_client.return_value
            client.get_failed_build_info.return_value = '{"build_number": 41, "project_path": "/private/repo"}'
            output = await DevopsAgentV2().analyze_failed_build("stage", 41, MagicMock())

        self.assertEqual((output.report_type, output.alias, output.report_content), ("troubleshoot", "stage", "report"))
        client.get_failed_build_info.assert_called_once_with(41)
        client.get_latest_failed_build_info.assert_not_called()
        request, prompt = run.await_args.args
        self.assertEqual(prompt, '/devops:jenkins-failure-report {"build_number": 41}')
        self.assertEqual({t.name for t in request.definitions(allow_build=False)}, {"show_commit", "github_get_commit"})

    async def test_jenkins_rejects_non_failed_build(self):
        config = CodebaseConfig(
            alias="stage", project_path="/tmp/repo",
            git_branch="main", semantics_hit_rule="stage",
        )
        with patch("app.tools.jenkins.jenkins.Jenkins") as factory:
            factory.return_value.get_build_info.return_value = {"result": "SUCCESS"}
            client = JenkinsClient(
                config, job_name="job",
                credentials=JenkinsCredentials(url="https://example.com", user="user", token="token"),
            )
            with self.assertRaises(JenkinsBuildException):
                client.get_failed_build_info(41)
            factory.return_value.get_build_console_output.assert_not_called()

    async def test_jenkins_payload_uses_requested_build_and_its_changes(self):
        config = CodebaseConfig(
            alias="stage", project_path="/tmp/repo",
            git_branch="main", semantics_hit_rule="stage",
        )
        with patch("app.tools.jenkins.jenkins.Jenkins") as factory:
            server = factory.return_value
            server.get_build_info.return_value = {
                "result": "FAILURE", "url": "https://example.com/job/41/",
                "changeSet": {"items": [{"commitId": "abc123", "msg": "change"}]},
            }
            server.get_build_console_output.return_value = "BUILD FAILURE\nerror"
            payload = json.loads(JenkinsClient(
                config, job_name="job",
                credentials=JenkinsCredentials(url="https://example.com", user="user", token="token"),
            ).get_failed_build_info(41))
            server.get_job_info.assert_not_called()
            server.get_build_info.assert_called_once_with("job", 41)
        self.assertEqual(payload["build_number"], 41)
        self.assertEqual(payload["commits"], [{"id": "abc123", "message": "change"}])

    async def test_github_repository_and_pipeline_change_set_reach_analysis(self):
        config = GitHubCodebaseConfig(
            alias="stage", project_path="/tmp/repo",
            git_branch="main", semantics_hit_rule="stage", github_repository="org/repo",
        )
        sha = "a" * 40
        with patch("app.tools.jenkins.jenkins.Jenkins") as factory:
            server = factory.return_value
            server.get_build_info.return_value = {
                "result": "FAILURE", "url": "https://example.com/job/41/",
                "changeSet": None,
                "changeSets": [{"items": [{"commitId": sha, "msg": "change"}]}],
            }
            server.get_build_console_output.return_value = "BUILD FAILURE\nerror"
            payload = json.loads(JenkinsClient(
                config, job_name="job",
                credentials=JenkinsCredentials(url="https://example.com", user="user", token="token"),
            ).get_failed_build_info(41))
        self.assertEqual(payload["github_repository"], "org/repo")
        self.assertEqual(payload["commits"], [{"id": sha, "message": "change"}])

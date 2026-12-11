import json
import unittest
from unittest.mock import patch

from app.config import CodebaseConfig
from app.tools.jenkins import JenkinsClient


class ExactBuildTest(unittest.IsolatedAsyncioTestCase):
    async def test_jenkins_reports_non_failed_build_without_reading_console(self):
        config = CodebaseConfig(
            alias="stage", jenkins_job_name="job", jenkins_url="https://example.com",
            jenkins_user="user", jenkins_token="token", project_path="/tmp/repo",
            git_branch="main", semantics_hit_rule="stage",
        )
        with patch("app.tools.jenkins.jenkins.Jenkins") as factory:
            factory.return_value.get_build_info.return_value = {"result": "SUCCESS"}
            client = JenkinsClient(config)
            self.assertEqual(client.get_failed_build_info(41), "构建 #41 的状态不是 FAILURE: SUCCESS")
            factory.return_value.get_build_console_output.assert_not_called()

    async def test_jenkins_payload_uses_requested_build_and_its_changes(self):
        config = CodebaseConfig(
            alias="stage", jenkins_job_name="job", jenkins_url="https://example.com",
            jenkins_user="user", jenkins_token="token", project_path="/tmp/repo",
            git_branch="main", semantics_hit_rule="stage",
        )
        with patch("app.tools.jenkins.jenkins.Jenkins") as factory:
            server = factory.return_value
            server.get_build_info.return_value = {
                "result": "FAILURE", "url": "https://example.com/job/41/",
                "changeSet": {"items": [{"commitId": "abc123", "msg": "change"}]},
            }
            server.get_build_console_output.return_value = "BUILD FAILURE\nerror"
            payload = json.loads(JenkinsClient(config).get_failed_build_info(41))
            server.get_job_info.assert_not_called()
            server.get_build_info.assert_called_once_with("job", 41)
        self.assertEqual(payload["build_number"], 41)
        self.assertEqual(payload["commits"], [{"id": "abc123", "message": "change"}])

    async def test_github_repository_and_pipeline_change_set_reach_analysis(self):
        config = CodebaseConfig(
            alias="stage", jenkins_job_name="job", jenkins_url="https://example.com",
            jenkins_user="user", jenkins_token="token", project_path="/tmp/repo",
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
            payload = json.loads(JenkinsClient(config).get_failed_build_info(41))
        self.assertEqual(payload["github_repository"], "org/repo")
        self.assertEqual(payload["commits"], [{"id": sha, "message": "change"}])

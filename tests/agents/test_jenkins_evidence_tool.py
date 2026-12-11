import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.agents.devops.v2 import claude_session

_FULL = "a" * 40
_SHORT = "abc123"
_REPORT = {
    "jenkins_job_name": "API",
    "build_number": 842,
    "build_url": "https://jenkins.invalid/842",
    "duration_ms": 1200,
    "commit_range": "abc1234..def5678",
    "commits": [{"id": _FULL, "message": "change"}, {"id": _SHORT, "message": "short"}],
    "github_repository": "org/private",
}


def config() -> SimpleNamespace:
    return SimpleNamespace(
        alias="api",
        jenkins_job_name="API",
        jenkins_url="https://jenkins.invalid",
        jenkins_user="user",
        jenkins_token="secret-token",
        project_path="/missing/repo",
        git_branch="main",
        semantics_hit_rule="包含 api 且提到失败",
        github_repository="org/private",
    )


class JenkinsEvidenceToolTest(unittest.TestCase):
    def setUp(self):
        patchers = [
            patch.object(claude_session, "get_config", return_value={
                "codebase_configs": {"api": config()},
            }),
            patch.object(claude_session, "JENKINS_CLIENT_POOL"),
            patch.object(claude_session, "GitRepository"),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = claude_session.JENKINS_CLIENT_POOL.get_jenkins_client.return_value

    def bound(self) -> dict:
        return {"build": None, "report": None}

    def test_projects_lists_discovery_data_without_credentials(self):
        output = json.loads(claude_session._read_jenkins({"op": "projects"}, self.bound()))

        self.assertEqual(output, [{
            "alias": "api",
            "job": "API",
            "description": "包含 api 且提到失败",
            "branch": "main",
        }])
        self.assertNotIn("secret-token", json.dumps(output))

    def test_latest_failure_binds_build_and_returns_report_instructions(self):
        self.client.get_job_info.return_value = {"lastFailedBuild": {"number": 842}}
        self.client.get_failed_build_metadata.return_value = dict(_REPORT)

        bound = self.bound()
        output = json.loads(claude_session._read_jenkins({"op": "latest_failure", "alias": "api"}, bound))

        self.assertEqual(bound["build"], {
            "alias": "api", "job": "API", "number": 842, "commits": [_FULL],
        })
        self.assertEqual(bound["report"], _REPORT)
        self.assertEqual(output["build_number"], 842)
        self.assertIn("jenkins 工具的 log 操作", output["report_instructions"])
        self.client.get_failed_build_metadata.assert_called_once_with(842)

    def test_latest_failure_without_failures_returns_a_message(self):
        self.client.get_job_info.return_value = {"lastFailedBuild": None}

        bound = self.bound()
        output = claude_session._read_jenkins({"op": "latest_failure", "alias": "api"}, bound)

        self.assertIn("没有失败构建记录", output)
        self.assertIsNone(bound["build"])
        self.client.get_failed_build_metadata.assert_not_called()

    def test_build_reports_non_failure_status_verbatim(self):
        self.client.get_failed_build_metadata.return_value = "构建 #41 的状态不是 FAILURE: SUCCESS"

        output = claude_session._read_jenkins({"op": "build", "alias": "api", "number": 41}, self.bound())

        self.assertEqual(output, "构建 #41 的状态不是 FAILURE: SUCCESS")

    def test_log_uses_explicit_or_bound_build_number(self):
        self.client.get_build_console_output.return_value = "log"
        self.client.extract_jenkins_build_errors.return_value = "BUILD FAILURE\nerror"

        bound = self.bound()
        self.assertEqual(
            claude_session._read_jenkins({"op": "log", "alias": "api", "number": 41}, bound),
            "BUILD FAILURE\nerror",
        )
        self.client.get_build_console_output.assert_called_with(41)

        bound["build"] = {"alias": "api", "job": "API", "number": 842, "commits": []}
        claude_session._read_jenkins({"op": "log"}, bound)
        self.client.get_build_console_output.assert_called_with(842)

    def test_unknown_alias_and_unknown_operation_are_rejected(self):
        for args in (
            {"op": "latest_failure", "alias": "unknown"},
            {"op": "log", "alias": "unknown", "number": 1},
            {"op": "delete", "alias": "api"},
        ):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    claude_session._read_jenkins(args, self.bound())

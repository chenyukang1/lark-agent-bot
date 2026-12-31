import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.config import Config, JenkinsConfig, JenkinsJobConfig, LarkConfig, ProjectConfig
from app.webhook import app as webhook


class BuildStartWebhookTest(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "job_name": "staging-job",
            "build_number": 42,
            "build_url": "https://example.com/42",
            "phase": "CHECKOUT_COMPLETED",
        }
        self.config = Config(
            jenkins=[JenkinsConfig(env="test", url="https://example.com", user="bot", token="token")],
            jenkins_job=[JenkinsJobConfig(name="staging-job", env="test", project="stage", git_branch="main")],
            project=[ProjectConfig(name="stage", path="/tmp/stage", semantics_hit_rule="stage")],
            lark=LarkConfig(notify_chat_id="oc_test"),
        )
        self.enterContext(patch.object(webhook, "get_config", return_value=self.config))
        patcher = patch.object(webhook, "jenkins_start_callback", new_callable=AsyncMock)
        self.callback = patcher.start()
        self.addCleanup(patcher.stop)
        self.client = self.enterContext(TestClient(webhook.app))

    def test_accepts_configured_job_name_and_alias(self):
        for job_name in ("staging-job", "stage"):
            with self.subTest(job_name=job_name):
                self.callback.reset_mock()
                response = self.client.post(
                    "/webhook/jenkins/build_start",
                    json=dict(self.payload, job_name=job_name),
                )
                self.assertEqual(response.status_code, 202)
                self.assertTrue(response.json()["accepted"])
                self.callback.assert_awaited_once()
                self.assertEqual(self.callback.call_args.args[0].job_name, "staging-job")

    def test_build_url_selects_environment_for_same_job_name(self):
        self.config.jenkins.append(JenkinsConfig(env="stage", url="https://stage.example.com", user="bot", token="token"))
        self.config.jenkins_job.append(JenkinsJobConfig(name="staging-job", env="stage", project="stage", git_branch="stage"))
        for env, branch, url in (
            ("test", "main", "https://example.com/42"),
            ("stage", "stage", "https://stage.example.com/job/staging-job/42"),
        ):
            response = self.client.post("/webhook/jenkins/build_start", json=dict(self.payload, build_url=url))
            self.assertEqual(response.status_code, 202)
            event = self.callback.call_args.args[0]
            self.assertEqual(event.job_name, f"{env}:staging-job")
            self.assertEqual(event.codebase_confg.git_branch, branch)
        self.callback.reset_mock()
        response = self.client.post("/webhook/jenkins/build_start", json=dict(self.payload, build_url="https://unknown/42"))
        self.assertEqual(response.status_code, 400)
        self.callback.assert_not_called()

    def test_rejects_unknown_job_without_dispatch(self):
        response = self.client.post(
            "/webhook/jenkins/build_start",
            json=dict(self.payload, job_name="unknown-job"),
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("unknown-job", response.json()["detail"])
        self.callback.assert_not_called()

    def test_ignores_other_phases_before_checkout_dispatch(self):
        for phase in ("STARTED", "COMPLETED", "FAILED", "UNKNOWN", "", None):
            with self.subTest(phase=phase):
                response = self.client.post(
                    "/webhook/jenkins/build_start",
                    json=dict(self.payload, phase=phase),
                )
                self.assertEqual(response.status_code, 202)
                self.assertTrue(response.json()["accepted"])
                self.assertFalse(response.json()["analyzing"])
                self.callback.assert_not_called()

        without_phase = dict(self.payload)
        without_phase.pop("phase")
        response = self.client.post("/webhook/jenkins/build_start", json=without_phase)
        self.assertEqual(response.status_code, 202)
        self.assertFalse(response.json()["analyzing"])
        self.callback.assert_not_called()

        response = self.client.post("/webhook/jenkins/build_start", json=self.payload)
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json()["analyzing"])
        self.callback.assert_awaited_once()
        self.assertEqual(self.callback.call_args.args[0].phase, "CHECKOUT_COMPLETED")

    def test_rejects_ambiguous_job_without_dispatch(self):
        self.config.jenkins_job.append(JenkinsJobConfig(name="other-job", env="test", project="stage", git_branch="main"))
        response = self.client.post(
            "/webhook/jenkins/build_start", json=dict(self.payload, job_name="stage")
        )
        self.assertEqual(response.status_code, 400)
        self.callback.assert_not_called()

    def test_rejects_invalid_payload_without_dispatch(self):
        response = self.client.post(
            "/webhook/jenkins/build_start",
            json=dict(self.payload, build_number=0),
        )
        self.assertEqual(response.status_code, 422)
        self.callback.assert_not_called()

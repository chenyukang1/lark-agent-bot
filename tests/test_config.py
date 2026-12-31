import os
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from fastapi.testclient import TestClient

from app.agents.devops.v3.agent import DevopsAgentV3
from app.config import get_config, init_config
from app.lark.client import LarkClient
from app.tools.jenkins import JenkinsClientPool
from app.webhook.app import app as webhook_app


class ConfigFileTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "config.yaml"
        self.example = (Path(__file__).resolve().parents[1] / "config.example.yaml").read_text(encoding="utf-8")
        self.path.write_text(self.example, encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {
            "CONFIG_PATH": str(self.path),
            "APP_SECRET": "fixture-lark-secret",
            "DASHSCOPE_API_HOST": "https://dashscope.example.com/v1",
            "DASHSCOPE_API_KEY": "fixture-dashscope-key",
            "JENKINS_TEST_TOKEN": "fixture-token",
            "JENKINS_STAGE_TOKEN": "fixture-stage-token",
        }, clear=True))
        get_config.cache_clear()
        self.addCleanup(get_config.cache_clear)

    def test_job_uses_its_configured_account_and_codebase(self):
        token = "fixture-token: #"
        os.environ["JENKINS_TEST_TOKEN"] = token
        init_config()
        config = get_config()
        pool = JenkinsClientPool()
        with patch("app.tools.jenkins.jenkins.Jenkins") as sdk:
            client = pool.get_jenkins_client("test:example-project-devops")
            self.assertIs(pool.get_jenkins_client("test:example-project-devops"), client)
            client.get_build_info(42)
        account = config.jenkins[0]
        sdk.assert_called_once_with(url=account.url, username=account.user, password=token)
        sdk.return_value.get_build_info.assert_called_once_with("example-project-devops", 42)
        self.assertNotIn(token, repr(account))

    def test_init_config_reports_missing_job_references(self):
        data = yaml.safe_load(self.example)
        data["jenkins_job"][0]["env"] = "unknown-account"
        data["jenkins_job"][1]["project"] = "unknown-project"
        self.path.write_text(yaml.safe_dump(data), encoding="utf-8")

        with self.assertRaises(ValueError) as error:
            init_config()
        self.assertIn("jenkins_job.0.env", str(error.exception))
        self.assertIn("jenkins_job.1.project", str(error.exception))
        self.assertNotIn(os.environ["JENKINS_TEST_TOKEN"], str(error.exception))

    def test_reports_missing_jenkins_token(self):
        del os.environ["JENKINS_TEST_TOKEN"]
        with self.assertRaisesRegex(ValueError, r"jenkins\.0\.token.*JENKINS_TEST_TOKEN"):
            get_config()

    def test_invalid_jenkins_token_does_not_appear_in_startup_traceback(self):
        data = yaml.safe_load(self.example)
        data["jenkins"][0]["token"] = ["${JENKINS_TEST_TOKEN}"]
        self.path.write_text(yaml.safe_dump(data), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, r"jenkins\.0\.token"):
            try:
                get_config()
            except ValueError:
                self.assertNotIn(os.environ["JENKINS_TEST_TOKEN"], traceback.format_exc())
                raise

    def test_expands_environment_references_in_yaml_values(self):
        data = yaml.safe_load(self.example)
        data["agent"]["dashscope_api_host"] = "${CONFIG_TEST_API_HOST}"
        data["project"][0]["semantics_hit_rule"] = "${CONFIG_TEST_RULE}"
        data["project"].append(dict(name="project_2", path="/tmp/other", semantics_hit_rule="literal ${UNDEFINED}"))
        data["lark"]["user"]["${UNDEFINED}"] = "${CONFIG_TEST_USER}"
        self.path.write_text(yaml.safe_dump(data), encoding="utf-8")
        os.environ.update(
            CONFIG_TEST_API_HOST="https://agent.example.com/v1",
            CONFIG_TEST_RULE="key: # comment\n${UNDEFINED}",
            CONFIG_TEST_USER="ou_fixture",
        )

        config = get_config()

        self.assertEqual(config.agent.dashscope_api_host, "https://agent.example.com/v1")
        projects = config.codebase
        self.assertEqual(projects["lark-bot"].semantics_hit_rule, "key: # comment\n${UNDEFINED}")
        self.assertEqual(projects["project_2"].semantics_hit_rule, "literal ${UNDEFINED}")
        self.assertEqual(config.lark.user["${UNDEFINED}"], "ou_fixture")

    def test_missing_environment_reference_names_the_config_field(self):
        data = yaml.safe_load(self.example)
        data["project"][0]["path"] = "${MISSING_PROJECT_PATH}"
        self.path.write_text(yaml.safe_dump(data), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, r"project\.0\.path.*MISSING_PROJECT_PATH"):
            get_config()

    def test_webhook_lifespan_uses_existing_environment(self):
        with patch("app.webhook.app.load_dotenv") as load, TestClient(webhook_app) as client:
            self.assertEqual(client.get("/health").json(), {"status": "ok"})
        load.assert_not_called()

    def test_standalone_v3_uses_existing_environment(self):
        with (
            patch("app.agents.devops.v3.agent.ChatOpenAI") as model,
            patch("app.agents.devops.v3.agent.AgentHarness"),
        ):
            DevopsAgentV3(tools=[])
        self.assertEqual(model.call_args.kwargs["api_key"], "fixture-dashscope-key")

    def test_lark_and_agent_use_yaml_while_secrets_come_from_environment(self):
        os.environ.update(
            APP_ID="legacy-app",
            DASHSCOPE_VISION_MODEL="legacy-model",
            SUB_AGENT="cursor",
        )
        with patch("app.lark.client.lark.Client.builder") as lark_builder:
            lark_client = LarkClient()
            config = get_config()
        self.assertEqual(lark_client.app_id, "your_app_id")
        self.assertEqual(lark_client.ddl_notice_card_id, "your_ddl_notice_card_id")
        lark_builder.return_value.app_id.assert_called_once_with("your_app_id")
        builder = lark_builder.return_value
        builder.app_id.return_value.app_secret.assert_called_once_with("fixture-lark-secret")
        self.assertEqual(config.lark.notify_chat_id, "your_notify_chat_id")
        self.assertEqual(config.lark.notify_department_id, "your_notify_department_id")
        self.assertEqual(config.agent.sub_agent, "claude")
        self.assertEqual(config.agent.dashscope_api_key, "fixture-dashscope-key")
        self.assertEqual(config.agent.dashscope_api_host, "https://dashscope.example.com/v1")
        self.assertEqual(config.agent.dashscope_vision_model, "qwen-vl-max")

    def test_same_job_name_is_isolated_by_environment(self):
        config = get_config()
        pool = JenkinsClientPool()
        with patch("app.tools.jenkins.jenkins.Jenkins") as sdk:
            for alias in ("lark-bot", "example-project-devops"):
                with self.assertRaisesRegex(ValueError, "不唯一"):
                    pool.get_jenkins_client(alias)
            sdk.assert_not_called()
            test = pool.get_jenkins_client("test:example-project-devops")
            stage = pool.get_jenkins_client("stage:example-project-devops")
            self.assertIsNot(test, stage)
            self.assertEqual(stage._codebase_config.git_branch, "stage")
            self.assertEqual(test._codebase_config.git_branch, "test")
            self.assertEqual(sdk.call_args.kwargs["url"], config.jenkins[1].url)

    def test_duplicate_keys_are_rejected(self):
        for field in ("project", "jenkins", "jenkins_job"):
            with self.subTest(field=field):
                get_config.cache_clear()
                data = yaml.safe_load(self.example)
                data[field].append(data[field][0].copy())
                self.path.write_text(yaml.safe_dump(data), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "重复"):
                    init_config()

    def test_yaml_without_optional_lark_and_agent_sections_uses_defaults(self):
        data = yaml.safe_load(self.example)
        del data["lark"], data["agent"]
        self.path.write_text(yaml.safe_dump(data), encoding="utf-8")
        os.environ.update(
            APP_ID="legacy-app",
            NOTIFY_CHAT_ID="oc_legacy",
            DASHSCOPE_API_HOST="https://legacy.example.com/v1",
            SUB_AGENT="cursor",
        )
        config = get_config()
        self.assertIsNone(config.lark.app_id)
        self.assertIsNone(config.lark.notify_chat_id)
        self.assertEqual(config.lark.user, {})
        self.assertIsNone(config.agent.dashscope_api_host)
        self.assertIsNone(config.agent.dashscope_api_key)
        self.assertEqual(config.agent.dashscope_vision_model, "qwen-vl-max")
        self.assertIsNone(config.agent.sub_agent)

    def test_lark_config_keeps_yaml_mapping_keys_and_values(self):
        data = yaml.safe_load(self.example)
        data["lark"]["user"] = {" User@Example.com ": " ou_from_email ", 1234: "ou_from_github"}
        self.path.write_text(yaml.safe_dump(data), encoding="utf-8")
        mapping = get_config().lark.user
        self.assertEqual(mapping, {" User@Example.com ": " ou_from_email ", 1234: "ou_from_github"})

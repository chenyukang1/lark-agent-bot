import os
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from fastapi.testclient import TestClient

from app.agents.devops.v2.specialists.image import ImageAnalyzeAgent
from app.agents.devops.v3.agent import DevopsAgentV3
from app.config import get_config
from app.lark.client import LarkClient
from app.tools.jenkins import JenkinsClient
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
        }, clear=True))
        get_config.cache_clear()
        self.addCleanup(get_config.cache_clear)

    def test_projects_share_a_jenkins_connection_and_read_token_from_environment(self):
        token = "fixture-token: #"
        os.environ.update({"JENKINS_TEST_TOKEN": token, token: "different-token"})
        configs = get_config()["codebase_configs"]
        self.assertEqual(set(configs), {"alias_1", "alias_2"})
        first, second = configs["alias_1"], configs["alias_2"]
        self.assertEqual(first.jenkins_url, second.jenkins_url)
        self.assertEqual(first.jenkins_user, second.jenkins_user)
        self.assertEqual(first.jenkins_token, token)
        self.assertEqual(second.jenkins_token, token)
        self.assertNotEqual(first.jenkins_job_name, second.jenkins_job_name)
        self.assertNotIn(token, repr(first))
        with patch("app.tools.jenkins.jenkins.Jenkins") as sdk:
            JenkinsClient(first)
        sdk.assert_called_once_with(url=first.jenkins_url, username=first.jenkins_user, password=token)

    def test_legacy_jenkins_token_env_setting_still_works(self):
        data = yaml.safe_load(self.example)
        connection = data["jenkins"]["test"]
        del connection["jenkins_token"]
        connection["jenkins_token_env"] = "JENKINS_TEST_TOKEN"
        self.path.write_text(yaml.safe_dump(data), encoding="utf-8")

        self.assertEqual(get_config()["codebase_configs"]["alias_1"].jenkins_token, "fixture-token")

    def test_reports_missing_or_blank_jenkins_token(self):
        del os.environ["JENKINS_TEST_TOKEN"]
        with self.assertRaisesRegex(ValueError, r"jenkins\.test\.jenkins_token.*JENKINS_TEST_TOKEN"):
            get_config()
        os.environ["JENKINS_TEST_TOKEN"] = " "
        with self.assertRaisesRegex(ValueError, r"Jenkins 环境 'test' 的 Token 为空或未配置"):
            get_config()

    def test_invalid_jenkins_token_does_not_appear_in_startup_traceback(self):
        data = yaml.safe_load(self.example)
        data["jenkins"]["test"]["jenkins_token"] = ["${JENKINS_TEST_TOKEN}"]
        self.path.write_text(yaml.safe_dump(data), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, r"jenkins\.test\.jenkins_token"):
            try:
                get_config()
            except ValueError:
                self.assertNotIn(os.environ["JENKINS_TEST_TOKEN"], traceback.format_exc())
                raise

    def test_expands_environment_references_in_yaml_values(self):
        data = yaml.safe_load(self.example)
        data["agent"]["dashscope_api_host"] = "${CONFIG_TEST_API_HOST}"
        data["codebases"][0]["semantics_hit_rule"] = "${CONFIG_TEST_RULE}"
        data["codebases"][1]["semantics_hit_rule"] = "literal ${UNDEFINED}"
        data["lark"]["user"]["${UNDEFINED}"] = "${CONFIG_TEST_USER}"
        self.path.write_text(yaml.safe_dump(data), encoding="utf-8")
        os.environ.update(
            CONFIG_TEST_API_HOST="https://agent.example.com/v1",
            CONFIG_TEST_RULE="key: # comment\n${UNDEFINED}",
            CONFIG_TEST_USER="ou_fixture",
        )

        config = get_config()

        self.assertEqual(config["dashscope_api_host"], "https://agent.example.com/v1")
        projects = config["codebase_configs"]
        self.assertEqual(projects["alias_1"].semantics_hit_rule, "key: # comment\n${UNDEFINED}")
        self.assertEqual(projects["alias_2"].semantics_hit_rule, "literal ${UNDEFINED}")
        self.assertEqual(config["lark"]["user"]["${undefined}"], "ou_fixture")

    def test_missing_environment_reference_names_the_config_field(self):
        data = yaml.safe_load(self.example)
        data["codebases"][0]["project_path"] = "${MISSING_PROJECT_PATH}"
        self.path.write_text(yaml.safe_dump(data), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, r"codebases\.0\.project_path.*MISSING_PROJECT_PATH"):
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
        with (
            patch("app.lark.client.lark.Client.builder") as lark_builder,
            patch("app.agents.devops.v2.specialists.image.ChatOpenAI") as image_model,
        ):
            lark_client = LarkClient()
            ImageAnalyzeAgent()
            config = get_config()
        self.assertEqual(lark_client.app_id, "your_app_id")
        self.assertEqual(lark_client.ddl_notice_card_id, "your_ddl_notice_card_id")
        lark_builder.return_value.app_id.assert_called_once_with("your_app_id")
        builder = lark_builder.return_value
        builder.app_id.return_value.app_secret.assert_called_once_with("fixture-lark-secret")
        self.assertEqual(config["lark"]["notify_chat_id"], "your_notify_chat_id")
        self.assertEqual(config["notify_department_id"], "your_notify_department_id")
        self.assertEqual(config["sub_agent"], "claude")
        image_model.assert_called_once_with(
            api_key="fixture-dashscope-key",
            base_url="https://dashscope.example.com/v1",
            model="qwen-vl-max",
            temperature=0.0,
        )

    def test_existing_yaml_without_lark_and_agent_reads_legacy_environment(self):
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
        self.assertEqual(config["lark"]["app_id"], "legacy-app")
        self.assertEqual(config["lark"]["notify_chat_id"], "oc_legacy")
        self.assertEqual(config["lark"]["user"], {})
        self.assertEqual(config["dashscope_api_host"], "https://legacy.example.com/v1")
        self.assertEqual(config["dashscope_api_key"], "fixture-dashscope-key")
        self.assertEqual(config["dashscope_vision_model"], "qwen-vl-max")
        self.assertEqual(config["sub_agent"], "cursor")

    def test_lark_user_mapping_normalizes_email_and_numeric_author_ids(self):
        data = yaml.safe_load(self.example)
        data["lark"]["user"] = {" User@Example.com ": " ou_from_email ", 1234: "ou_from_github"}
        self.path.write_text(yaml.safe_dump(data), encoding="utf-8")
        mapping = get_config()["lark"]["user"]
        self.assertEqual(mapping, {"user@example.com": "ou_from_email", "1234": "ou_from_github"})

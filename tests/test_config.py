import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from dotenv import load_dotenv

from app.agents.devops.v2.specialists.image import ImageAnalyzeAgent
from app.config import get_config, load_codebase_configs
from app.lark.client import LarkClient


class ConfigFileTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "config.yaml"
        self.example = (Path(__file__).resolve().parents[1] / "config.example.yaml").read_text(
            encoding="utf-8"
        )
        self.path.write_text(self.example, encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {"CONFIG_PATH": str(self.path)}, clear=True))
        get_config.cache_clear()
        self.addCleanup(get_config.cache_clear)

    def test_projects_share_a_jenkins_connection_and_load_token_from_dotenv(self):
        env_path = self.root / ".env"
        env_path.write_text("JENKINS_TEST_TOKEN=fixture-token\n", encoding="utf-8")
        with patch("app.config.load_dotenv", side_effect=lambda: load_dotenv(env_path)):
            configs = get_config()["codebase_configs"]
        self.assertEqual(set(configs), {"alias_1", "alias_2"})
        first, second = configs["alias_1"], configs["alias_2"]
        self.assertEqual(first.jenkins_url, second.jenkins_url)
        self.assertEqual(first.jenkins_user, second.jenkins_user)
        self.assertEqual(first.jenkins_token, "fixture-token")
        self.assertEqual(second.jenkins_token, "fixture-token")
        self.assertNotEqual(first.jenkins_job_name, second.jenkins_job_name)
        self.assertNotIn("fixture-token", repr(first))

    def test_missing_or_blank_token_names_the_environment_variable(self):
        with self.assertRaisesRegex(ValueError, "JENKINS_TEST_TOKEN"):
            load_codebase_configs()
        os.environ["JENKINS_TEST_TOKEN"] = " "
        with self.assertRaisesRegex(ValueError, "JENKINS_TEST_TOKEN"):
            load_codebase_configs()

    def test_rejects_unknown_jenkins_environment(self):
        self.path.write_text(
            self.example.replace("jenkins_env: test", "jenkins_env: unknown", 1),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "alias_1.*unknown"):
            load_codebase_configs()

    def test_rejects_inline_token_without_exposing_its_value(self):
        self.path.write_text(
            self.example.replace("jenkins_token_env: JENKINS_TEST_TOKEN", "jenkins_token: fixture-token"),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, r"jenkins\.test\.jenkins_token") as error:
            load_codebase_configs()
        self.assertNotIn("fixture-token", str(error.exception))

    def test_lark_and_agent_use_yaml_while_secrets_come_from_environment(self):
        os.environ.update(
            APP_ID="legacy-app",
            APP_SECRET="fixture-lark-secret",
            DASHSCOPE_API_KEY="fixture-dashscope-key",
            DASHSCOPE_VISION_MODEL="legacy-model",
            JENKINS_TEST_TOKEN="fixture-token",
            SUB_AGENT="cursor",
        )
        with (
            patch("app.config.load_dotenv"),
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
            JENKINS_TEST_TOKEN="fixture-token",
        )
        with patch("app.config.load_dotenv"):
            config = get_config()
        self.assertEqual(config["lark"]["app_id"], "legacy-app")
        self.assertEqual(config["lark"]["notify_chat_id"], "oc_legacy")
        self.assertEqual(config["lark"]["user"], {})
        self.assertEqual(config["dashscope_api_host"], "https://legacy.example.com/v1")
        self.assertEqual(config["dashscope_vision_model"], "qwen-vl-max")
        self.assertEqual(config["sub_agent"], "cursor")

    def test_lark_user_mapping_normalizes_email_and_numeric_author_ids(self):
        data = yaml.safe_load(self.example)
        data["lark"]["user"] = {" User@Example.com ": " ou_from_email ", 1234: "ou_from_github"}
        self.path.write_text(yaml.safe_dump(data), encoding="utf-8")
        os.environ["JENKINS_TEST_TOKEN"] = "fixture-token"
        with patch("app.config.load_dotenv"):
            mapping = get_config()["lark"]["user"]
        self.assertEqual(mapping, {"user@example.com": "ou_from_email", "1234": "ou_from_github"})

import unittest
from unittest.mock import patch

from types import SimpleNamespace

from app.config import LarkConfig
from app.lark import users
from app.lark.users import resolve_open_id


class ResolveOpenIdTest(unittest.TestCase):
    def setUp(self) -> None:
        self.config = SimpleNamespace(lark=LarkConfig(
            user={"user@example.com": "ou_from_email"}, notify_department_id="od_test"
        ))
        self.enterContext(patch.object(users, "get_config", return_value=self.config))

    def test_returns_empty_when_name_and_email_missing(self) -> None:
        self.assertEqual(resolve_open_id(name=None, email=None), "")

    def test_resolves_by_email_from_mapping(self) -> None:
        result = resolve_open_id(name="张三", email="User@example.com")
        self.assertEqual(result, "ou_from_email")

    @patch.object(users, "get_lark_client")
    def test_resolves_by_name_when_only_name_provided(self, get_client) -> None:
        get_client.return_value.find_users_by_department.return_value = {
            "张三": "ou_from_name"
        }

        result = resolve_open_id(name="张三", email=None)

        self.assertEqual(result, "ou_from_name")
        get_client.return_value.find_users_by_department.assert_called_once_with("od_test")

    @patch.object(users, "get_lark_client")
    def test_name_lookup_is_case_insensitive(self, get_client) -> None:
        get_client.return_value.find_users_by_department.return_value = {
            "zhangsan": "ou_lower"
        }

        result = resolve_open_id(name="ZhangSan", email=None)

        self.assertEqual(result, "ou_lower")

    def test_returns_empty_when_only_name_and_department_not_configured(self) -> None:
        self.config.lark.notify_department_id = None
        self.assertEqual(resolve_open_id(name="张三", email=None), "")

    @patch.object(users, "get_lark_client")
    def test_returns_empty_when_name_not_found_in_department(
        self, get_client
    ) -> None:
        get_client.return_value.find_users_by_department.return_value = {
            "李四": "ou_other"
        }
        result = resolve_open_id(name="张三", email=None)

        self.assertEqual(result, "")


class ResolveGitHubAuthorTest(unittest.TestCase):
    def test_mapping_supports_feishu_user_id_and_open_id(self):
        config = SimpleNamespace(lark=LarkConfig(user={1234: "your_user_id", "5678": "ou_another_user"}))
        with (
            patch.object(users, "get_config", return_value=config),
            patch.object(users, "get_commit_author_id", side_effect=[1234, 5678, 9999, None]),
            patch.object(users, "get_lark_client") as get_client,
        ):
            lookup = get_client.return_value.get_open_id_by_user_id
            lookup.return_value = "ou_from_user_id"

            self.assertEqual(users.resolve_commit_open_id("org/repo", "a" * 40), "ou_from_user_id")
            self.assertEqual(users.resolve_commit_open_id("org/repo", "b" * 40), "ou_another_user")
            self.assertEqual(users.resolve_commit_open_id("org/repo", "c" * 40), "")
            self.assertEqual(users.resolve_commit_open_id("org/repo", "d" * 40), "")
            lookup.assert_called_once_with("your_user_id")


if __name__ == "__main__":
    unittest.main()

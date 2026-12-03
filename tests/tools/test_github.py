import io
import json
import unittest
from unittest.mock import patch

from app.tools.github import get_commit_author_id


class GitHubCommitAuthorTest(unittest.TestCase):
    @patch("app.tools.github.HTTPSConnection")
    def test_reads_account_id_for_exact_sha(self, connect):
        sha = "a" * 40
        connection = connect.return_value
        response = io.StringIO(json.dumps({
            "author": {"id": 1234}, "committer": {"id": 5678},
            "commit": {"author": {"email": "git@example.test"}},
        }))
        response.status = 200
        connection.getresponse.return_value = response

        with patch.dict("os.environ", {"GITHUB_TOKEN": "fake-token"}):
            self.assertEqual(get_commit_author_id("org/repo", sha), 1234)

        connect.assert_called_once_with("api.github.com", timeout=5)
        method, path = connection.request.call_args.args
        self.assertEqual((method, path), ("GET", f"/repos/org/repo/commits/{sha}"))
        self.assertEqual(connection.request.call_args.kwargs["headers"]["Authorization"], "Bearer fake-token")

    @patch("app.tools.github.HTTPSConnection")
    def test_unlinked_author_does_not_use_committer(self, connect):
        response = io.StringIO('{"author": null, "committer": {"id": 5678}}')
        response.status = 200
        connect.return_value.getresponse.return_value = response

        self.assertIsNone(get_commit_author_id("org/repo", "a" * 40))

    @patch("app.tools.github.HTTPSConnection")
    def test_failed_lookup_returns_no_author(self, connect):
        connect.return_value.getresponse.return_value.status = 403
        self.assertIsNone(get_commit_author_id("org/repo", "a" * 40))

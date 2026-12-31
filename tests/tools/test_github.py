import unittest
from unittest.mock import patch

from github import Github, GithubException

from app.tools.github import get_commit_author_id


class GitHubCommitAuthorTest(unittest.TestCase):
    def setUp(self):
        self.request = self.enterContext(patch("github.Requester.Requester.requestJsonAndCheck"))

    def test_reads_account_id_for_exact_sha(self):
        sha = "a" * 40
        self.request.return_value = ({}, {
            "author": {"id": 1234}, "committer": {"id": 5678},
            "commit": {"author": {"email": "git@example.test"}},
        })
        with (
            patch.dict("os.environ", {"GITHUB_TOKEN": "fake-token"}),
            patch("app.tools.github.Github", wraps=Github) as client,
        ):
            self.assertEqual(get_commit_author_id("org/repo", sha), 1234)

        self.assertEqual(client.call_args.kwargs["auth"].token, "fake-token")
        self.assertEqual(client.call_args.kwargs["timeout"], 5)
        self.assertEqual(self.request.call_args.args, ("GET", f"/repos/org/repo/commits/{sha}"))

    def test_unlinked_author_does_not_use_committer(self):
        self.request.return_value = ({}, {"author": None, "committer": {"id": 5678}})
        self.assertIsNone(get_commit_author_id("org/repo", "a" * 40))

    def test_failed_lookup_returns_no_author(self):
        self.request.side_effect = GithubException(403, {}, {})
        with self.assertLogs("app.tools.github", level="ERROR"):
            self.assertIsNone(get_commit_author_id("org/repo", "a" * 40))

import subprocess
import tempfile
import unittest
from pathlib import Path

from app.agents.devops.dependency_evidence import collect_provider_evidence
from app.config import CodebaseConfig


def config(alias: str, project_path: str) -> CodebaseConfig:
    return CodebaseConfig(
        alias=alias,
        jenkins_job_name=f"{alias}-job",
        jenkins_url="https://jenkins.example.test",
        jenkins_user="user",
        jenkins_token="token",
        project_path=project_path,
        git_branch="main",
        semantics_hit_rule=f"{alias} service",
    )


class DependencyEvidenceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.backend = self.root / "backend"
        self.backend.mkdir()
        self.commit(
            self.backend,
            "src/OrderController.java",
            "class OrderController {}\n",
            "Backend Dev <backend@example.com>",
            "change order api",
        )
        self.configs = {
            "backend": config("backend", str(self.backend)),
            "frontend": config("frontend", str(self.root / "frontend")),
        }

    def commit(self, repo: Path, relative: str, content: str, author: str, message: str):
        if not (repo / ".git").exists():
            self.git(repo, "init", "-b", "main")
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        self.git(repo, "add", ".")
        self.git(
            repo,
            "-c",
            f"user.name={author.split(' <')[0]}",
            "-c",
            f"user.email={author.split('<')[1].rstrip('>')}",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            message,
        )

    def git(self, repo: Path, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, text=True, capture_output=True
        ).stdout

    def test_collects_provider_commit_author_and_files(self):
        evidence = collect_provider_evidence(["backend"], self.configs)

        self.assertEqual(len(evidence), 1)
        item = evidence[0]
        self.assertEqual(item["provider_alias"], "backend")
        self.assertTrue(item["available"])
        self.assertEqual(item["commits"][0]["author"], "Backend Dev")
        self.assertEqual(item["commits"][0]["email"], "backend@example.com")
        self.assertIn("src/OrderController.java", item["commits"][0]["files"])
        self.assertIn("OrderController", item["commits"][0]["diff"])
        self.assertFalse(item["commits"][0]["diff_truncated"])

    def test_unreadable_provider_is_reported_as_unavailable(self):
        evidence = collect_provider_evidence(["backend"], {
            "backend": config("backend", str(self.root / "missing")),
        })

        self.assertEqual(len(evidence), 1)
        self.assertFalse(evidence[0]["available"])
        self.assertEqual(evidence[0]["commits"], [])

    def test_limits_commits_and_files(self):
        for index in range(3):
            self.commit(
                self.backend,
                f"src/Extra{index}.java",
                f"class Extra{index} {{}}\n",
                "Backend Dev <backend@example.com>",
                f"extra {index}",
            )

        evidence = collect_provider_evidence(["backend"], self.configs, limit=2)

        self.assertEqual(len(evidence[0]["commits"]), 2)

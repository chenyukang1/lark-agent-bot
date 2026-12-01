import subprocess
import tempfile
import unittest
from pathlib import Path

from app.agents.devops.dependency_evidence import collect_provider_evidence
from app.agents.devops.dependency_index import DependencyRelation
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


def relation(consumer: str = "frontend", provider: str = "backend") -> DependencyRelation:
    return DependencyRelation(
        consumer_alias=consumer,
        provider_alias=provider,
        interface_name="OrderApi.create",
        protocol_or_usage="OpenFeign HTTP",
        summary="Create orders",
        evidence=("src/OrderClient.java:12",),
        confidence=0.9,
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
        evidence = collect_provider_evidence("frontend", [relation()], self.configs)

        self.assertEqual(len(evidence), 1)
        item = evidence[0]
        self.assertEqual(item["provider_alias"], "backend")
        self.assertTrue(item["available"])
        self.assertEqual(item["interfaces"], ["OrderApi.create"])
        self.assertEqual(item["commits"][0]["author"], "Backend Dev")
        self.assertEqual(item["commits"][0]["email"], "backend@example.com")
        self.assertIn("src/OrderController.java", item["commits"][0]["files"])
        self.assertIn("OrderController", item["commits"][0]["diff"])
        self.assertFalse(item["commits"][0]["diff_truncated"])

    def test_ignores_relations_in_the_other_direction(self):
        incoming = relation(consumer="mobile", provider="frontend")

        self.assertEqual(
            collect_provider_evidence("frontend", [incoming], self.configs), []
        )

    def test_unreadable_provider_is_reported_as_unavailable(self):
        evidence = collect_provider_evidence("frontend", [relation()], {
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

        evidence = collect_provider_evidence("frontend", [relation()], self.configs, limit=2)

        self.assertEqual(len(evidence[0]["commits"]), 2)

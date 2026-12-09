import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from claude_agent_sdk import ResultMessage

from app.agents.devops import refresh_dependency_index as refresh
from app.agents.devops.dependency_index import DependencyIndex


class DependencyIndexTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "dependencies.json"
        self.index = DependencyIndex(self.path)
        self.aliases = {"frontend", "orders", "payments"}

    def test_reads_only_direct_providers_from_latest_file(self):
        self.path.write_text(json.dumps({
            "frontend": ["frontend", "orders", "orders", "unknown"],
            "orders": ["payments"],
            "payments": [],
        }))

        self.assertEqual(self.index.providers_for("frontend", self.aliases), ["orders"])
        self.assertEqual(self.index.providers_for("orders", self.aliases), ["payments"])
        self.assertEqual(self.index.providers_for("payments", self.aliases), [])

        self.path.write_text('{"frontend": ["payments"]}')
        self.assertEqual(self.index.providers_for("frontend", self.aliases), ["payments"])

    def test_reads_aliases_from_existing_v1_index(self):
        self.path.write_text(json.dumps({
            "schema_version": 1,
            "aliases": ["frontend", "orders"],
            "relations": [
                {
                    "consumer_alias": "frontend",
                    "provider_alias": "orders",
                    "interface_name": "OrderApi.create",
                },
            ],
        }))

        self.assertEqual(self.index.providers_for("frontend", self.aliases), ["orders"])
        self.assertEqual(self.index.providers_for("orders", self.aliases), [])

    def test_missing_or_unreadable_index_yields_no_providers(self):
        self.assertEqual(self.index.providers_for("frontend", self.aliases), [])
        self.path.write_text("not json")
        with self.assertLogs("app.agents.devops.dependency_index", level="WARNING"):
            self.assertEqual(self.index.providers_for("frontend", self.aliases), [])


class RefreshDependencyIndexTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "logs" / "dependencies.json"
        configs = {
            alias: SimpleNamespace(
                project_path=self.root, semantics_hit_rule=f"{alias} service",
                jenkins_token="not for the model",
            )
            for alias in ("frontend", "orders")
        }
        self.enterContext(patch.object(refresh, "get_config", return_value={
            "codebase_configs": configs,
        }))
        self.enterContext(patch.object(
            refresh, "dependency_index", DependencyIndex(self.path),
        ))

    def mock_result(self, graph, *, is_error=False):
        async def messages(**_):
            yield ResultMessage(
                subtype="error_during_execution" if is_error else "success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=is_error,
                num_turns=1,
                session_id="test",
                structured_output=graph,
            )

        return patch.object(refresh, "query", side_effect=messages)

    async def test_runs_repository_skill_and_publishes_only_aliases(self):
        graph = {"frontend": ["orders", "orders"], "orders": []}
        with self.mock_result(graph) as query:
            self.assertEqual(await refresh.refresh_dependency_index(), self.path)

        query.assert_called_once()
        options = query.call_args.kwargs["options"]
        self.assertEqual(options.skills, ["codebase-dependency-index"])
        self.assertTrue(
            (options.cwd / ".claude/skills/codebase-dependency-index/SKILL.md").is_file()
        )
        skill, catalog = query.call_args.kwargs["prompt"].split(" ", 1)
        self.assertEqual(skill, "/codebase-dependency-index")
        self.assertEqual(set(json.loads(catalog)[0]), {"alias", "project_path", "description"})
        self.assertEqual(json.loads(self.path.read_text()), {
            "frontend": ["orders"], "orders": [],
        })

    async def test_failed_or_incomplete_scan_preserves_previous_index(self):
        self.path.parent.mkdir()
        previous = '{"frontend": [], "orders": []}\n'
        self.path.write_text(previous)

        for graph, is_error in (
            ({"frontend": ["orders"]}, False),
            ({"frontend": ["unknown"], "orders": []}, False),
            ({"frontend": [], "orders": []}, True),
        ):
            with self.subTest(graph=graph, is_error=is_error):
                with self.mock_result(graph, is_error=is_error):
                    with self.assertRaises((RuntimeError, ValueError)):
                        await refresh.refresh_dependency_index()
                self.assertEqual(self.path.read_text(), previous)

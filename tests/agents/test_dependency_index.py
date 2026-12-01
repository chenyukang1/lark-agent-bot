import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.agents.devops.dependency_index import DependencyIndex
from app.config import CodebaseConfig


def config(alias: str) -> CodebaseConfig:
    return CodebaseConfig(
        alias=alias,
        jenkins_job_name=f"{alias}-job",
        jenkins_url="https://jenkins.example.test",
        jenkins_user="user",
        jenkins_token="token",
        project_path=f"/repos/{alias}",
        git_branch="main",
        semantics_hit_rule=f"{alias} service",
    )


def relation(consumer: str = "consumer", provider: str = "provider") -> dict:
    return {
        "consumer_alias": consumer,
        "provider_alias": provider,
        "interface_name": "OrderApi.create",
        "protocol_or_usage": "OpenFeign HTTP",
        "summary": "Create orders",
        "evidence": ["src/OrderClient.java:12"],
        "confidence": 0.9,
    }


class DependencyIndexTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sub_agent = SimpleNamespace(run=AsyncMock())
        self.index = DependencyIndex(self.sub_agent)
        self.configs = {"consumer": config("consumer"), "provider": config("provider")}

    async def test_rebuild_stores_valid_relation_and_queries_both_endpoints(self):
        result = json.dumps({"relations": [relation()]})
        self.sub_agent.run.side_effect = [result, json.dumps({"relations": []})]

        await self.index.rebuild(self.configs)

        self.assertEqual(len(self.index.relations_for("consumer")), 1)
        self.assertEqual(len(self.index.relations_for("provider")), 1)
        self.assertEqual(self.index.relations_for("consumer")[0].interface_name, "OrderApi.create")
        first_call = self.sub_agent.run.await_args_list[0].kwargs
        self.assertEqual(first_call["work_dir"], "/repos/consumer")
        self.assertIn('"provider"', first_call["prompt"])

    async def test_rebuild_rejects_invalid_and_unrelated_relations(self):
        invalid = relation(consumer="unknown")
        self_dependency = relation(consumer="consumer", provider="consumer")
        self.sub_agent.run.side_effect = [
            json.dumps({"relations": [invalid, self_dependency]}),
            json.dumps({"relations": []}),
        ]

        await self.index.rebuild(self.configs)

        self.assertEqual(self.index.relations_for("consumer"), [])

    async def test_scan_failure_does_not_prevent_later_repositories(self):
        self.sub_agent.run.side_effect = [RuntimeError("unavailable"), json.dumps({"relations": []})]

        await self.index.rebuild(self.configs)

        self.assertEqual(self.sub_agent.run.await_count, 2)
        self.assertEqual(self.index.relations_for("consumer"), [])

    async def test_invalid_json_is_ignored(self):
        self.sub_agent.run.side_effect = ["not json", json.dumps({"relations": []})]

        await self.index.rebuild(self.configs)

        self.assertEqual(self.index.relations_for("consumer"), [])

    async def test_load_or_rebuild_persists_then_reuses_compatible_index(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dependencies.json"
            result = json.dumps({"relations": [relation()]})
            self.sub_agent.run.side_effect = [result, json.dumps({"relations": []})]
            first_index = DependencyIndex(self.sub_agent, path=path)

            self.assertTrue(await first_index.load_or_rebuild(self.configs))
            self.assertTrue(path.is_file())
            self.assertEqual(json.loads(path.read_text())["schema_version"], 1)

            second_agent = SimpleNamespace(run=AsyncMock())
            second_index = DependencyIndex(second_agent, path=path)
            self.assertFalse(await second_index.load_or_rebuild(self.configs))
            second_agent.run.assert_not_awaited()
            self.assertEqual(len(second_index.relations_for("provider")), 1)

    async def test_invalid_or_stale_file_is_rebuilt(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dependencies.json"
            path.write_text("not json")
            self.sub_agent.run.side_effect = [
                json.dumps({"relations": [relation()]}),
                json.dumps({"relations": []}),
            ]
            index = DependencyIndex(self.sub_agent, path=path)

            self.assertTrue(await index.load_or_rebuild(self.configs))
            changed_configs = {**self.configs, "new": config("new")}
            self.sub_agent.run.side_effect = [json.dumps({"relations": []})] * 3

            self.assertTrue(await index.load_or_rebuild(changed_configs))
            self.assertEqual(self.sub_agent.run.await_count, 5)

    def test_rejects_non_positive_timeout(self):
        with self.assertRaises(ValueError):
            DependencyIndex(self.sub_agent, scan_timeout=0)

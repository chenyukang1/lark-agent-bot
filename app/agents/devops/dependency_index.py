"""Read direct dependencies between configured codebase aliases."""

import json
import logging
import os
from collections.abc import Collection
from pathlib import Path

logger = logging.getLogger(__name__)


class DependencyIndex:
    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        return self._path or Path(os.getenv("DEPENDENCY_INDEX_PATH", "logs/dependency_index.json"))

    def providers_for(self, alias: str, known_aliases: Collection[str]) -> list[str]:
        """Read only outgoing edges, picking up a refreshed file on the next call."""
        if alias not in known_aliases:
            return []
        path = self.path
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            logger.warning("无法读取代码依赖索引: path=%s", path, exc_info=True)
            return []

        if not isinstance(snapshot, dict):
            logger.warning("代码依赖索引格式无效: path=%s", path)
            return []
        providers = snapshot.get(alias, [])
        if snapshot.get("schema_version") == 1:
            # Read existing v1 caches until the Skill replaces them.
            relations = snapshot.get("relations")
            if not isinstance(relations, list):
                return []
            providers = [
                relation.get("provider_alias")
                for relation in relations
                if isinstance(relation, dict) and relation.get("consumer_alias") == alias
            ]
        if not isinstance(providers, list):
            logger.warning("代码依赖索引格式无效: path=%s alias=%s", path, alias)
            return []
        return sorted({
            provider
            for provider in providers
            if isinstance(provider, str) and provider != alias and provider in known_aliases
        })


dependency_index = DependencyIndex()

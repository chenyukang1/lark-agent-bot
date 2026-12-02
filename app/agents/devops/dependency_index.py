"""In-memory, AI-discovered dependency relationships between configured codebases."""

import asyncio
import json
import logging
import os
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from app.agents.subagents import BaseSubAgent, SubAgentFactory
from app.config import CodebaseConfig

logger = logging.getLogger(__name__)

_SCAN_TIMEOUT_SECONDS = 120
_DEFAULT_INDEX_PATH = "logs/dependency_index.json"

_SYSTEM_PROMPT = """你是代码依赖关系分析器。只读取当前仓库的源码，识别当前仓库作为调用方
调用其他已配置仓库所暴露接口、SDK、消息主题或共享模块的明确证据。

不要修改文件、执行构建、拉取代码或把猜测当成关系。仅报告源码中可验证的直接关系；找不到时返回
空数组。你的输出必须是唯一的 JSON 对象，不能使用 Markdown 代码块或添加任何说明。
"""

_SCAN_PROMPT = """当前仓库别名：{alias}
当前仓库描述：{description}

可作为依赖目标的其他仓库：
{candidates}

扫描当前仓库后，严格返回如下 JSON：
{{
  "relations": [
    {{
      "consumer_alias": "当前仓库别名",
      "provider_alias": "目标仓库别名",
      "interface_name": "接口、模块或主题名称",
      "protocol_or_usage": "HTTP、RPC、消息、SDK 或共享模块等调用方式",
      "summary": "调用用途的简短说明",
      "evidence": ["相对文件路径:行号或可定位代码片段"],
      "confidence": 0.0
    }}
  ]
}}

confidence 必须在 0 到 1 之间。每个 relation 至少提供一条真实源码证据。
只输出这个 JSON 对象本身：第一个非空字符必须是 {{，最后一个非空字符必须是 }}。
"""

class DependencyRelation(BaseModel):
    """A direct, repository-level dependency found in source code."""

    consumer_alias: str
    provider_alias: str
    interface_name: str
    protocol_or_usage: str
    summary: str
    evidence: tuple[str, ...] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)

    @field_validator("consumer_alias", "provider_alias", "interface_name", "protocol_or_usage", "summary")
    @classmethod
    def require_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value must not be empty")
        return value

    @field_validator("evidence")
    @classmethod
    def require_evidence(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(item.strip() for item in value if item.strip())
        if not cleaned:
            raise ValueError("evidence must contain non-empty entries")
        return cleaned


class DependencyScanResult(BaseModel):
    relations: list[DependencyRelation]


def parse_scan_response(raw: str | None) -> DependencyScanResult | None:
    """Parse a scan answer by cutting out the JSON objects the model emitted.

    Models often wrap the answer in prose, fences, or reasoning; the response is
    matched by brace depth (ignoring braces inside strings) and only the matched
    objects are parsed. Surrounding text is discarded rather than retried.
    """
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    for candidate in (text, *_iter_json_objects(text)):
        try:
            payload = json.loads(candidate)
        except ValueError:
            continue
        try:
            return DependencyScanResult.model_validate(payload)
        except ValidationError:
            continue
    return None


def _iter_json_objects(text: str) -> Iterator[str]:
    """Yield balanced ``{...}`` substrings, respecting strings and escapes."""
    start: int | None = None
    depth = 0
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                yield text[start : index + 1]
                start = None


class DependencyIndexSnapshot(BaseModel):
    """The on-disk format for a dependency index."""

    schema_version: Literal[1] = 1
    aliases: tuple[str, ...]
    relations: list[DependencyRelation]
    # Aliases whose scan completed; older files omit it and are treated as complete.
    scanned_aliases: tuple[str, ...] | None = None


class DependencyIndex:
    """Load and query persisted, AI-discovered dependency relationships.

    The JSON file is the startup cache. It is regenerated only when missing,
    invalid, or configured repositories change. Its contents are leads, not a
    source of truth, and must be validated against a failing build.
    """

    def __init__(
        self,
        sub_agent: BaseSubAgent | None = None,
        *,
        path: Path | str | None = None,
        scan_timeout: float = _SCAN_TIMEOUT_SECONDS,
    ) -> None:
        if scan_timeout <= 0:
            raise ValueError("scan_timeout must be positive")
        self._sub_agent = sub_agent
        self._path = Path(path) if path is not None else None
        self._scan_timeout = scan_timeout
        self._relations: dict[tuple[object, ...], DependencyRelation] = {}
        self._scanned_aliases: set[str] = set()

    @property
    def path(self) -> Path:
        return self._path or Path(os.getenv("DEPENDENCY_INDEX_PATH", _DEFAULT_INDEX_PATH))

    def relations_for(self, alias: str) -> list[DependencyRelation]:
        """Return direct incoming and outgoing relationships for one codebase."""
        return [
            relation
            for relation in self._relations.values()
            if alias in (relation.consumer_alias, relation.provider_alias)
        ]

    def clear(self) -> None:
        self._relations.clear()
        self._scanned_aliases.clear()

    def load(self, configs: Mapping[str, CodebaseConfig]) -> bool:
        """Load a compatible on-disk index without invoking an AI agent.

        Returns whether the cache covers every configured alias. A partial cache
        keeps its scanned aliases so only the missing ones are rescanned.
        """
        self.clear()
        try:
            content = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return False
        except OSError:
            logger.exception("读取代码依赖索引失败: path=%s", self.path)
            return False

        try:
            snapshot = DependencyIndexSnapshot.model_validate_json(content)
        except ValidationError:
            logger.warning("忽略格式无效的代码依赖索引: path=%s", self.path)
            return False

        aliases = set(configs)
        if set(snapshot.aliases) != aliases or len(snapshot.aliases) != len(aliases):
            logger.info("代码库配置已变更，将重建代码依赖索引: path=%s", self.path)
            return False

        for relation in snapshot.relations:
            self._store_valid_relations([relation], relation.consumer_alias, aliases)
        scanned = (
            aliases
            if snapshot.scanned_aliases is None
            else set(snapshot.scanned_aliases) & aliases
        )
        self._scanned_aliases = set(scanned)
        logger.info(
            "已加载代码依赖索引: path=%s, scanned=%s/%s",
            self.path,
            len(self._scanned_aliases),
            len(aliases),
        )
        return self._scanned_aliases == aliases

    def save(self, configs: Mapping[str, CodebaseConfig]) -> None:
        """Atomically write the current table so the next process can reuse it."""
        snapshot = DependencyIndexSnapshot(
            aliases=tuple(sorted(configs)),
            relations=list(self._relations.values()),
            scanned_aliases=tuple(sorted(self._scanned_aliases)),
        )
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as file:
                temporary_path = Path(file.name)
                file.write(snapshot.model_dump_json(indent=2))
                file.write("\n")
            temporary_path.replace(path)
        finally:
            if temporary_path is not None and temporary_path.exists():
                temporary_path.unlink()

    async def load_or_rebuild(self, configs: Mapping[str, CodebaseConfig]) -> bool:
        """Load the JSON cache and scan only aliases it does not cover yet.

        Partial results are persisted so a failed repository does not discard
        successful scans. Returns whether every configured alias is scanned.
        """
        complete = self.load(configs)
        pending = [alias for alias in configs if alias not in self._scanned_aliases]
        if not pending:
            return complete

        logger.info(
            "开始扫描代码依赖: aliases=%s, path=%s",
            ",".join(pending),
            self.path,
        )
        complete = await self.rebuild(configs, aliases=pending)
        if self._scanned_aliases:
            self.save(configs)
            logger.info(
                "代码依赖索引已写入: path=%s, scanned=%s/%s",
                self.path,
                len(self._scanned_aliases),
                len(configs),
            )
        else:
            logger.warning("代码依赖扫描未完成，未写入索引文件: path=%s", self.path)
        return complete

    async def rebuild(
        self,
        configs: Mapping[str, CodebaseConfig],
        *,
        aliases: Sequence[str] | None = None,
    ) -> bool:
        """Scan ``aliases`` (all configured repositories by default) once."""
        if aliases is None:
            self.clear()
        targets = list(aliases if aliases is not None else configs)
        if not targets:
            return True

        agent = self._sub_agent or SubAgentFactory.get_sub_agent()
        candidate_catalog = [
            {"alias": config.alias, "description": config.semantics_hit_rule} for config in configs.values()
        ]
        known_aliases = set(configs)
        completed_scans = 0
        for alias in targets:
            config = configs[alias]
            prompt = _SCAN_PROMPT.format(
                alias=alias,
                description=config.semantics_hit_rule,
                candidates=json.dumps(
                    [item for item in candidate_catalog if item["alias"] != alias],
                    ensure_ascii=False,
                ),
            )
            result = await self._scan(agent, config, prompt)
            if result is None:
                continue
            self._store_valid_relations(result.relations, alias, known_aliases)
            self._scanned_aliases.add(alias)
            completed_scans += 1
        return completed_scans == len(targets)

    async def _scan(
        self,
        agent: BaseSubAgent,
        config: CodebaseConfig,
        prompt: str,
    ) -> DependencyScanResult | None:
        try:
            response = await asyncio.wait_for(
                agent.run(
                    work_dir=config.project_path,
                    prompt=prompt,
                    system_prompt=_SYSTEM_PROMPT,
                ),
                timeout=self._scan_timeout,
            )
        except Exception:
            logger.exception("代码依赖扫描失败: alias=%s", config.alias)
            return None
        result = parse_scan_response(response)
        if result is None:
            logger.warning("忽略格式无效的代码依赖扫描结果: alias=%s", config.alias)
        return result

    def _store_valid_relations(
        self,
        relations: list[DependencyRelation],
        scanned_alias: str,
        known_aliases: set[str],
    ) -> None:
        for relation in relations:
            if relation.consumer_alias != scanned_alias:
                logger.warning("忽略来源仓库不匹配的依赖关系: alias=%s", scanned_alias)
                continue
            if (
                relation.provider_alias not in known_aliases
                or relation.consumer_alias not in known_aliases
                or relation.consumer_alias == relation.provider_alias
            ):
                logger.warning("忽略无效代码依赖关系: alias=%s", scanned_alias)
                continue
            key = (
                relation.consumer_alias,
                relation.provider_alias,
                relation.interface_name,
                relation.protocol_or_usage,
                relation.summary,
                relation.evidence,
            )
            self._relations[key] = relation


dependency_index = DependencyIndex()

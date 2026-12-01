"""In-memory, AI-discovered dependency relationships between configured codebases."""

import asyncio
import json
import logging
from collections.abc import Mapping

from pydantic import BaseModel, Field, ValidationError, field_validator

from app.agents.subagents import BaseSubAgent, SubAgentFactory
from app.config import CodebaseConfig

logger = logging.getLogger(__name__)

_SCAN_TIMEOUT_SECONDS = 120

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

confidence 必须在 0 到 1 之间。每个 relation 至少提供一条真实源码证据。"""


class DependencyRelation(BaseModel):
    """A direct, repository-level dependency found in source code."""

    consumer_alias: str
    provider_alias: str
    interface_name: str
    protocol_or_usage: str
    summary: str
    evidence: tuple[str, ...] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)

    @field_validator(
        "consumer_alias", "provider_alias", "interface_name", "protocol_or_usage", "summary"
    )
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


class DependencyIndex:
    """Build and query process-local dependency relationships.

    The index is intentionally rebuilt at startup. It is not a source of truth and
    must be treated as a lead that requires validation against a failing build.
    """

    def __init__(
        self, sub_agent: BaseSubAgent | None = None, *, scan_timeout: float = _SCAN_TIMEOUT_SECONDS
    ) -> None:
        if scan_timeout <= 0:
            raise ValueError("scan_timeout must be positive")
        self._sub_agent = sub_agent
        self._scan_timeout = scan_timeout
        self._relations: dict[tuple[object, ...], DependencyRelation] = {}

    def relations_for(self, alias: str) -> list[DependencyRelation]:
        """Return direct incoming and outgoing relationships for one codebase."""
        return [
            relation
            for relation in self._relations.values()
            if alias in (relation.consumer_alias, relation.provider_alias)
        ]

    def clear(self) -> None:
        self._relations.clear()

    async def rebuild(self, configs: Mapping[str, CodebaseConfig]) -> None:
        """Replace the table by scanning every configured repository once."""
        self.clear()
        if not configs:
            return

        agent = self._sub_agent or SubAgentFactory.get_sub_agent()
        candidate_catalog = [
            {"alias": config.alias, "description": config.semantics_hit_rule}
            for config in configs.values()
        ]
        known_aliases = set(configs)
        for alias, config in configs.items():
            try:
                response = await asyncio.wait_for(
                    agent.run(
                        work_dir=config.project_path,
                        prompt=_SCAN_PROMPT.format(
                            alias=alias,
                            description=config.semantics_hit_rule,
                            candidates=json.dumps(
                                [item for item in candidate_catalog if item["alias"] != alias],
                                ensure_ascii=False,
                            ),
                        ),
                        system_prompt=_SYSTEM_PROMPT,
                    ),
                    timeout=self._scan_timeout,
                )
            except Exception:
                logger.exception("代码依赖扫描失败: alias=%s", alias)
                continue
            try:
                result = DependencyScanResult.model_validate_json(response)
            except ValidationError:
                logger.warning("忽略格式无效的代码依赖扫描结果: alias=%s", alias)
                continue
            self._store_valid_relations(result.relations, alias, known_aliases)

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

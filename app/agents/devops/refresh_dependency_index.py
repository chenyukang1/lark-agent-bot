"""Run the codebase dependency Skill and publish its validated output."""

import asyncio
import json
import sys
from contextlib import aclosing
from pathlib import Path
from tempfile import NamedTemporaryFile

from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query
from pydantic import TypeAdapter

from app.agents.devops.dependency_index import dependency_index
from app.config import get_config

_ROOT = Path(__file__).resolve().parents[3]
_SKILL = "codebase-dependency-index"
_GRAPH = TypeAdapter(dict[str, list[str]])
_TIMEOUT_SECONDS = 600


async def refresh_dependency_index() -> Path:
    configs = get_config()["codebase_configs"]
    aliases = sorted(configs)
    catalog = []
    for alias in aliases:
        config = configs[alias]
        project_path = Path(config.project_path).resolve(strict=True)
        if not project_path.is_dir():
            raise ValueError(f"代码库路径不是目录: {alias}")
        catalog.append({
            "alias": alias,
            "project_path": str(project_path),
            "description": config.semantics_hit_rule,
        })

    graph: dict[str, list[str]] = {}
    if aliases:
        tools = ["Read", "Glob", "Grep"]
        options = ClaudeAgentOptions(
            cwd=_ROOT,
            add_dirs=[item["project_path"] for item in catalog],
            setting_sources=["project"],
            skills=[_SKILL],
            tools=[*tools, "Skill"],
            allowed_tools=tools,
            permission_mode="dontAsk",
            output_format={
                "type": "json_schema",
                "schema": {
                    "type": "object",
                    "properties": {
                        alias: {"type": "array", "items": {"type": "string"}}
                        for alias in aliases
                    },
                    "required": aliases,
                    "additionalProperties": False,
                },
            },
        )
        result = None
        prompt = f"/{_SKILL} {json.dumps(catalog, ensure_ascii=False)}"
        async with asyncio.timeout(_TIMEOUT_SECONDS), aclosing(
            query(prompt=prompt, options=options)
        ) as messages:
            async for message in messages:
                if isinstance(message, ResultMessage):
                    result = message
        if result is None or result.is_error or result.subtype != "success":
            raise RuntimeError("Claude Skill 未成功完成依赖扫描")
        graph = _GRAPH.validate_python(result.structured_output, strict=True)
        if graph.keys() != configs.keys():
            raise ValueError("依赖索引必须包含所有已配置的 alias")
        for alias, providers in graph.items():
            if alias in providers or not set(providers) <= configs.keys():
                raise ValueError(f"依赖索引包含无效的依赖: {alias}")
            graph[alias] = sorted(set(providers))

    path = dependency_index.path
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete_on_close=False
    ) as output:
        json.dump(graph, output, ensure_ascii=False, indent=2, sort_keys=True)
        output.write("\n")
        output.close()
        Path(output.name).replace(path)
    return path


if __name__ == "__main__":
    try:
        path = asyncio.run(refresh_dependency_index())
    except TimeoutError:
        sys.exit(f"刷新代码依赖索引超时（{_TIMEOUT_SECONDS} 秒）")
    except Exception as exc:
        sys.exit(f"刷新代码依赖索引失败: {exc}")
    print(f"已刷新代码依赖索引: {path}")

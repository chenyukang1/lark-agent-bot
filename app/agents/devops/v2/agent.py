import asyncio
import json
import re
from dataclasses import dataclass
from typing import Literal

from app.agents.devops.v2 import query
from app.agents.devops.v2.tools import REPORT_SKILL, DevopsTools
from app.config import get_config
from app.lark.users import resolve_open_id
from app.tools.git import GitRepository

METADATA_TAG = re.compile(r"\$\$METADATA:([^\r\n]*?)\$\$")


@dataclass
class AgentOutput:
    report_type: Literal["general_qa", "code_qa", "troubleshoot", "package"]
    report_content: str
    alias: str | None = None
    open_id: str | None = None


async def _output(request: DevopsTools, content: str) -> AgentOutput:
    if request.package_result is not None:
        return AgentOutput("package", request.package_result, request.job)
    if request.build_error is not None:
        return AgentOutput("troubleshoot", request.build_error, request.job)
    if request.build is None:
        return AgentOutput("code_qa" if request.code_alias else "general_qa", content, request.code_alias)

    # 按报告首标题裁掉模型额外输出的引导语，保留正文和末尾元数据。
    report_start = content.find("## 🚨 Jenkins构建信息")
    if report_start >= 0:
        content = content[report_start:]
    tags = list(METADATA_TAG.finditer(content))
    result = AgentOutput("troubleshoot", METADATA_TAG.sub("", content).strip(), request.job)
    if len(tags) != 1 or content[tags[0].end() :].strip():
        return result
    try:
        metadata = json.loads(tags[0][1])
    except json.JSONDecodeError:
        return result
    sha = metadata.get("commit_sha") if isinstance(metadata, dict) else None
    # show_commit 仅允许读取本次 changeSet 中可核实的完整 SHA。
    if isinstance(sha, str) and sha.lower() in request.checked_commits:
        repo = GitRepository(request.build["project_path"])
        repository = await asyncio.to_thread(repo.github_repository)
        result.open_id = await asyncio.to_thread(resolve_open_id, repository, sha.lower()) or None
    return result


class DevopsAgentV2:
    async def analyze_failed_build(self, alias: str, build_number: int, card_callback) -> AgentOutput:
        await asyncio.to_thread(card_callback, f"正在分析 Jenkins 构建 #{build_number}，请稍候...")
        request = DevopsTools(get_config())
        data = await request.load_build(alias, build_number)
        if request.build_error is not None:
            return AgentOutput("troubleshoot", data, alias)
        content = await query.run(request, f"/{REPORT_SKILL} {data}")
        return await _output(request, content)

    async def handle_user_query(self, chat_id: str, open_id: str, user_input: str, card_callback) -> AgentOutput:
        return await self._chat(chat_id, open_id, user_input, card_callback)

    async def handle_image_query(self, chat_id: str, open_id: str, image_bytes: bytes, card_callback) -> AgentOutput:
        return await self._chat(chat_id, open_id, image_bytes, card_callback)

    async def _chat(self, chat_id: str, open_id: str, prompt: str | bytes, card_callback) -> AgentOutput:
        await asyncio.to_thread(card_callback, "正在分析问题，请稍候...")
        request = DevopsTools(get_config())
        try:
            content = await query.run(request, prompt, thread_id=f"{chat_id}_{open_id}")
        except Exception:
            # Jenkins 已返回提交结果时，即使后续模型请求失败也要回执，避免用户重复打包。
            if request.package_result is None:
                raise
            content = request.package_result
        return await _output(request, content)

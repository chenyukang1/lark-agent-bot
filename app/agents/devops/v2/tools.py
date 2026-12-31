import asyncio
import json
import re
from subprocess import SubprocessError

from claude_agent_sdk import SdkMcpTool, tool

from app.agents.devops.v3.tools import create_tools as create_read_only_tools
from app.config import Config
from app.tools import JENKINS_CLIENT_POOL
from app.tools.git import GitCommandError, GitRepository

REPORT_SKILL = "devops:jenkins-failure-report"


def _text(value: str, *, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": value}], "is_error": error}


class DevopsTools:
    """Keep tool results and permissions local to one request, including resumed chats."""

    def __init__(self, config: Config):
        self.config = config
        self.jobs = {job.key for job in config.jenkins_job}
        self.projects = config.codebase
        self.skill_loaded = False
        self.code_alias: str | None = None
        self.job: str | None = None
        self.build: dict | None = None
        self.build_error: str | None = None
        self.package_result: str | None = None
        self.checked_commits: set[str] = set()

    async def on_skill(self, event, tool_use_id, context):
        if event["tool_input"].get("skill") == REPORT_SKILL:
            self.skill_loaded = True
        return {}

    def definitions(self, *, allow_build: bool) -> list[SdkMcpTool]:
        tools = [tool("show_commit", "核对本次失败构建中指定提交的作者和 diff。", {"sha": str})(self.show_commit)]
        if self.build is not None:  # Webhook already supplied the exact build.
            return tools

        for reader in create_read_only_tools(self.projects):
            if reader.name in {"resolve_revision", "list_files", "search_code", "read_file"}:
                tools.append(self._code_tool(reader))

        tools.append(tool(
            "get_failed_build",
            f"先调用 Skill {REPORT_SKILL}。查询指定构建，省略 build_number 时查询最近一次失败。",
            {
                "type": "object",
                "properties": {"job": {"type": "string"}, "build_number": {"type": "integer", "minimum": 1}},
                "required": ["job"],
            },
        )(self.get_failed_build))
        if allow_build:
            tools.append(tool(
                "trigger_build", "仅当用户本轮明确要求打包并指定环境和任务时，触发一次构建。", {"job": str}
            )(self.trigger_build))
        return tools

    def _code_tool(self, reader) -> SdkMcpTool:
        async def read(args):
            alias = args["alias"]
            if alias not in self.projects:
                return _text(f"未知项目 {alias}，可选项目：{'、'.join(self.projects)}", error=True)
            self.code_alias = alias
            result = await reader.ainvoke(args)
            return _text(json.dumps(result, ensure_ascii=False))

        return tool(reader.name, reader.description, reader.get_input_schema().model_json_schema())(read)

    async def get_failed_build(self, args):
        if not self.skill_loaded:
            return _text(f"请先调用 Skill {REPORT_SKILL}，再查询失败构建。", error=True)
        job = args["job"]
        if job not in self.jobs:
            return _text("请明确指定已配置的环境:任务名。", error=True)
        if self.job is not None:
            return _text("本轮已选择 Jenkins 任务，请勿重复查询或切换构建。", error=True)
        data = await self.load_build(job, args.get("build_number"))
        return _text(data, error=self.build_error is not None)

    async def load_build(self, job: str, build_number: int | None) -> str:
        self.job = job
        client = await asyncio.to_thread(JENKINS_CLIENT_POOL.get_jenkins_client, job)
        if build_number is None:
            payload = await asyncio.to_thread(client.get_latest_failed_build_info)
        else:
            payload = await asyncio.to_thread(client.get_failed_build_info, build_number)
        try:
            self.build = json.loads(payload)
        except json.JSONDecodeError:
            self.build_error = payload
            return payload
        return json.dumps({k: v for k, v in self.build.items() if k != "project_path"}, ensure_ascii=False)

    async def show_commit(self, args):
        sha = args["sha"].lower()
        if not self.build or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha) or not any(
            item["id"].lower() == sha for item in self.build.get("commits", [])
        ):
            return _text("只能查看本次失败构建 changeSet 中的完整提交 SHA。", error=True)

        def inspect_commit():
            repo = GitRepository(self.build["project_path"], timeout=60)
            try:
                repo.require_commit(sha)
            except GitCommandError:
                repo.fetch()
            name, _ = repo.commit_author(sha)
            patch, _ = repo.commit_changes(sha)
            return f"提交：{sha}\n作者：{name}\n{patch}"

        try:
            evidence = await asyncio.to_thread(inspect_commit)
        except (OSError, SubprocessError):
            return _text("无法读取该提交，请在报告中注明缺失的代码证据。", error=True)
        self.checked_commits.add(sha)
        return _text(evidence)

    async def trigger_build(self, args):
        if self.skill_loaded or self.code_alias or self.job is not None:
            return _text("排障、代码查询或已提交任务时禁止触发构建。", error=True)
        job = args["job"]
        if job not in self.jobs:
            return _text("请明确指定已配置的环境:任务名。", error=True)
        self.job = job
        client = await asyncio.to_thread(JENKINS_CLIENT_POOL.get_jenkins_client, job)
        self.package_result = await asyncio.to_thread(client.trigger_jenkins_build)
        return _text(self.package_result)

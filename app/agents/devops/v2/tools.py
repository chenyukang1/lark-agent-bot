import asyncio
import json
import re
from subprocess import SubprocessError

from claude_agent_sdk import SdkMcpTool, tool

from app.agents.devops.v3.tools import create_tools as create_read_only_tools
from app.config import Config
from app.tools import JENKINS_CLIENT_POOL, github
from app.tools.git import GitCommandError, GitRepository

REPORT_SKILL = "devops:jenkins-failure-report"
FULL_SHA = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")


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
        tools = [
            tool("show_commit", "核对本次失败构建中指定提交的作者和 diff。", {"sha": str})(self.show_commit),
            self._github_tool(github.get_commit, {"sha": {"type": "string"}}, "sha"),
        ]
        if self.build is not None:  # Webhook already supplied the exact build.
            return tools

        positive_int = {"type": "integer", "minimum": 1}
        tools.extend([
            self._github_tool(github.list_branches, {"page": positive_int}),
            self._github_tool(github.list_commits, {
                "ref": {"type": "string"}, "path": {"type": "string"}, "page": positive_int,
            }),
            self._github_tool(github.list_pull_requests, {
                "state": {"type": "string", "enum": ["open", "closed", "all"]},
                "base": {"type": "string"}, "page": positive_int,
            }),
            self._github_tool(github.get_pull_request, {"number": positive_int}, "number"),
        ])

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

    def _github_tool(self, reader, fields: dict, *required: str) -> SdkMcpTool:
        is_commit = reader is github.get_commit
        schema = {
            "type": "object",
            "properties": {"alias": {"type": "string", "description": "已配置的项目名"}, **fields},
            "required": list(required),
            "additionalProperties": False,
        }
        if not is_commit:
            schema["required"].append("alias")

        async def read(args):
            alias = args.get("alias")
            if self.build is not None or self.skill_loaded:
                if not is_commit or not self._is_build_commit(args.get("sha", "")):
                    return _text("排障时只能查询本次失败构建 changeSet 中的提交。", error=True)
                project_path = self.build["project_path"]
            else:
                if is_commit and not FULL_SHA.fullmatch(args.get("sha", "")):
                    return _text("请提供完整的 Git 提交 SHA。", error=True)
                if alias not in self.projects:
                    return _text(f"请指定项目，可选项目：{'、'.join(self.projects)}", error=True)
                self.code_alias = alias
                project_path = self.projects[alias].project_path

            def lookup():
                name = GitRepository(project_path).github_repository()
                if not name:
                    return _text("无法从该项目的 origin 识别 GitHub 仓库。", error=True)
                params = {k: args[k] for k in fields if k in args}
                with github.open_repository(name) as repo:
                    result = reader(repo, **params)
                return _text(json.dumps({"repository": name, **result}, ensure_ascii=False))

            try:
                return await asyncio.to_thread(lookup)
            except github.GithubException as exc:
                return _text(f"GitHub 查询失败（HTTP {exc.status}），请检查资源、访问权限或请求限额。", error=True)
            except OSError:
                return _text("GitHub 连接失败，请稍后重试。", error=True)

        return tool(f"github_{reader.__name__}", reader.__doc__, schema)(read)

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

    def _is_build_commit(self, sha: str) -> bool:
        return self.build is not None and FULL_SHA.fullmatch(sha) is not None and any(
            item["id"].lower() == sha.lower() for item in self.build.get("commits", [])
        )

    async def show_commit(self, args):
        sha = args["sha"].lower()
        if not self._is_build_commit(sha):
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

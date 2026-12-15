"""The Jenkins SDK boundary, reusable outside the bot."""

import json
import logging
import re
import time
from threading import Lock

import jenkins

from app.config import CodebaseConfig, get_config

logger = logging.getLogger(__name__)


class JenkinsClientPool:
    def __init__(self) -> None:
        self._pool: dict[str, JenkinsClient] = {}
        self._lock = Lock()

    def get_jenkins_client(self, alias: str) -> JenkinsClient:
        client = self._pool.get(alias)
        if client is not None:
            return client

        with self._lock:
            client = self._pool.get(alias)
            if client is None:
                codebase_config: CodebaseConfig = get_config()["codebase_configs"][alias]
                client = JenkinsClient(
                    codebase_config=codebase_config,
                )
                self._pool[alias] = client

        return client


class JenkinsClient:
    def __init__(self, codebase_config: CodebaseConfig) -> None:
        self._server = jenkins.Jenkins(
            url=codebase_config.jenkins_url,
            username=codebase_config.jenkins_user,
            password=codebase_config.jenkins_token,
        )
        self._codebase_config = codebase_config
        self._build_lock = Lock()

    def get_job_info(self) -> dict:
        return self._server.get_job_info(self._codebase_config.jenkins_job_name)

    def get_job_names(self) -> list[str]:
        return sorted({job["fullname"] for job in self._server.get_all_jobs() if "jobs" not in job})

    def get_build_info(self, build_number: int) -> dict:
        return self._server.get_build_info(self._codebase_config.jenkins_job_name, build_number)

    def get_build_console_output(self, build_number: int) -> str:
        return self._server.get_build_console_output(self._codebase_config.jenkins_job_name, build_number)

    def trigger_jenkins_build(self) -> str:
        """使用指定别名的 Jenkins 配置触发一次构建。"""
        try:
            code_base_config = self._codebase_config
            queue_id = self.queue_build()
            logger.info(f"Jenkins 打包已触发: job={code_base_config.jenkins_job_name}, queue_id={queue_id}")
            job_url = f"{code_base_config.jenkins_url.rstrip('/')}/job/{code_base_config.jenkins_job_name}/"
            return (
                f"已触发 Jenkins 打包任务【{code_base_config.jenkins_job_name}】\n"
                f"队列 ID：{queue_id}\n"
                f"Jenkins 地址：[查看任务]({job_url})"
            )
        except JenkinsBuildBusyError as e:
            return f"触发 Jenkins 打包失败: {e}"
        except Exception as e:
            logger.exception(f"触发 Jenkins 打包失败: job={code_base_config.jenkins_job_name}")
            return f"触发 Jenkins 打包失败: {e}"

    def queue_build(self) -> int:
        """Submit only when this Job has no running or queued build."""
        job_name = self._codebase_config.jenkins_job_name
        if not self._build_lock.acquire(blocking=False):
            raise JenkinsBuildBusyError(f"任务【{job_name}】正在提交打包请求，请稍后重试。")
        try:
            item = "job/" + "/job/".join(job_name.split("/"))
            # allBuilds also covers older concurrent builds and Pipelines waiting
            # without an executor; scanning executors or lastBuild would miss them.
            status = self._server.get_info(item, query="?tree=inQueue,allBuilds[number,building]")
            if not isinstance(status.get("inQueue"), bool) or not isinstance(status.get("allBuilds"), list):
                raise JenkinsBuildException("无法确认 Jenkins 任务状态，已取消本次打包。")
            if status["inQueue"]:
                raise JenkinsBuildBusyError(f"任务【{job_name}】已有打包任务在排队，请稍后重试。")
            for build in status["allBuilds"]:
                if not isinstance(build.get("building"), bool):
                    raise JenkinsBuildException("无法确认 Jenkins 构建状态，已取消本次打包。")
                if build["building"]:
                    raise JenkinsBuildBusyError(f"任务【{job_name}】的构建 #{build['number']} 正在执行，请稍后重试。")
            return self._server.build_job(job_name)
        finally:
            self._build_lock.release()

    def wait_for_build_result(self, queue_id: int, *, timeout: float = 21600, poll_interval: float = 5) -> dict:
        """Resolve a queued build and wait for its terminal Jenkins result."""
        deadline = time.monotonic() + timeout
        build_number = None
        while time.monotonic() < deadline:
            if build_number is None:
                queue_item = self._server.get_queue_item(queue_id)
                if queue_item.get("cancelled"):
                    return {
                        "build_number": None,
                        "build_url": "",
                        "result": "CANCELLED",
                    }
                executable = queue_item.get("executable") or {}
                build_number = executable.get("number")
            if build_number is not None:
                build_info = self.get_build_info(build_number)
                if build_info.get("result") is not None:
                    return {
                        "build_number": build_number,
                        "build_url": build_info["url"],
                        "result": build_info["result"],
                    }
            time.sleep(poll_interval)
        raise TimeoutError(f"等待 Jenkins 队列 #{queue_id} 构建结果超时")

    def get_latest_failed_build_info(self) -> str:
        """
        获取当前客户端绑定的 Jenkins Job 最新一次失败构建的完整信息。
        :return jenkins_job_name: Jenkins Job 名称
        :return build_number: 构建号
        :return build_url: 构建 URL
        :return duration_ms: 构建时长
        :return commit_range: Commit 区间
        :return error_snippets: 从控制台提取的错误片段
        :return git_branch: Git 分支名称
        """
        job_name = self._codebase_config.jenkins_job_name
        try:
            job_info = self.get_job_info()
            last_failed_build = job_info.get("lastFailedBuild")
            if not last_failed_build:
                logger.exception(f"{job_name} 当前没有失败构建记录")
                return f"{job_name} 当前没有失败构建记录"

            failed_build_number = last_failed_build["number"]
            return self.get_failed_build_info(failed_build_number)

        except Exception:
            logger.exception("获取 Jenkins 信息失败")
            return "获取 Jenkins 最新失败构建失败"

    def get_failed_build_info(self, build_number: int) -> str:
        """Read the exact failed build that produced a webhook event."""
        payload = self.get_failed_build_metadata(build_number)
        if isinstance(payload, str):
            return payload
        console_log = self.get_build_console_output(build_number)
        payload["build_errors"] = self.extract_jenkins_build_errors(console_log)
        payload["server_errors"] = self.extract_server_startup_errors(console_log)
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def get_failed_build_metadata(self, build_number: int) -> dict | str:
        """Read build identity and changeSets without downloading console output."""
        build_info = self.get_build_info(build_number)
        if build_info.get("result") != "FAILURE":
            logger.exception(f"构建 #{build_number} 的状态不是 FAILURE: {build_info.get('result')}")
            return f"构建 #{build_number} 的状态不是 FAILURE: {build_info.get('result')}"

        change_sets = [build_info.get("changeSet") or {}, *(build_info.get("changeSets") or [])]
        payload = {
            "jenkins_job_name": self._codebase_config.jenkins_job_name,
            "build_number": build_number,
            "build_url": build_info["url"].rstrip("/"),
            "duration_ms": build_info.get("duration", 0),
            "commit_range": self._extract_commit_range(build_info),
            "commits": [
                {"id": item.get("commitId", ""), "message": item.get("msg", "")}
                for changes in change_sets
                for item in changes.get("items", [])
                if item.get("commitId")
            ],
            "project_path": self._codebase_config.project_path,
            "git_branch": self._codebase_config.git_branch,
        }
        if self._codebase_config.github_repository:
            payload["github_repository"] = self._codebase_config.github_repository
        return payload

    def extract_jenkins_build_errors(self, console_log: str, max_lines: int = 60) -> str:
        """从 Jenkins 控制台日志中提取编译失败、测试失败、Maven 报错等关键行。"""
        if not console_log.strip():
            return "控制台日志为空，无法提取错误片段。"

        keywords = [
            r"APPLICATION FAILED TO START",
            r"BUILD FAILURE",
            r"Compilation failure",
        ]

        error_index = -1
        lines = console_log.splitlines()
        for i, line in enumerate(lines):
            if any(re.search(kw, line, re.IGNORECASE) for kw in keywords):
                error_index = i
                break

        if error_index != -1:
            logger.debug(f"构建错误成功匹配到核心错误起点（第 {error_index} 行）")
            return "\n".join(lines[error_index:])

        logger.debug(f"构建错误未匹配到核心错误起点，返回最后 {max_lines} 行")
        return "\n".join(lines[-max_lines:])

    def extract_server_startup_errors(self, console_log: str) -> str:
        """从 Jenkins 控制台日志中提取服务器启动日志"""
        if not console_log.strip():
            return "控制台日志为空，无法提取服务器错误信息。"

        error_index = -1
        error_pattern = re.compile(r"最近 100 行启动日志", re.IGNORECASE)
        lines = console_log.splitlines()
        for i, line in enumerate(lines):
            if error_pattern.search(line):
                error_index = i
                break

        if error_index != -1:
            logger.debug(f"启动日志成功匹配到核心错误起点（第 {error_index} 行）")
            return "\n".join(lines[error_index + 1 : error_index + 101])
        else:
            logger.debug("启动日志未匹配到核心错误起点")
            return ""

    def _extract_commit_range(self, build_info: dict) -> str:
        change_set = build_info.get("changeSet") or {}
        items = change_set.get("items", [])
        if not items:
            return ""
        return items[0].get("commitId") + ".." + items[-1].get("commitId")


class JenkinsBuildException(Exception):
    """Jenkins build exception"""


class JenkinsBuildBusyError(JenkinsBuildException):
    """The Job already has a queued, running, or locally submitting build."""

"""Feishu delivery and Jenkins evidence for the V2 Claude conversation loop."""

import asyncio
import json
import logging
import os
import re
from functools import lru_cache
from pathlib import Path
from threading import Lock

from lark_oapi.api.im.v1 import GetImageRequest

from app.agents.devops.v2.claude_session import ClaudeSession, SessionUnavailable
from app.agents.devops.v2.claude_tools import PackageRequest
from app.agents.devops.v2.session_queue import SessionEvent, SessionQueue, SessionStore
from app.agents.devops.v2.specialists.codebase import (
    METADATA_TAG,
    GitHubBuildReport,
    build_analysis_prompt,
    format_build_report,
)
from app.agents.devops.v2.specialists.image import ImageAnalyzeAgent
from app.config import get_config
from app.lark import get_lark_client
from app.lark.model import SendAlarmCardPayload, UpdateAlarmCardPayload
from app.tools import JENKINS_CLIENT_POOL
from app.tools.git import GitRepository

logger = logging.getLogger(__name__)
_queue_lock = Lock()

_REPORT_HEADER = "## 🚨 Jenkins构建信息"
_PACKAGE_COMMAND = re.compile(r"^\s*/(?:build|rebuild|打包)\s+(\S+)\s*$", re.IGNORECASE)


def bot_id() -> str:
    return os.environ["APP_ID"]


def get_session_queue() -> SessionQueue:
    with _queue_lock:
        return _create_queue()


@lru_cache(maxsize=1)
def _create_queue() -> SessionQueue:
    root = Path(os.getenv("SESSION_DIR", "data/sessions")).resolve()
    store = SessionStore(root / "sessions.sqlite3")
    conversation = ConversationTurns(store, ClaudeSession(root))
    return SessionQueue(store, conversation.process)


class ConversationTurns:
    def __init__(self, store: SessionStore, session: ClaudeSession) -> None:
        self.store = store
        self.session = session

    async def process(self, row) -> None:
        event = SessionEvent(**json.loads(row["event"]))
        turn_id = row["id"]
        card = row["card"]
        if not card:
            card = await asyncio.to_thread(self._send_card, event)
            self.store.card(turn_id, card)

        if row["result"]:
            result = json.loads(row["result"])
        else:
            session_id = None
            try:
                session_id, result = await self._run_turn(event, row)
            except SessionUnavailable:
                result = self._result("原 Claude 会话记录不可用，无法继续这段调查。", failed=True)
            except Exception:
                logger.exception("V2 Claude 会话执行失败: turn=%s", turn_id)
                result = self._result("处理失败，请稍后重试。", failed=True)
            self.store.save_result(turn_id, event.conversation, session_id, result)
        await asyncio.to_thread(self._deliver, event, card, result)

    async def _run_turn(self, event: SessionEvent, row) -> tuple[str | None, dict]:
        payload = {"source": event.kind, "actor": event.actor, "reply_to": event.reply_ids}
        report = None
        build = json.loads(row["build"]) if row["build"] else self.store.reply_build(event)
        package = None
        if event.kind == "jenkins":
            report, build = await self._load_build(event.alias, event.build_number)
            payload["text"] = "分析 Jenkins 失败构建并生成报告。"
        else:
            text = await self._message_text(event)
            payload["text"] = text
            if event.kind == "image":
                return self.store.session(event.conversation), self._result("暂不支持图像输入", failed=True)
            name, alias = self._package_request(text)
            if name and alias is None:
                available = "、".join(get_config()["codebase_configs"])
                return self.store.session(event.conversation), self._result(
                    f"无法唯一识别项目 `{name}`，请指定项目别名：{available}", failed=True
                )
            if alias:
                package = PackageRequest(self.store, row["id"], alias)
        if build:
            build = {key: build[key] for key in ("alias", "job", "number", "commits")}
            self.store.build(row["id"], build)
            payload["build"] = build
        if isinstance(report, dict):
            payload["report_instructions"] = build_analysis_prompt(report, logs_via_tool=True)
        elif report:
            payload["jenkins_status"] = report
        session_id = self.store.session(event.conversation)
        try:
            resumed_id, answer, bound = await self.session.run(
                event.conversation, session_id, payload, package=package
            )
        except Exception:
            if package and (action := package.result()):
                logger.exception("打包结果无法写入 Claude 会话: turn=%s", row["id"])
                return session_id, self._result(action, intent="package", failed=not action.startswith("已触发"))
            raise

        if package:
            action = package.result() or "本轮未调用 Jenkins 打包工具，尚未提交构建。"
            result = self._result(action, intent="package", failed=not action.startswith("已触发"))
        elif build and isinstance(report, dict):
            result = self._report_result(await format_build_report(report, answer), build)
        elif isinstance(report, str):
            result = self._result(report, intent="troubleshoot", failed=True)
        elif bound and _REPORT_HEADER in answer:
            build = bound["build"]
            self.store.build(row["id"], build)
            result = self._report_result(await format_build_report(bound["report"], answer), build)
        else:
            result = self._result(
                METADATA_TAG.sub("", answer).strip(), intent="troubleshoot" if build else "general_qa"
            )
        return resumed_id, result

    @staticmethod
    def _package_request(text: str) -> tuple[str, str | None]:
        """Parse an explicit packaging command; unknown names never trigger a build."""
        match = _PACKAGE_COMMAND.match(text)
        if not match:
            return "", None
        name = match.group(1)
        configs = get_config()["codebase_configs"]
        if name in configs:
            return name, name
        matches = [alias for alias, config in configs.items() if name == config.jenkins_job_name]
        return name, matches[0] if len(matches) == 1 else None

    @staticmethod
    def _report_result(formatted, build: dict) -> dict:
        content = formatted.content if isinstance(formatted, GitHubBuildReport) else formatted
        author = formatted.author_open_id if isinstance(formatted, GitHubBuildReport) else None
        return ConversationTurns._result(
            content,
            intent="troubleshoot",
            alias=build["alias"],
            number=build["number"],
            author=author,
            report=True,
        )

    @staticmethod
    async def _load_build(alias: str, number: int | None = None) -> tuple[dict | str, dict | None]:
        config = get_config()["codebase_configs"][alias]
        client = JENKINS_CLIENT_POOL.get_jenkins_client(alias)
        if number is None:
            job = await asyncio.to_thread(client.get_job_info)
            failed = job.get("lastFailedBuild")
            if not failed:
                return f"{config.jenkins_job_name} 当前没有失败构建记录。", None
            number = failed["number"]
        report = await asyncio.to_thread(client.get_failed_build_metadata, number)
        if isinstance(report, str):
            return report, {"alias": alias, "job": config.jenkins_job_name, "number": number, "commits": []}
        commits = [
            item["id"].lower()
            for item in report.get("commits", [])
            if re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", item["id"])
        ]
        if commits:
            try:
                await asyncio.to_thread(GitRepository(config.project_path, timeout=30).fetch)
            except Exception:
                logger.warning("无法更新 V2 排查仓库: alias=%s", alias)
        return report, {
            "alias": alias,
            "job": config.jenkins_job_name,
            "number": report["build_number"],
            "commits": commits,
        }

    @staticmethod
    async def _message_text(event: SessionEvent) -> str:
        if event.kind == "text":
            return event.content

        def download() -> bytes:
            request = GetImageRequest.builder().image_key(event.content).build()
            response = get_lark_client().im.v1.image.get(request)
            if not response.success():
                raise RuntimeError("Feishu image download failed")
            return response.data.content

        image = await asyncio.to_thread(download)
        return await ImageAnalyzeAgent().analyze_image_content(image) or "图片中未识别出有效文字。"

    @staticmethod
    def _result(text, *, intent="general_qa", alias=None, number=None, author=None, failed=False, report=False):
        return dict(text=text, intent=intent, alias=alias, number=number, author=author, failed=failed, report=report)

    @staticmethod
    def _send_card(event: SessionEvent) -> str:
        intro = (
            f"收到 Jenkins 构建失败通知 · {event.content} #{event.build_number}，等待分析..."
            if event.kind == "jenkins"
            else "收到消息，正在思考中..."
        )
        response = get_lark_client().send_alarm_card(
            SendAlarmCardPayload(
                receive_id_type=event.receive_type,
                receive_id=event.receive_id,
                report_content=intro,
            )
        )
        if not response.data or not response.data.message_id:
            raise RuntimeError("Feishu did not return a card ID")
        return response.data.message_id

    @staticmethod
    def _deliver(event: SessionEvent, card: str, result: dict) -> None:
        if result["report"]:
            from app.lark.handlers import deliver_build_report

            text = result["text"]
            if result["author"] is not None:
                text = GitHubBuildReport(text, result["author"])
            deliver_build_report(
                card,
                event.receive_type,
                event.receive_id,
                text,
                alias=result["alias"],
                source_build_number=result["number"],
            )
            return
        get_lark_client().update_alarm_card(
            UpdateAlarmCardPayload(
                message_id=card,
                report_type=result["intent"],
                report_content=result["text"],
                status="failed" if result["failed"] else "success",
            )
        )

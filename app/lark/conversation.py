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

from app.agents.devops.router import DevopsRouter, DevopsRouterDecision
from app.agents.devops.v2.claude_session import ClaudeSession, SessionUnavailable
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
_BUILD_NUMBER = re.compile(r"(?:[#＃]|构建号?\s*[:：]?\s*)([1-9][0-9]{0,14})(?![0-9])")
_LATEST = re.compile(r"最新|最近一次|\blatest\b", re.IGNORECASE)
_BUILD_WORD = re.compile(r"Jenkins|流水线|构建|打包|[#＃][0-9]|\bbuild\b", re.IGNORECASE)


def bot_id() -> str:
    return os.environ["APP_ID"]


def get_session_queue() -> SessionQueue:
    with _queue_lock:
        return _create_queue()


@lru_cache(maxsize=1)
def _create_queue() -> SessionQueue:
    root = Path(os.getenv("V2_SESSION_DIR", "logs/v2-sessions")).resolve()
    store = SessionStore(root / "sessions.sqlite3")
    conversation = ConversationTurns(store, ClaudeSession(root))
    return SessionQueue(store, conversation.process)


class ConversationTurns:
    def __init__(self, store: SessionStore, claude: ClaudeSession) -> None:
        self.store = store
        self.claude = claude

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
        action = None
        if event.kind == "jenkins":
            report, build = await self._load_build(event.alias, event.build_number)
            payload["text"] = "分析 Jenkins 失败构建并生成报告。"
        else:
            text = await self._message_text(event)
            payload["text"] = text
            if event.kind == "text" and row["action"]:
                action = (
                    "服务重启，无法确认上次打包请求是否已提交，请在 Jenkins 核对。"
                    if row["action"] == "submitting"
                    else row["action"]
                )
            elif event.kind == "text" and _BUILD_WORD.search(text) and (build is None or _BUILD_NUMBER.search(text)):
                route = await asyncio.to_thread(self._route_current, text)
                if route.intent == "troubleshoot" and route.alias and build is None:
                    match = _BUILD_NUMBER.search(text)
                    if match or _LATEST.search(text):
                        number = int(match[1]) if match else None
                        report, build = await self._load_build(route.alias, number)
                elif route.intent == "package" and route.alias and self._explicit_package(text):
                    self.store.action(row["id"], "submitting")
                    client = JENKINS_CLIENT_POOL.get_jenkins_client(route.alias)
                    action = await asyncio.to_thread(client.trigger_jenkins_build)
                    self.store.action(row["id"], action)
        if build:
            self.store.build(row["id"], build)
            payload["build"] = build
        if isinstance(report, dict):
            payload["report_instructions"] = build_analysis_prompt(report, logs_via_mcp=True)
        elif report:
            payload["jenkins_status"] = report
        if action:
            payload["jenkins_action_result"] = action

        session_id = self.store.session(event.conversation)
        try:
            resumed_id, answer = await self.claude.run(event.conversation, session_id, payload)
        except Exception:
            if action:
                logger.exception("打包结果无法写入 Claude 会话: turn=%s", row["id"])
                return session_id, self._result(action, intent="package", failed=True)
            raise

        if action:
            result = self._result(action, intent="package", failed=not action.startswith("已触发"))
        elif isinstance(report, dict):
            formatted = await format_build_report(report, answer)
            result = self._result(
                formatted.content if isinstance(formatted, GitHubBuildReport) else formatted,
                intent="troubleshoot",
                alias=build["alias"],
                number=build["number"],
                author=formatted.author_open_id if isinstance(formatted, GitHubBuildReport) else None,
                report=True,
            )
        elif isinstance(report, str):
            result = self._result(report, intent="troubleshoot", failed=True)
        else:
            result = self._result(
                METADATA_TAG.sub("", answer).strip(), intent="troubleshoot" if build else "general_qa"
            )
        return resumed_id, result

    @staticmethod
    def _route_current(text: str) -> DevopsRouterDecision:
        return DevopsRouter().route(text)

    @staticmethod
    def _explicit_package(text: str) -> bool:
        return bool(
            re.search(
                r"(?:触发|执行|启动|重新).{0,24}(?:打包|构建)|(?:帮我|请).{0,24}打包(?:一下|一次)?[。！!\s]*$",
                text,
            )
        )

    @staticmethod
    async def _load_build(alias: str, number: int | None) -> tuple[dict | str, dict | None]:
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
            else "收到消息，等待处理..."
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
            from app.lark.handlers import handle_agent_output

            text = result["text"]
            if result["author"] is not None:
                text = GitHubBuildReport(text, result["author"])
            handle_agent_output(
                card,
                event.receive_type,
                event.receive_id,
                (DevopsRouterDecision(intent="troubleshoot", alias=result["alias"]), text),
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

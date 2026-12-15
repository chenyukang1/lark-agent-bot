import asyncio
import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    P2ImChatAccessEventBotP2pChatEnteredV1,
    P2ImMessageReceiveV1,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

from app.agents.devops.router import DevopsRouterDecision
from app.agents.devops.v2.session_queue import SessionEvent
from app.agents.devops.v2.specialists.codebase import GitHubBuildReport
from app.lark.conversation import bot_id, get_session_queue
from app.lark.model import (
    SendAlarmCardPayload,
    SendMessagePayload,
    SendRebuildCardPayload,
    UpdateAlarmCardPayload,
)
from app.lark.users import resolve_open_id
from app.tools import JENKINS_CLIENT_POOL
from app.tools.build_tracker import BuildTracker
from app.tools.jenkins import JenkinsBuildBusyError

from . import get_lark_client

logger = logging.getLogger(__name__)
card_states = {}


@dataclass
class AgentOutputResult:
    open_id: str | None
    decision: DevopsRouterDecision
    notify_content: str | None
    report_content: str
    status: Literal["success", "failed"]


class P2ImMessageReceiveV1Handler:
    def handle(self, data: P2ImMessageReceiveV1) -> None:
        event = data.event
        if not event or not event.message or not event.sender or not event.sender.sender_id:
            return
        message = event.message
        actor = event.sender.sender_id.open_id
        group = message.chat_type == "group"
        receive_type = "chat_id" if group else "open_id"
        receive_id = message.chat_id if group else actor
        if not actor or not receive_id or not message.message_id:
            return
        if event.sender.sender_type not in (None, "user"):
            return

        kind = message.message_type
        if kind not in ("text", "image"):
            return
        try:
            value = json.loads(message.content)["text" if kind == "text" else "image_key"]
            if not isinstance(value, str) or not value.strip():
                raise ValueError("empty message")
        except ValueError, KeyError, TypeError:
            logger.warning("无法解析飞书消息: message_id=%s", message.message_id)
            return

        get_session_queue().enqueue(
            SessionEvent(
                bot=bot_id(),
                receive_type=receive_type,
                receive_id=receive_id,
                event_id=message.message_id,
                actor=actor,
                kind=kind,
                content=value,
                reply_ids=tuple(dict.fromkeys(ref for ref in (message.parent_id, message.root_id) if ref)),
            )
        )


class P2ImChatAccessEventBotP2PChatEnteredV1Handler:
    def __init__(self) -> None:
        self._lark_client = get_lark_client()
        self.welcomed = set[str]()

    def handle(self, data: P2ImChatAccessEventBotP2pChatEnteredV1):
        open_id = data.event.operator_id.open_id  # type: ignore
        if open_id in self.welcomed:
            return

        lark.logger.info(f"欢迎用户 {open_id}")
        self.welcomed.add(open_id)
        return self._lark_client.send_welcome_card(open_id)


class P2CardActionTriggerHandler:
    def __init__(self) -> None:
        self._lark_client = get_lark_client()
        self._tracker = BuildTracker()
        self._background_tasks: set[asyncio.Task[None]] = set()
        for attempt in self._tracker.pending():
            threading.Thread(
                target=self._monitor_rebuild,
                args=(attempt,),
                daemon=True,
                name=f"rebuild-{attempt['queue_id']}",
            ).start()

    def handle(self, data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
        if not data.event:
            logger.warning("Data event None when card action trigger")
            return P2CardActionTriggerResponse()

        if not data.event.context:
            logger.warning("Data event context None when card action trigger")
            return P2CardActionTriggerResponse()

        message_id = data.event.context.open_message_id
        open_id = data.event.operator.open_id if data.event.operator else None
        if not message_id or not open_id:
            logger.warning("Missing message ID or operator open ID in card action")
            return P2CardActionTriggerResponse()

        # Claim the card before yielding to the event loop so duplicate callbacks
        # cannot schedule the same Jenkins build more than once.
        payload = card_states.pop(message_id, None)
        if not payload:
            return P2CardActionTriggerResponse()

        alias = payload["alias"]
        if not alias:
            return P2CardActionTriggerResponse()

        # SDK 回调必须同步返回；Jenkins 和飞书的同步请求都在线程中执行。
        task = asyncio.create_task(
            asyncio.to_thread(
                self._trigger_build_and_send_card,
                alias=alias,
                message_id=message_id,
                open_id=open_id,
                report_content=payload["report_content"],
                alarm_time=payload["alarm_time"],
                source_build_number=payload.get("source_build_number"),
            )
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

        return P2CardActionTriggerResponse(
            {
                "toast": {
                    "type": "info",
                    "content": "已收到构建请求，正在后台触发",
                },
            }
        )

    def _trigger_build_and_send_card(
        self,
        *,
        alias: str,
        message_id: str,
        open_id: str,
        report_content: str,
        alarm_time: str,
        source_build_number: int | None,
    ) -> None:
        try:
            jenkins_client = JENKINS_CLIENT_POOL.get_jenkins_client(alias=alias)
            queue_id = jenkins_client.queue_build()
            self._tracker.record_queued(
                card_message_id=message_id,
                alias=alias,
                open_id=open_id,
                report_content=report_content,
                alarm_time=alarm_time,
                source_build_number=source_build_number,
                queue_id=queue_id,
            )
            try:
                self._lark_client.send_alarm_card(
                    SendAlarmCardPayload(
                        receive_id_type="open_id",
                        receive_id=open_id,
                        report_content=f"Jenkins 重建已进入队列 #{queue_id}，等待构建结果。",
                    )
                )
            except Exception:
                logger.exception("重建入队通知发送失败: message_id=%s", message_id)
            self._monitor_rebuild(
                {
                    "card_message_id": message_id,
                    "alias": alias,
                    "open_id": open_id,
                    "report_content": report_content,
                    "alarm_time": alarm_time,
                    "queue_id": queue_id,
                    "result": None,
                }
            )
        except JenkinsBuildBusyError as exc:
            card_states[message_id] = {
                "alias": alias,
                "report_content": report_content,
                "alarm_time": alarm_time,
                "source_build_number": source_build_number,
            }
            try:
                self._lark_client.send_message(
                    SendMessagePayload(
                        receive_id_type="open_id",
                        receive_id=open_id,
                        msg_type="text",
                        content=json.dumps({"text": f"触发 Jenkins 重建失败：{exc}"}, ensure_ascii=False),
                    )
                )
            except Exception:
                logger.exception("重建拒绝通知发送失败: message_id=%s", message_id)
        except Exception:
            logger.exception(
                "卡片回调后台构建或发卡失败: alias=%s, message_id=%s",
                alias,
                message_id,
            )

    def _monitor_rebuild(self, attempt: dict) -> None:
        message_id = attempt["card_message_id"]
        try:
            result = attempt["result"]
            if result is None:
                client = JENKINS_CLIENT_POOL.get_jenkins_client(attempt["alias"])
                outcome = client.wait_for_build_result(attempt["queue_id"])
                result = outcome["result"]
                self._tracker.record_result(
                    message_id,
                    build_number=outcome["build_number"],
                    build_url=outcome["build_url"],
                    result=result,
                )
            else:
                outcome = attempt
            build_label = (
                f"构建 #{outcome['build_number']}"
                if outcome["build_number"] is not None
                else f"队列 #{attempt['queue_id']}"
            )
            result_message = f"Jenkins {build_label} 结果：{result}"
            if outcome["build_url"]:
                result_message += f"\n构建链接：{outcome['build_url']}"
            self._lark_client.send_alarm_card(
                SendAlarmCardPayload(
                    receive_id_type="open_id",
                    receive_id=attempt["open_id"],
                    report_content=result_message,
                )
            )
            if result == "SUCCESS":
                self._lark_client.mark_rebuild_card_resolved(
                    message_id,
                    report_content=attempt["report_content"],
                    alarm_time=attempt["alarm_time"],
                )
            self._tracker.mark_notified(message_id)
        except Exception:
            logger.exception("跟踪 Jenkins 重建失败: message_id=%s", message_id)
            try:
                self._lark_client.send_alarm_card(
                    SendAlarmCardPayload(
                        receive_id_type="open_id",
                        receive_id=attempt["open_id"],
                        report_content=(
                            f"Jenkins 队列 #{attempt['queue_id']} 的结果暂时无法确认。"
                            "故障卡片仍待处理，请查看 Jenkins 构建状态。"
                        ),
                    )
                )
            except Exception:
                logger.exception("重建跟踪异常通知发送失败: message_id=%s", message_id)


def handle_agent_output(
    card_message_id: str,
    receive_id_type: str,
    receive_id: str,
    agent_output: tuple[DevopsRouterDecision, str | GitHubBuildReport],
    *,
    source_build_number: int | None = None,
) -> None:
    output_result = parse_agent_output(agent_output)
    lark_client = get_lark_client()

    update_alarm_card_payload = UpdateAlarmCardPayload(
        message_id=card_message_id,
        report_type=output_result.decision.intent,
        report_content=output_result.report_content,
        status=output_result.status,
    )
    lark_client.update_alarm_card(update_alarm_card_payload)

    if output_result.notify_content:
        lark_client.send_message(
            SendMessagePayload(
                receive_id_type=receive_id_type,
                receive_id=receive_id,
                msg_type="text",
                content=output_result.notify_content,
            ),
        )

    if output_result.open_id:
        alarm_time = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S (UTC+8)")
        send_rebuild_card_payload = SendRebuildCardPayload(
            open_id=output_result.open_id,
            report_content=output_result.report_content,
            alarm_time=alarm_time,
        )
        response = lark_client.send_rebuild_card(send_rebuild_card_payload)
        if response.data and response.data.message_id:
            card_states[response.data.message_id] = {
                "report_content": output_result.report_content,
                "alias": output_result.decision.alias,
                "alarm_time": alarm_time,
                "source_build_number": source_build_number,
            }


def parse_agent_output(
    agent_output: tuple[DevopsRouterDecision, str | GitHubBuildReport],
) -> AgentOutputResult:
    decision, content = agent_output
    if isinstance(content, GitHubBuildReport):
        open_id = content.author_open_id or None
        notification = _mention_notification(f'<at user_id="{open_id}"></at>') if open_id else None
        return AgentOutputResult(open_id, decision, notification, content.content, "success")

    try:
        metadata_matches = re.findall(r"\$\$METADATA:(.*?)\$\$", content)

        if metadata_matches:
            try:
                metadata = json.loads(metadata_matches[0])
            except json.JSONDecodeError as e:
                logger.error("解析 METADATA 失败: %s, error: %s", metadata_matches[0], e)
                raise ValueError("解析 METADATA 失败")

            open_id, notify_content = _build_notify_content(metadata)
            report_content = re.sub(r"\$\$METADATA:.*?\$\$", "", content).strip()
        else:
            logger.debug("agent_output 中没有找到元数据标签")
            open_id, notify_content = None, None
            report_content = content

        status = (
            "failed" if decision.intent == "package" and content.startswith("触发 Jenkins 打包失败:") else "success"
        )
    except Exception as e:
        logger.exception("agent执行失败")
        open_id, notify_content = None, None
        report_content = f"分析失败: {e}"
        status = "failed"
    return AgentOutputResult(open_id, decision, notify_content, report_content, status)


def _build_notify_content(metadata: dict):
    git_email = metadata.get("email")
    git_name = metadata.get("name")
    open_id = resolve_open_id(name=git_name, email=git_email)
    if open_id:
        feishu_at_tag = f'<at user_id="{open_id}"></at>'
    elif git_name:
        feishu_at_tag = f"@{git_name}"
    else:
        raise ValueError("open_id not found")

    return open_id, _mention_notification(feishu_at_tag)


def _mention_notification(feishu_at_tag: str) -> str:
    return json.dumps({"text": (f"{feishu_at_tag} 同学，你提交的代码引发了最新的 Jenkins 构建失败，请尽快修复")})

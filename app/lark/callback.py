import asyncio
import logging
import os
from collections import OrderedDict

from app.agents import ddl_notice_agent
from app.agents.devops.v2.session_queue import SessionEvent
from app.config import resolve_codebase
from app.lark import get_lark_client
from app.lark.conversation import bot_id, get_session_queue
from app.lark.users import resolve_commit_open_id, resolve_open_id
from app.model import JenkinsBuildEvent
from app.tools import collect_build_changes

logger = logging.getLogger(__name__)

# Process-local retry state. Keep active/partially sent builds until they finish;
# bound the completed-build history to avoid retaining every build forever.
_running_builds: set[tuple[str, int]] = set()
_pending_build_reports: dict[tuple[str, int], dict[str, str]] = {}
_completed_builds: OrderedDict[tuple[str, int], None] = OrderedDict()
_COMPLETED_BUILD_LIMIT = 1024


async def jenkins_failure_callback(event: JenkinsBuildEvent) -> None:
    notify_chat_id = os.getenv("NOTIFY_CHAT_ID")
    if not notify_chat_id:
        logger.error("NOTIFY_CHAT_ID 未配置，无法发送飞书通知")
        return

    receive_type = "open_id" if notify_chat_id.startswith("ou_") else "chat_id"
    config = event.codebase_confg or resolve_codebase(event.job_name)

    def enqueue() -> None:
        get_session_queue().enqueue(SessionEvent(
            bot=bot_id(), receive_type=receive_type, receive_id=notify_chat_id,
            event_id=f"jenkins:{config.alias}:{config.jenkins_job_name}:{event.build_number}",
            actor="Jenkins", kind="jenkins", content=config.jenkins_job_name,
            alias=config.alias, build_number=event.build_number,
        ))

    await asyncio.to_thread(enqueue)


async def jenkins_start_callback(event: JenkinsBuildEvent) -> None:
    if not event.codebase_confg:
        return

    key = (event.codebase_confg.alias, event.build_number)
    if key in _running_builds or key in _completed_builds:
        return

    # Claim before the first await so concurrent callbacks cannot both start.
    _running_builds.add(key)
    try:
        if key not in _pending_build_reports:
            build_changes = await asyncio.to_thread(
                collect_build_changes, event.codebase_confg, event.build_number
            )
            commits: dict[str, list[str]] = {}
            github_repository = event.codebase_confg.github_repository
            for commit_id, detail in build_changes.commits.items():
                if github_repository:
                    open_id = await asyncio.to_thread(resolve_commit_open_id, github_repository, commit_id)
                else:
                    open_id = await asyncio.to_thread(
                        resolve_open_id, email=detail["email"], name=detail["name"]
                    )
                if open_id:
                    commits.setdefault(open_id, []).append(commit_id)

            reports = (
                await ddl_notice_agent.review_code(event, commits) if commits else {}
            )
            _pending_build_reports[key] = dict(reports)

        pending = _pending_build_reports[key]
        for open_id, report in list(pending.items()):
            await ddl_notice_agent.send_ddl_notice({open_id: report})
            del pending[open_id]

        _completed_builds[key] = None
        _pending_build_reports.pop(key)
        while len(_completed_builds) > _COMPLETED_BUILD_LIMIT:
            _completed_builds.popitem(last=False)
    finally:
        _running_builds.discard(key)

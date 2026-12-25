import logging
import os
import secrets
from contextlib import asynccontextmanager

import lark_oapi
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from app.config import get_config
from app.lark.callback import jenkins_failure_callback, jenkins_start_callback
from app.model import JenkinsBuildEvent, WebhookPayload
from app.tools.jenkins import resolve_job_name


@asynccontextmanager
async def lifespan(_: FastAPI):
    config = get_config()
    if not config.lark.notify_chat_id:
        lark_oapi.logger.warning("lark.notify_chat_id 未配置，Jenkins webhook 将无法发送飞书通知")
    yield


app = FastAPI(title="Lark Agent Bot Webhook", lifespan=lifespan)
logger = logging.getLogger(__name__)


def verify_webhook_token(request: Request) -> None:
    expected = os.getenv("WEBHOOK_TOKEN")
    if expected and not secrets.compare_digest(request.headers.get("X-Webhook-Token", ""), expected):
        raise HTTPException(status_code=401, detail="Invalid webhook token")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


def _configured_build_event(payload: WebhookPayload) -> JenkinsBuildEvent:
    config = get_config()
    try:
        job_name = resolve_job_name(config, payload.job_name)
        job = config.jenkins_job[job_name]
        if job.env not in config.jenkins:
            raise ValueError(f"Jenkins Job {job_name!r} 引用了不存在的账号: {job.env}")
        codebase = config.codebase[job.codebase]
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JenkinsBuildEvent(
        **payload.model_dump(exclude={"job_name"}), job_name=job_name, codebase_confg=codebase,
    )


@app.post("/webhook/jenkins/build_fail")
async def jenkins_build_fail_webhook(
    background_tasks: BackgroundTasks,
    payload: WebhookPayload,
    request: Request,
) -> JSONResponse:
    verify_webhook_token(request)
    logger.info(
        "收到 Jenkins webhook: job=%s build=#%s phase=%s",
        payload.job_name,
        payload.build_number,
        payload.phase,
    )

    event = _configured_build_event(payload)
    background_tasks.add_task(jenkins_failure_callback, event)
    return JSONResponse(
        {
            "accepted": True,
            "analyzing": True,
            "job_name": payload.job_name,
            "build_number": event.build_number,
        }
    )


@app.post("/webhook/jenkins/build_start")
async def jenkins_build_start_webhook(
    background_tasks: BackgroundTasks,
    payload: WebhookPayload,
    request: Request,
) -> JSONResponse:
    verify_webhook_token(request)
    logger.info(
        "收到 Jenkins webhook: job=%s build=#%s phase=%s",
        payload.job_name,
        payload.build_number,
        payload.phase,
    )

    event = _configured_build_event(payload)

    analyzing = event.phase == "CHECKOUT_COMPLETED"
    if analyzing:
        background_tasks.add_task(jenkins_start_callback, event)
    return JSONResponse(
        {
            "accepted": True,
            "analyzing": analyzing,
            "job_name": payload.job_name,
            "build_number": payload.build_number,
        },
        status_code=202,
    )


def run_webhook_server() -> None:
    import uvicorn

    load_dotenv()
    uvicorn.run(
        "app.webhook.app:app",
        host=os.getenv("WEBHOOK_HOST", "0.0.0.0"),
        port=int(os.getenv("WEBHOOK_PORT", "8000")),
        log_level=os.getenv("WEBHOOK_LOG_LEVEL", "info"),
    )

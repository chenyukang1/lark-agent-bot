from typing import Literal

from pydantic import BaseModel, Field


class DevopsRouterDecision(BaseModel):
    """Label of a finished turn, used for Feishu card styling and notifications."""

    intent: Literal["general_qa", "code_qa", "troubleshoot", "package"] = Field(
        description="本轮结果是日常问答、代码问答、构建排查还是打包"
    )
    alias: str | None = Field(
        default=None,
        description="本轮涉及的项目别名；仅用于展示与卡片操作",
    )

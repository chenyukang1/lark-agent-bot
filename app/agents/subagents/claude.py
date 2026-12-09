import asyncio
import logging
import os
import sys
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    ThinkingBlock,
    ToolUseBlock,
    query,
)
from dotenv import load_dotenv

_REPO_ROOT = Path(__file__).resolve().parents[3]
if __name__ == "__main__" and not __package__:
    # Running by file path puts the script directory, rather than the repo, on sys.path.
    sys.path.insert(0, str(_REPO_ROOT))

from app.agents.subagents import BaseSubAgent

logger = logging.getLogger(__name__)


# Claude Code sdk agent
class ClaudeCodeAgent(BaseSubAgent):
    def __init__(self):
        if os.getenv("ANTHROPIC_AUTH_TOKEN") is None:
            raise ValueError("ANTHROPIC_AUTH_TOKEN is not set")

    async def run(self, work_dir: str, prompt: str, system_prompt: str) -> str | None:
        options = ClaudeAgentOptions(
            cwd=work_dir,
            allowed_tools=["Read", "Glob", "Grep", "Bash"],  # Auto-approve these tools
            permission_mode="dontAsk",
            system_prompt=system_prompt,
        )

        # Agentic loop: streams messages as Claude works
        async for message in query(
            prompt=prompt,
            options=options,
        ):
            if hasattr(message, "result") and message.result:
                logger.debug(f"Claude result: {message.result}")
                return message.result

            # Print human-readable output
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, ThinkingBlock):
                        logger.info(f"Claude reasoning: {block.thinking}")
                    elif isinstance(block, ToolUseBlock):
                        logger.info(f"Claude tool being called: {block.name}")
            elif isinstance(message, ResultMessage):
                logger.debug(f"Done: {message.subtype}")  # Final result

    async def run_with_image(self, work_dir: str, prompt: str, image_base64: str) -> str | None:

        options = ClaudeAgentOptions(
            model="qwen-vl-max",
        )

        async def prompt_with_image():
            yield {
                "type": "user",
                "messages": {
                    "role": "user",
                    "content": [
                        {"text": prompt},
                        {
                            "image": f"data:image/png;base64,{image_base64}",
                        },
                    ],
                },
            }

        # Agentic loop: streams messages as Claude works
        async for message in query(
            prompt=prompt_with_image(),
            options=options,
        ):
            if hasattr(message, "result") and message.result:
                logger.info(f"Claude result: {message.result}")
                return message.result

            # Print human-readable output
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, ThinkingBlock):
                        logger.info(f"Claude reasoning: {block.thinking}")
                    elif isinstance(block, ToolUseBlock):
                        logger.info(f"Claude tool being called: {block.name}")
            elif isinstance(message, ResultMessage):
                logger.info(f"Done: {message.subtype}")  # Final result


async def main() -> None:
    load_dotenv(_REPO_ROOT / ".env")

    options = ClaudeAgentOptions(
        cwd=_REPO_ROOT,
        tools=["Read", "Glob", "Grep", "Skill"],
        allowed_tools=["Read", "Glob", "Grep"],
        permission_mode="dontAsk",
        setting_sources=["project"],
        skills="all",
        system_prompt="你是一个运维架构师",
    )

    result = None
    async for message in query(
        prompt="读取 pyproject.toml，概述当前项目的直接依赖。",
        options=options,
    ):
        if isinstance(message, ResultMessage):
            result = message

    if result is None:
        raise SystemExit("Claude 没有返回结果")
    if result.is_error or result.subtype != "success":
        raise SystemExit(result.result or f"Claude 查询失败: {result.subtype}")
    if not result.result:
        raise SystemExit("Claude 返回了空结果")
    print(result.result)


if __name__ == "__main__":
    asyncio.run(main())

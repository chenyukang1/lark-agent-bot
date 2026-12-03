"""Read commit authors from GitHub's public REST API."""

import json
import logging
import os
import re
from contextlib import closing
from http.client import HTTPException, HTTPSConnection

logger = logging.getLogger(__name__)


def get_commit_author_id(repository: str, commit_sha: str) -> int | None:
    """Return the linked GitHub author's account ID for an exact commit."""
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("github_repository must be owner/repo")
    if not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", commit_sha):
        return None

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "lark-agent-bot",
    }
    token = os.getenv("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        with closing(HTTPSConnection("api.github.com", timeout=5)) as connection:
            connection.request("GET", f"/repos/{repository}/commits/{commit_sha}", headers=headers)
            response = connection.getresponse()
            if response.status != 200:
                logger.warning("GitHub 提交作者查询失败: repo=%s status=%s", repository, response.status)
                return None
            payload = json.load(response)
    except (OSError, HTTPException, ValueError):
        logger.warning("GitHub 提交作者查询失败: repo=%s", repository)
        return None

    author = payload.get("author") if isinstance(payload, dict) else None
    author_id = author.get("id") if isinstance(author, dict) else None
    return author_id if type(author_id) is int and author_id > 0 else None

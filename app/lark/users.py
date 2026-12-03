import json
import logging
import os
from pathlib import Path

from app.config import get_config
from app.tools.github import get_commit_author_id

from . import get_lark_client

_mapping: dict[str, str] | None = None

logger = logging.getLogger(__name__)


def load_user_mapping() -> dict[str, str]:
    global _mapping

    path = _mapping_path()
    if not path.is_file():
        logger.error("用户映射文件不存在: %s", path)
        raise ValueError("用户映射文件不存在")

    with path.open(encoding="utf-8") as file:
        data = json.load(file)

    if not isinstance(data, dict):
        raise TypeError(f"用户映射文件格式错误，根节点必须是对象: {path}")

    _mapping = {
        key.strip().lower(): user_id.strip()
        for key, user_id in data.items()
        if isinstance(user_id, str) and key.strip() and user_id.strip()
    }
    if not _mapping:
        logger.error("用户映射为空")
        raise ValueError("用户映射为空")

    logger.info("已加载 %d 条用户映射: %s", len(_mapping), path)
    return _mapping


def resolve_open_id(*, email: str | None, name: str | None = None) -> str:
    if not name and not email:
        return ""

    assert _mapping is not None

    open_id = _mapping.get(email.lower(), "") if email else ""

    if open_id:
        return open_id

    notify_department_id = get_config()["notify_department_id"]
    if not notify_department_id or not name:
        return ""

    users = get_lark_client().find_users_by_department(notify_department_id)
    return users.get(name.lower(), "")


def resolve_commit_open_id(repository: str, commit_sha: str) -> str:
    """Resolve an exact GitHub commit to Feishu without looking up any email."""
    if not _mapping:
        return ""
    author_id = get_commit_author_id(repository, commit_sha)
    feishu_id = _mapping.get(str(author_id), "") if author_id is not None else ""
    if not feishu_id or feishu_id.startswith("ou_"):
        return feishu_id
    return get_lark_client().get_open_id_by_user_id(feishu_id)


def _mapping_path() -> Path:
    custom = os.getenv("USER_MAPPING_PATH")
    if custom:
        return Path(custom)

    return Path(__file__).resolve().parents[2] / "user_mapping.json"

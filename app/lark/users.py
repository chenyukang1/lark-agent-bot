from app.config import get_config
from app.tools.github import get_commit_author_id

from . import get_lark_client


def resolve_open_id(*, email: str | None, name: str | None = None) -> str:
    if not name and not email:
        return ""

    config = get_config()
    mapping = {str(key).strip().lower(): value.strip() for key, value in config.lark.user.items() if value.strip()}
    open_id = mapping.get(email.lower(), "") if email else ""

    if open_id:
        return open_id

    notify_department_id = config.lark.notify_department_id
    if not notify_department_id or not name:
        return ""

    users = get_lark_client().find_users_by_department(notify_department_id)
    return users.get(name.lower(), "")


def resolve_commit_open_id(repository: str, commit_sha: str) -> str:
    """Resolve an exact GitHub commit to Feishu without looking up any email."""
    mapping = {str(key).strip(): value.strip() for key, value in get_config().lark.user.items() if value.strip()}
    if not mapping:
        return ""
    author_id = get_commit_author_id(repository, commit_sha)
    feishu_id = mapping.get(str(author_id), "") if author_id is not None else ""
    if not feishu_id or feishu_id.startswith("ou_"):
        return feishu_id
    return get_lark_client().get_open_id_by_user_id(feishu_id)

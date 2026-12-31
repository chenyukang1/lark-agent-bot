from app.config import get_config
from app.tools.github import get_commit_author_id

from . import get_lark_client


def resolve_open_id(repository: str, commit_sha: str) -> str:
    """Resolve an exact GitHub commit to Feishu open id."""
    if not repository:
        return ""
    mapping = {str(key).strip(): value.strip() for key, value in get_config().lark.user.items() if value.strip()}
    if not mapping:
        return ""
    author_id = get_commit_author_id(repository, commit_sha)
    feishu_id = mapping.get(str(author_id), "") if author_id is not None else ""
    if not feishu_id or feishu_id.startswith("ou_"):
        return feishu_id
    return get_lark_client().get_open_id_by_user_id(feishu_id)

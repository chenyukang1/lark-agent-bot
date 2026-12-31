import logging
import os

from github import Auth, Github, GithubException

from app.config import get_config

from . import get_lark_client

logger = logging.getLogger(__name__)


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


def get_commit_author_id(repository: str, commit_sha: str) -> int | None:
    token = os.getenv("GITHUB_TOKEN")
    auth = Auth.Token(token) if token else None

    try:
        with Github(auth=auth, timeout=5) as client:
            repo = client.get_repo(repository, lazy=True)
            commit = repo.get_commit(commit_sha)
            return commit.author.id if commit.author else None
    except GithubException:
        logger.error("GitHub 提交作者查询失败: repo=%s", repository)
        return None

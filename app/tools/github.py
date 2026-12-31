"""Read-only GitHub queries. Materialize lazy PyGithub objects inside the client context."""

import logging
import os
from contextlib import contextmanager
from itertools import islice

from github import Auth, Github, GithubException, GithubRetry
from github.Repository import Repository

logger = logging.getLogger(__name__)


@contextmanager
def open_repository(name: str):
    token = os.getenv("GITHUB_TOKEN")
    auth = Auth.Token(token) if token else None
    retry = GithubRetry(total=1, max_rate_limit_wait=5)
    with Github(auth=auth, timeout=5, lazy=True, per_page=20, retry=retry) as client:
        yield client.get_repo(name)


def get_commit_author_id(repository: str, commit_sha: str) -> int | None:
    try:
        with open_repository(repository) as repo:
            author = repo.get_commit(commit_sha).author
            return author.id if author else None
    except (GithubException, OSError):
        logger.error("GitHub 提交作者查询失败: repo=%s", repository)
        return None


def list_branches(repo: Repository, page: int = 1) -> dict:
    """列出 GitHub 分支及其最新 SHA，每页 20 条，页码从 1 开始。"""
    branches = repo.get_branches().get_page(page - 1)
    return {"page": page, "branches": [{"name": b.name, "sha": b.commit.sha} for b in branches]}


def _commit_summary(commit) -> dict:
    author = commit.author
    return {
        "sha": commit.sha,
        "title": commit.commit.message.partition("\n")[0][:300],
        "author": author.login if author else None,
        "author_id": author.id if author else None,
        "url": commit.html_url,
    }


def list_commits(repo: Repository, ref: str = "", path: str = "", page: int = 1) -> dict:
    """查询 GitHub 提交历史，可指定分支或 SHA（ref）及文件路径（path）。默认分支，每页 20 条。"""
    filters = {}
    if ref:
        filters["sha"] = ref
    if path:
        filters["path"] = path
    commits = repo.get_commits(**filters).get_page(page - 1)
    return {"page": page, "commits": [_commit_summary(c) for c in commits]}


def _file_summary(files) -> dict:
    items = list(islice(files, 51))
    return {
        "files": [
            {"path": f.filename, "status": f.status, "additions": f.additions, "deletions": f.deletions}
            for f in items[:50]
        ],
        "truncated": len(items) > 50,
    }


def get_commit(repo: Repository, sha: str) -> dict:
    """按完整 SHA 查询 GitHub 作者、链接和文件变更统计。构建排障时省略 alias。"""
    commit = repo.get_commit(sha)
    return {**_commit_summary(commit), **_file_summary(commit.files)}


def _pull_summary(pr) -> dict:
    return {
        "number": pr.number, "title": pr.title, "url": pr.html_url,
        "author": pr.user.login if pr.user else None,
        "state": "merged" if pr.merged_at else pr.state,
        "head": pr.head.ref, "base": pr.base.ref, "sha": pr.head.sha,
    }


def list_pull_requests(repo: Repository, state: str = "open", base: str = "", page: int = 1) -> dict:
    """按更新时间倒序列出 GitHub PR，可按目标分支 base 和状态筛选，默认 open，每页 20 条。"""
    filters = {"base": base} if base else {}
    pulls = repo.get_pulls(state=state, sort="updated", direction="desc", **filters)
    return {"page": page, "pull_requests": [_pull_summary(pr) for pr in pulls.get_page(page - 1)]}


def get_pull_request(repo: Repository, number: int) -> dict:
    """按编号查询 GitHub PR 的作者、分支、合并状态和文件变更统计。"""
    pr = repo.get_pull(number)
    return {**_pull_summary(pr), **_file_summary(pr.get_files())}

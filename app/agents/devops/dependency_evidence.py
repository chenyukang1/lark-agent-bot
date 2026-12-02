"""Bounded recent-commit evidence from repositories a failing build depends on.

The dependency index only records that one repository calls another. To let a
build analysis attribute a failure to a provider repository, it also needs that
provider's recent commits and authors. Everything returned here is a candidate
for correlation with the Jenkins error log, never proof of causation.
"""

import logging
from collections.abc import Mapping, Sequence

from app.agents.devops.dependency_index import DependencyRelation
from app.config import CodebaseConfig
from app.tools.git import GitRepository

logger = logging.getLogger(__name__)

_RECORD_SEPARATOR = "\x1e"
_FIELD_SEPARATOR = "\x00"
# git expands %x00/%x1e inside --format; raw NUL bytes cannot be passed in argv.
_LOG_FORMAT = "--format=%x1e%H%x00%an%x00%ae%x00%aI"
_MAX_FILES_PER_COMMIT = 20
_MAX_DIFF_CHARS = 1500
_DEFAULT_COMMIT_LIMIT = 20


def collect_provider_evidence(
    consumer_alias: str,
    relations: Sequence[DependencyRelation],
    configs: Mapping[str, CodebaseConfig],
    *,
    limit: int = _DEFAULT_COMMIT_LIMIT,
    timeout: float = 60,
) -> list[dict]:
    """Return recent commits of direct providers consumed by ``consumer_alias``.

    Incoming relations are ignored: only repositories this build calls can
    explain its failure. A provider that cannot be read is reported as
    unavailable instead of aborting the whole analysis.
    """
    if not consumer_alias or limit < 1:
        return []

    interfaces_by_provider: dict[str, set[str]] = {}
    for relation in relations:
        if relation.consumer_alias != consumer_alias:
            continue
        interfaces_by_provider.setdefault(relation.provider_alias, set()).add(
            relation.interface_name
        )

    evidence: list[dict] = []
    for provider_alias in sorted(interfaces_by_provider):
        config = configs.get(provider_alias)
        if config is None:
            continue
        item: dict = {
            "provider_alias": provider_alias,
            "provider_description": config.semantics_hit_rule,
            "branch": config.git_branch,
            "interfaces": sorted(interfaces_by_provider[provider_alias]),
            "available": False,
            "commits": [],
        }
        try:
            repo = GitRepository(config.project_path, timeout=timeout, check=False)
            if repo.run(["fetch", "origin"]).returncode:
                logger.info("依赖仓库 fetch 失败，使用本地引用: provider=%s", provider_alias)
            revision = _resolve_revision(repo, config.git_branch)
            if revision is None:
                logger.warning("依赖仓库缺少可读取的分支: provider=%s", provider_alias)
            else:
                item["commits"] = _read_commits(repo, revision, limit)
                item["available"] = True
        except Exception:
            logger.warning("读取依赖仓库提交失败: provider=%s", provider_alias, exc_info=True)
        evidence.append(item)
    return evidence


def _resolve_revision(repo: GitRepository, branch: str) -> str | None:
    candidates = [f"origin/{branch}", branch, "HEAD"] if branch else ["HEAD"]
    for candidate in candidates:
        if repo.run(["rev-parse", "--verify", "--quiet", candidate]).returncode == 0:
            return candidate
    return None


def _read_commits(repo: GitRepository, revision: str, limit: int) -> list[dict]:
    result = repo.run(
        [
            "log",
            f"-n{limit}",
            _LOG_FORMAT,
            "--name-only",
            revision,
            "--",
        ]
    )
    if result.returncode:
        logger.warning("git log 读取失败: revision=%s", revision)
        return []
    commits = _parse_commits(result.stdout)
    for commit in commits:
        patch = repo.run(
            ["show", "--format=", "--unified=2", commit["commit"], "--"]
        ).stdout
        commit["diff"] = patch[:_MAX_DIFF_CHARS]
        commit["diff_truncated"] = len(patch) > _MAX_DIFF_CHARS
    return commits


def _parse_commits(raw: str) -> list[dict]:
    commits: list[dict] = []
    for chunk in raw.split(_RECORD_SEPARATOR):
        lines = [line for line in chunk.splitlines() if line.strip()]
        if not lines:
            continue
        fields = lines[0].split(_FIELD_SEPARATOR)
        if len(fields) != 4:
            continue
        commit_id, name, email, committed_at = fields
        files = lines[1 : _MAX_FILES_PER_COMMIT + 1]
        commits.append(
            {
                "commit": commit_id,
                "author": name,
                "email": email,
                "committed_at": committed_at,
                "files": files,
                "files_truncated": len(lines) - 1 > _MAX_FILES_PER_COMMIT,
            }
        )
    return commits

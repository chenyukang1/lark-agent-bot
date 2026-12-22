"""Jenkins and repository tools registered for a Claude turn."""

import asyncio
import json
import logging
import re
from functools import partial

from claude_agent_sdk import tool

from app.agents.devops.v2.specialists.codebase import build_analysis_prompt
from app.agents.devops.v2.store import SessionStore
from app.config import get_codebase_configs, get_config
from app.tools import JENKINS_CLIENT_POOL
from app.tools.git import GitRepository

logger = logging.getLogger(__name__)
_PACKAGE_COMMAND = re.compile(r"\s*/(?:build|rebuild|打包)\s+(\S+)\s*", re.IGNORECASE)


def package_result(store: SessionStore, turn_id: int) -> str | None:
    result = store.action_result(turn_id)
    if result == "submitting":
        return "无法确认打包请求是否已提交，请先在 Jenkins 核对队列。"
    return result


def _package_response(result: str) -> dict:
    return {"content": [{"type": "text", "text": result}], "isError": not result.startswith("已触发")}


async def _trigger_jenkins_build(
    args: dict,
    *,
    source: str,
    text: str,
    store: SessionStore | None,
    turn_id: int | None,
) -> dict:
    match = _PACKAGE_COMMAND.fullmatch(text) if source == "text" else None
    if not match or store is None or turn_id is None:
        return _package_response("请在当前飞书消息中发送 /build <项目别名>。")

    name = match[1]
    configs = get_codebase_configs()
    matches = (
        [name] if name in configs else [alias for alias, config in configs.items() if name == config.jenkins_job_name]
    )
    if len(matches) != 1:
        return _package_response(f"无法唯一识别项目 {name}，请使用项目别名。")
    alias = matches[0]
    if args.get("alias") not in (name, alias):
        return _package_response("工具目标与当前打包命令指定的项目不一致。")

    # Reserve this turn before calling Jenkins so retries cannot submit it again.
    if not store.reserve_action(turn_id):
        return _package_response(package_result(store, turn_id) or "无法取得本轮打包结果。")
    client = await asyncio.to_thread(JENKINS_CLIENT_POOL.get_jenkins_client, alias)
    result = await asyncio.to_thread(client.trigger_jenkins_build)
    store.action(turn_id, result)
    return _package_response(result)


def create_evidence_tools(
    bound: dict,
    *,
    source: str,
    text: str,
    store: SessionStore | None = None,
    turn_id: int | None = None,
):
    repository = tool(
        "repository",
        "Read configured Git repositories. op: projects, list, search (value is literal text), "
        "read (value is file path), or diff. Use a full changeSet SHA for a bound Jenkins build.",
        {"op": str, "alias": str, "revision": str, "value": str},
    )(partial(_repository, bound=bound))
    jenkins = tool(
        "jenkins",
        "Read Jenkins evidence. op: jobs (visible Jenkins jobs, optional project alias and offset); "
        "projects (configured aliases and jobs); "
        "latest_failure (bind this alias's latest failed build); build (number); "
        "log (console error excerpt for number or the bound build).",
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["jobs", "projects", "latest_failure", "build", "log"]},
                "alias": {"type": "string"},
                "number": {"type": "integer", "minimum": 1},
                "offset": {"type": "integer", "minimum": 0},
            },
            "required": ["op"],
        },
    )(partial(_jenkins, bound=bound))
    build = tool(
        "trigger_jenkins_build",
        "Submit an explicit /build, /rebuild or /打包 command in the current message. "
        "Pass the project alias or Job name from that command.",
        {"alias": str},
    )(partial(_trigger_jenkins_build, source=source, text=text, store=store, turn_id=turn_id))
    return [repository, jenkins, build]


async def _repository(args: dict, *, bound: dict) -> dict:
    try:
        result = await asyncio.to_thread(_read_repository, args, bound["build"])
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        result = f"无法读取代码证据（{type(exc).__name__}）。"
    except Exception:
        result = "Git 无法读取该版本或文件。"
    return {"content": [{"type": "text", "text": result}]}


async def _jenkins(args: dict, *, bound: dict) -> dict:
    try:
        result = await asyncio.to_thread(_read_jenkins, args, bound)
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        result = f"无法读取 Jenkins 证据（{type(exc).__name__}）。"
    except Exception:
        result = "Jenkins 无法读取该构建或日志。"
    return {"content": [{"type": "text", "text": result}]}


_FULL_SHA = re.compile(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}")
_SENSITIVE = re.compile(
    r"(?:^|/)(?:\.env[^/]*|\.ssh|\.aws|credentials[^/]*|id_rsa|[^/]+\.(?:pem|key))(?=/|$)", re.IGNORECASE
)
_PUBLIC_PATHS = (
    ":(exclude,glob)**/.env*",
    ":(exclude,glob)**/.ssh/**",
    ":(exclude,glob)**/.aws/**",
    ":(exclude,glob)**/credentials*",
    ":(exclude,glob)**/id_rsa",
    ":(exclude,glob)**/*.pem",
    ":(exclude,glob)**/*.key",
)


_MAX_LOG_CHARS = 8000


def _read_jenkins(args: dict, bound: dict) -> str:
    configs = get_codebase_configs()
    op = args["op"]
    if op == "jobs":
        return _list_jenkins_jobs(args.get("alias"), configs, args.get("offset", 0))
    if op == "projects":
        return json.dumps(
            [
                {
                    "alias": alias,
                    "job": config.jenkins_job_name,
                    "branch": config.git_branch,
                }
                for alias, config in configs.items()
            ],
            ensure_ascii=False,
        )
    build = bound.get("build") or {}
    alias = args.get("alias") or build.get("alias")
    config = configs.get(alias)
    if config is None:
        raise ValueError("unknown project alias")
    number = args.get("number")
    if number is None and alias == build.get("alias"):
        number = build.get("number")
    if bound["pinned"] and (
        op == "latest_failure"
        or alias != build["alias"]
        or config.jenkins_job_name != build["job"]
        or number != build["number"]
    ):
        return "本轮已绑定构建，只能读取该项目和构建号。"
    if op != "latest_failure" and (type(number) is not int or number < 1):
        raise ValueError("expected a positive build number")
    client = JENKINS_CLIENT_POOL.get_jenkins_client(alias)

    if op in ("latest_failure", "build"):
        if op == "latest_failure":
            job_info = client.get_job_info()
            failed = job_info.get("lastFailedBuild")
            if not failed:
                return f"{config.jenkins_job_name} 当前没有失败构建记录。"
            number = failed["number"]
        report = client.get_failed_build_metadata(number)
        if isinstance(report, str):
            return report
        commits = [item["id"].lower() for item in report.get("commits", []) if _FULL_SHA.fullmatch(item["id"])]
        if commits:
            try:
                GitRepository(config.project_path, timeout=30).fetch()
            except Exception:
                logger.warning("无法更新 V2 排查仓库: alias=%s", alias)
        bound["build"] = {
            "alias": alias,
            "job": config.jenkins_job_name,
            "number": report["build_number"],
            "commits": commits,
        }
        bound["report"] = report
        return json.dumps(
            {
                **report,
                "report_instructions": build_analysis_prompt(report, logs_via_tool=True),
            },
            ensure_ascii=False,
        )

    if op == "log":
        log = client.get_build_console_output(number)
        excerpt = client.extract_jenkins_build_errors(log)
        return excerpt[:_MAX_LOG_CHARS]

    raise ValueError("unknown operation")


def _list_jenkins_jobs(alias: str | None, configs: dict, offset: int) -> str:
    accounts = {}
    for name, config in configs.items():
        if alias and name != alias:
            continue
        key = (config.jenkins_url.rstrip("/"), config.jenkins_user, config.jenkins_token)
        accounts.setdefault(key, []).append(name)
    if alias and not accounts:
        raise ValueError("unknown project alias")

    results = []
    for names in accounts.values():
        try:
            jobs = JENKINS_CLIENT_POOL.get_jenkins_client(names[0]).get_job_names()
        except Exception:
            results.append({"aliases": names, "error": "无法读取此账号的 Job 列表。"})
            continue
        page = jobs[offset : offset + 100]
        next_offset = offset + len(page)
        results.append(
            {
                "aliases": names,
                "jobs": page,
                "total": len(jobs),
                "next_offset": next_offset if next_offset < len(jobs) else None,
            }
        )
    return json.dumps(results, ensure_ascii=False)


def _read_repository(args: dict, build: dict | None) -> str:
    configs = get_config()["codebase_configs"]
    op = args["op"]
    alias = args.get("alias") or (build or {}).get("alias")
    if op == "projects":
        return json.dumps([build["alias"]] if build else list(configs), ensure_ascii=False)
    if build and alias != build["alias"]:
        raise ValueError("project differs from bound build")
    config = configs[alias]
    repo = GitRepository(config.project_path)
    revision = args.get("revision", "")
    if build:
        if revision.lower() not in build.get("commits", []):
            raise ValueError("revision is not in the build changeSet")
    elif not revision:
        revision = f"refs/heads/{config.git_branch}"
    elif not _FULL_SHA.fullmatch(revision):
        raise ValueError("expected a full commit SHA")
    sha = repo.output("rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").strip()
    value = args.get("value", "")
    if op == "read":
        if (
            not value
            or value.startswith("/")
            or any(p in {".", ".."} for p in value.split("/"))
            or _SENSITIVE.search(value)
        ):
            raise ValueError("invalid path")
        blob = f"{sha}:{value}"
        if repo.output("cat-file", "-t", blob).strip() != "blob" or int(repo.output("cat-file", "-s", blob)) > 256_000:
            raise ValueError("not a small blob")
        output = "\n".join(
            f"{i}: {line}" for i, line in enumerate(repo.output("cat-file", "blob", blob).splitlines(), 1)
        )
    elif op == "list":
        output = "\n".join(
            p for p in repo.output("ls-tree", "-r", "--name-only", sha).splitlines() if not _SENSITIVE.search(p)
        )
    elif op == "search" and 0 < len(value) <= 200:
        search = GitRepository(config.project_path, check=False).run(
            ["grep", "--no-textconv", "-I", "-n", "-F", "-m", "5", "-e", value, sha, "--", *_PUBLIC_PATHS],
        )
        if search.returncode not in (0, 1):
            raise ValueError("search failed")
        output = search.stdout
    elif op == "diff":
        output = repo.output("show", "-m", "--no-ext-diff", "--no-textconv", sha, "--", *_PUBLIC_PATHS)
    else:
        raise ValueError("unknown operation")
    return f"{alias}@{sha}\n{output[:16000]}"

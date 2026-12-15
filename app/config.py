import json
import os
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

_DEFAULT_PATH = Path(__file__).resolve().parent.parent / "codebase_configs.json"


class JenkinsCredentials(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    jenkins_url: str = Field(description="Jenkins URL")
    jenkins_user: str = Field(description="Jenkins Username")
    jenkins_token: str = Field(description="Jenkins Token")


class CodebaseConfig(JenkinsCredentials):
    alias: str = Field(description="别名")
    jenkins_job_name: str = Field(description="Jenkins Job 名称")
    jenkins_env: str | None = None
    project_path: str = Field(description="本地 Git 项目路径")
    git_branch: str = Field(description="Git 分支名称")
    semantics_hit_rule: str = Field(description="语义命中规则，用于判断用户输入是否命中该配置")
    github_repository: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$",
        description="用于按提交 SHA 查作者的 GitHub 仓库（owner/repo）",
    )


def _config_path() -> Path:
    path = os.getenv("CODEBASE_CONFIGS_PATH", _DEFAULT_PATH)
    return Path(path)


def _load_jenkins_environments(codebase_path: Path) -> dict[str, JenkinsCredentials]:
    path = Path(os.getenv("JENKINS_CONFIG_PATH", codebase_path.with_name("jenkins.config")))
    if not path.is_file():
        raise ValueError(f"Jenkins 配置文件不存在: {path}")
    with path.open(encoding="utf-8") as file:
        data = json.load(file)
    try:
        return TypeAdapter(dict[str, JenkinsCredentials]).validate_python(data)
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, error["loc"])) for error in exc.errors(include_input=False))
        raise ValueError(f"Jenkins 配置字段无效: {fields} ({path})") from None


def load_codebase_configs() -> dict[str, CodebaseConfig]:
    path = _config_path()
    if not path.is_file():
        raise ValueError(f"Codebase 配置文件不存在: {path}")

    with path.open(encoding="utf-8") as file:
        data = json.load(file)

    if not isinstance(data, list):
        raise TypeError(f"Codebase 配置文件格式错误，根节点必须是数组: {path}")

    environments = None
    resolved = []
    for item in data:
        if not isinstance(item, dict) or "jenkins_env" not in item:
            resolved.append(item)
            continue
        alias = item.get("alias")
        env = item["jenkins_env"]
        if not isinstance(env, str) or not env.strip():
            raise ValueError(f"项目 {alias!r} 需要有效的 jenkins_env")
        if JenkinsCredentials.model_fields.keys() & item.keys():
            raise ValueError(f"项目 {alias!r} 同时设置了 jenkins_env 和内联 Jenkins 账户配置")
        if environments is None:
            environments = _load_jenkins_environments(path)
        if env not in environments:
            raise ValueError(f"项目 {alias!r} 引用了不存在的 Jenkins 环境 {env!r}")
        resolved.append({**item, **environments[env].model_dump()})
    try:
        configs = TypeAdapter(list[CodebaseConfig]).validate_python(resolved)
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, error["loc"])) for error in exc.errors(include_input=False))
        raise ValueError(f"Codebase 配置字段无效: {fields} ({path})") from None
    result = {config.alias: config for config in configs}

    if len(result) != len(configs):
        raise ValueError(f"Codebase 配置中存在重复 alias: {path}")

    return result


@lru_cache(maxsize=1)
def get_config() -> dict:
    """Load settings once, on application startup or first explicit use."""
    load_dotenv()
    return {
        "codebase_configs": load_codebase_configs(),
        "dashscope_api_key": os.getenv("DASHSCOPE_API_KEY"),
        "dashscope_api_host": os.getenv("DASHSCOPE_API_HOST"),
        "notify_department_id": os.getenv("NOTIFY_DEPARTMENT_ID"),
        "sub_agent": os.getenv("SUB_AGENT"),
    }


def get_codebase_configs() -> dict[str, CodebaseConfig]:
    return get_config()["codebase_configs"]


def resolve_codebase(job_name: str) -> CodebaseConfig:
    configs = get_config()["codebase_configs"]
    if job_name in configs:
        return configs[job_name]
    matches = [c for c in configs.values() if c.jenkins_job_name == job_name]
    if len(matches) != 1:
        raise ValueError(f"Jenkins Job 配置不存在或不唯一: {job_name}")
    return matches[0]

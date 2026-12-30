import logging
import os
import re
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

_DEFAULT_PATH = Path(__file__).resolve().parent.parent / "config.yaml"
_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


logger = logging.getLogger(__name__)


class JenkinsCredentials(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    url: str = Field(description="Jenkins URL")
    user: str = Field(description="Jenkins Username")
    token: str = Field(description="Jenkins Token", repr=False)


class JenkinsJobConfig(BaseModel):
    env: str = Field(description="Jenkins Credential")
    codebase: str = Field(description="Codebase Alias")


class CodebaseConfig(BaseModel):
    git_branch: str = Field(description="Git 分支名称")
    git_repository: str = Field(description="Git 仓库")
    project_path: str = Field(description="本地 Git 项目路径")
    semantics_hit_rule: str = Field(description="语义命中规则，用于判断用户输入是否命中该配置")


class LarkConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    app_id: str | None = None
    app_secret: str | None = Field(default=None, repr=False)
    welcome_card_id: str | None = None
    alert_card_id: str | None = None
    rebuild_card_id: str | None = None
    ddl_notice_card_id: str | None = None
    notify_chat_id: str | None = None
    notify_department_id: str | None = None
    user: dict[str | StrictInt, str] = Field(default_factory=dict)


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sub_agent: str | None = None
    dashscope_api_host: str | None = None
    dashscope_api_key: str | None = Field(default=None, repr=False)
    dashscope_vision_model: str = "qwen-vl-max"


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jenkins: dict[str, JenkinsCredentials]
    jenkins_job: dict[str, JenkinsJobConfig]
    codebase: dict[str, CodebaseConfig]
    lark: LarkConfig = Field(default_factory=LarkConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)


@lru_cache(maxsize=1)
def get_config() -> Config:
    """Load settings once, on application startup or first explicit use."""
    path = Path(os.getenv("CONFIG_PATH") or _DEFAULT_PATH)
    if not path.is_file():
        raise ValueError(f"配置文件不存在: {path}")

    try:
        with path.open(encoding="utf-8") as file:
            data = yaml.safe_load(file)
        config = Config.model_validate(_expand_environment(data))
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark
        location = f":{mark.line + 1}:{mark.column + 1}" if mark else ""
        raise ValueError(f"YAML 配置格式错误: {path}{location}") from None
    except yaml.YAMLError:
        raise ValueError(f"YAML 配置格式错误: {path}") from None
    except RecursionError:
        raise ValueError(f"YAML 配置嵌套过深或包含循环引用: {path}") from None
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, error["loc"])) for error in exc.errors(include_input=False))
        raise ValueError(f"配置字段无效: {fields} ({path})") from None

    return config


def init_config() -> None:
    """Load configuration and validate Jenkins Job references at startup."""
    config = get_config()
    errors = []
    for name, job in config.jenkins_job.items():
        if job.env not in config.jenkins:
            errors.append(f"jenkins_job.{name}.env 引用了不存在的 Jenkins 账号")
        if job.codebase not in config.codebase:
            errors.append(f"jenkins_job.{name}.codebase 引用了不存在的代码库")
    if errors:
        raise ValueError("；".join(errors))


@lru_cache
def get_jenkins_config(env: str) -> JenkinsCredentials:
    return get_config().jenkins[env]


def _expand_environment(value: object, location: tuple[str, ...] = ()) -> object:
    if isinstance(value, dict):
        return {key: _expand_environment(item, (*location, str(key))) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_environment(item, (*location, str(index))) for index, item in enumerate(value)]
    if isinstance(value, str) and (match := _ENV_REFERENCE.fullmatch(value)):
        name = match[1]
        resolved = os.getenv(name)
        if resolved is None:
            raise ValueError(f"配置字段 {'.'.join(location) or '<root>'} 缺少环境变量 {name}")
        return resolved
    return value


def get_semantics_hit_rule_prompt() -> str:
    prompt = ""
    for codebase_config in get_config().codebases:
        prompt += f"如果用户输入 {codebase_config.semantics_hit_rule}，则输出 {codebase_config.alias}\n"
    prompt += "如果用户输入不命中任何语义命中规则，则输出空字符串"
    return prompt


def get_codebase_config(job_name: str) -> CodebaseConfig:
    config = get_config()
    job_configs = config.jenkins_job
    if job_name in job_configs:
        return config.codebase[job_configs[job_name].codebase]
    matches = [c for c in job_configs if c == job_name]
    if len(matches) != 1:
        raise ValueError(f"Jenkins Job 配置不存在或不唯一: {job_name}")
    return config.codebase[job_configs[matches[0]]]

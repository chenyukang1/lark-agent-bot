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


class JenkinsConfig(JenkinsCredentials):
    env: str = Field(min_length=1)


class JenkinsJobConfig(BaseModel):
    name: str = Field(min_length=1)
    env: str = Field(min_length=1)
    project: str = Field(min_length=1)
    git_branch: str = Field(min_length=1)

    @property
    def key(self) -> str:
        return f"{self.env}:{self.name}"


class ProjectConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    path: str = Field(min_length=1)
    semantics_hit_rule: str


class CodebaseConfig(BaseModel):
    alias: str
    project_path: str
    semantics_hit_rule: str
    git_branch: str = "HEAD"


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

    jenkins: list[JenkinsConfig]
    jenkins_job: list[JenkinsJobConfig]
    project: list[ProjectConfig]
    lark: LarkConfig = Field(default_factory=LarkConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)

    @property
    def codebase(self) -> dict[str, CodebaseConfig]:
        return {
            project.name: CodebaseConfig(
                alias=project.name, project_path=project.path, semantics_hit_rule=project.semantics_hit_rule
            )
            for project in self.project
        }

    def account(self, env: str) -> JenkinsConfig:
        for account in self.jenkins:
            if account.env == env:
                return account
        raise ValueError(f"Jenkins 环境不存在: {env}")

    def resolve_job(self, alias: str, build_url: str = "") -> JenkinsJobConfig:
        matches = [job for job in self.jenkins_job if job.key == alias]
        if not matches:
            matches = [job for job in self.jenkins_job if job.name == alias]
        if not matches:
            matches = [job for job in self.jenkins_job if job.project == alias]
        if len(matches) > 1 and build_url:
            matches = [
                job for job in matches
                if build_url.startswith(self.account(job.env).url.rstrip("/") + "/")
            ]
        if len(matches) != 1:
            choices = "、".join(job.key for job in matches)
            hint = f"，请指定其中一个任务：{choices}" if choices else ""
            raise ValueError(f"Jenkins Job 配置不存在或不唯一: {alias}{hint}")
        return matches[0]

    def job_project(self, job: JenkinsJobConfig) -> CodebaseConfig:
        project = self.codebase.get(job.project)
        if project is None:
            raise ValueError(f"Jenkins Job {job.key} 引用了不存在的项目: {job.project}")
        return project.model_copy(update={"git_branch": job.git_branch})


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
    for field, keys in (
        ("jenkins.env", [account.env for account in config.jenkins]),
        ("project.name", [project.name for project in config.project]),
        ("jenkins_job", [job.key for job in config.jenkins_job]),
    ):
        if len(set(keys)) != len(keys):
            errors.append(f"{field} 存在重复配置")
    environments = {account.env for account in config.jenkins}
    projects = config.codebase
    for index, job in enumerate(config.jenkins_job):
        if job.env not in environments:
            errors.append(f"jenkins_job.{index}.env 引用了不存在的 Jenkins 账号")
        if job.project not in projects:
            errors.append(f"jenkins_job.{index}.project 引用了不存在的项目")
    if errors:
        raise ValueError("；".join(errors))


def get_jenkins_config(env: str) -> JenkinsCredentials:
    return get_config().account(env)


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
    config = get_config()
    rules = [
        f"如果用户输入 {project.semantics_hit_rule}，则输出 {project.name}"
        for project in config.project
    ]
    rules.append("对于打包或构建排查，用户明确指定环境和项目或任务时，输出对应的环境:任务名。未指定环境时不要猜测。")
    rules.extend(f"{job.project}，环境 {job.env}，分支 {job.git_branch}：{job.key}" for job in config.jenkins_job)
    rules.append("如果用户输入不命中任何语义命中规则，则输出空字符串")
    return "\n".join(rules)


def get_codebase_config(job_name: str) -> CodebaseConfig:
    config = get_config()
    return config.job_project(config.resolve_job(job_name))

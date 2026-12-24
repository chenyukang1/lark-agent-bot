import os
import re
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictInt, ValidationError

_DEFAULT_PATH = Path(__file__).resolve().parent.parent / "config.yaml"
_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class JenkinsCredentials(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    jenkins_url: str = Field(description="Jenkins URL")
    jenkins_user: str = Field(description="Jenkins Username")
    jenkins_token: str = Field(description="Jenkins Token", repr=False)


class CodebaseProject(BaseModel):
    alias: str = Field(description="别名")
    jenkins_job_name: str = Field(description="Jenkins Job 名称")
    project_path: str = Field(description="本地 Git 项目路径")
    git_branch: str = Field(description="Git 分支名称")
    semantics_hit_rule: str = Field(description="语义命中规则，用于判断用户输入是否命中该配置")
    github_repository: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$",
        description="用于按提交 SHA 查作者的 GitHub 仓库（owner/repo）",
    )


class CodebaseConfig(CodebaseProject, JenkinsCredentials):
    jenkins_env: str | None = None


class _CodebaseEntry(CodebaseProject):
    model_config = ConfigDict(extra="forbid")

    jenkins_env: str = Field(min_length=1)


class _JenkinsConnection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jenkins_url: str = Field(min_length=1)
    jenkins_user: str = Field(min_length=1)
    jenkins_token: SecretStr | None = None
    jenkins_token_env: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$", repr=False)


class _LarkConfig(BaseModel):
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


class _AgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sub_agent: str | None = None
    dashscope_api_host: str | None = None
    dashscope_api_key: str | None = Field(default=None, repr=False)
    dashscope_vision_model: str = "qwen-vl-max"


class _ConfigFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jenkins: dict[str, _JenkinsConnection]
    codebases: list[_CodebaseEntry]
    lark: _LarkConfig = Field(default_factory=_LarkConfig)
    agent: _AgentConfig = Field(default_factory=_AgentConfig)


@lru_cache(maxsize=1)
def get_config() -> dict:
    """Load settings once, on application startup or first explicit use."""
    path, config = _read_config_file()
    lark_yaml = config.lark.model_dump(exclude_unset=True)
    lark = {name: lark_yaml.get(name, os.getenv(name.upper())) for name in _LarkConfig.model_fields if name != "user"}
    lark["user"] = {
        str(key).strip().lower(): user_id.strip()
        for key, user_id in config.lark.user.items()
        if str(key).strip() and user_id.strip()
    }
    agent = config.agent.model_dump(exclude_unset=True)
    return {
        "codebase_configs": _resolve_codebases(path, config),
        "lark": lark,
        "dashscope_api_host": agent.get("dashscope_api_host", os.getenv("DASHSCOPE_API_HOST")),
        "dashscope_api_key": agent.get("dashscope_api_key", os.getenv("DASHSCOPE_API_KEY")),
        "dashscope_vision_model": agent.get(
            "dashscope_vision_model",
            os.getenv("DASHSCOPE_VISION_MODEL", config.agent.dashscope_vision_model),
        ),
        "notify_department_id": lark["notify_department_id"],
        "sub_agent": agent.get("sub_agent", os.getenv("SUB_AGENT")),
    }


def _read_config_file() -> tuple[Path, _ConfigFile]:
    path = Path(os.getenv("CONFIG_PATH") or _DEFAULT_PATH)
    if not path.is_file():
        raise ValueError(f"配置文件不存在: {path}")

    try:
        with path.open(encoding="utf-8") as file:
            data = yaml.safe_load(file)
        config = _ConfigFile.model_validate(_expand_environment(data))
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

    return path, config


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


def _resolve_codebases(path: Path, config: _ConfigFile) -> dict[str, CodebaseConfig]:
    result = {}
    for project in config.codebases:
        if project.alias in result:
            raise ValueError(f"Codebase 配置中存在重复 alias {project.alias!r}: {path}")
        connection = config.jenkins.get(project.jenkins_env)
        if connection is None:
            raise ValueError(f"项目 {project.alias!r} 引用了不存在的 Jenkins 环境 {project.jenkins_env!r}")
        token = connection.jenkins_token.get_secret_value() if connection.jenkins_token is not None else None
        if token is None and connection.jenkins_token_env:
            token = os.getenv(connection.jenkins_token_env)
        if not token or not token.strip():
            raise ValueError(f"Jenkins 环境 {project.jenkins_env!r} 的 Token 为空或未配置 ({path})")
        result[project.alias] = CodebaseConfig(
            **project.model_dump(),
            jenkins_url=connection.jenkins_url,
            jenkins_user=connection.jenkins_user,
            jenkins_token=token,
        )

    return result


def get_semantics_hit_rule_prompt() -> str:
    prompt = ""
    for codebase_config in get_config()["codebase_configs"].values():
        prompt += f"如果用户输入 {codebase_config.semantics_hit_rule}，则输出 {codebase_config.alias}\n"
    prompt += "如果用户输入不命中任何语义命中规则，则输出空字符串"
    return prompt


def resolve_codebase(job_name: str) -> CodebaseConfig:
    configs = get_config()["codebase_configs"]
    if job_name in configs:
        return configs[job_name]
    matches = [c for c in configs.values() if c.jenkins_job_name == job_name]
    if len(matches) != 1:
        raise ValueError(f"Jenkins Job 配置不存在或不唯一: {job_name}")
    return matches[0]

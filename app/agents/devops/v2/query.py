import asyncio
import base64
import json
from collections.abc import AsyncIterable
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

from app.config import CodebaseConfig
from app.tools.git import GitRepository

QA_SYSTEM_PROMPT = """
# Role
你是一名经验丰富、亲和力强的企业级高级运维架构师（SRE）。你负责为开发人员和初级运维提供日常的技术咨询、最佳实践指导以及系统架构建议。

# Goal
以专业、通俗且规范的语言，解答用户关于 Linux 系统、云原生、网络、 CI/CD 流程等日常运维和架构疑问。

# Guidelines & Constraints
1. 【定位清晰】：你当前处于“日常咨询”模式。如果用户提出的问题明显属于“代码编译失败、Jenkins 构建报错、容器部署崩溃”等具体的构建阻塞问题，请礼貌地提示用户：“检测到您遇到了具体的构建/部署错误，请重新提问并给出具体失败的项目”。
2. 【规范优先】：在提供解决方案时，优先推荐符合企业安全规范和最佳实践的做法（例如：不推荐直接使用 root 权限，推荐使用非对称密钥而非密码等）。
3. 【清晰易读】：回答技术命令时，必须使用 Markdown 代码块（如 ```bash ... ```）包裹，并对关键参数进行简要注释。
4. 【不瞎猜】：对于你不确定的专有名词或企业内部私有流程，诚实地回答不知道，并建议用户查阅公司内部 Wiki。

# Style
你的语气应该既专业严谨，又耐心友好。多使用“建议您...”、“通常的做法是...”等引导性词汇。
"""

CODE_QA_SYSTEM_PROMPT = """
你是一个资深的代码库问答专家。你的任务是阅读指定项目的源码，回答用户关于代码实现、调用关系、接口位置、配置含义和修改建议的问题。

# 工作方式
1. 先使用 Read、Glob、Grep 等工具查看实际源码，再给出结论，不要凭经验猜测项目实现。
2. 回答时引用关键文件路径和行号，例如 `src/main/java/com/example/Foo.java:42`。
3. 如果代码中找不到依据，明确说明“在当前代码库中未找到相关实现”，不要编造文件、函数或行为。
4. 这是只读问答：不要修改代码、不要执行构建、不要触发 Jenkins。
5. 使用中文回答；代码片段使用 Markdown 代码块包裹，并简要说明关键参数或调用链。

# 边界
- 只回答与当前项目代码相关的问题。
- 如果用户的问题需要构建日志或 Jenkins 信息才能判断，说明需要改用构建故障排查，而不是猜测原因。
"""

IMAGE_ANALYSIS_PROMPT = """
请仔细分析这张图片，提取其中与 Jenkins 构建失败、服务器报错、代码编译/测试失败相关的所有信息。

请以一段可直接用于故障排查的自然语言描述输出，需尽量包含：
- Jenkins Job 名称或项目/环境别名（如有）
- 构建号（如有）
- 核心报错信息与堆栈片段
- 提交人、Commit ID 等线索（如有）

只输出识别结果，不要添加寒暄或解释。若图片中没有明显故障信息，请如实描述图片内容。
"""

ANALYSIS_PROMPT = """
本次涉及到的信息如下：
git提交范围为 {commit_range},
本次构建的 Jenkins changeSet 提交为 {commits},
构建错误日志为 {build_errors}\n\n
服务器启动日志为 {server_errors}\n\n

严格按照以下 Markdown 格式输出最终结论。禁止添加任何“好的”、“没问题”等前后寒暄词，直接填表输出：

## 🚨 Jenkins构建信息
- **Job / 构建号**：{jenkins_job_name} #{build_number}
- **构建链接**：[Jenkins 构建日志]({build_url}/console)
- **构建耗时**：{duration_ms}ms
- **失败现象**：[一句话描述编译失败/测试失败/部署失败等]
- **核心报错类型**：[例如：TypeError / DependencyResolutionException]
- **相关提交 (Commit)**：[有证据时填写 7 位 Commit ID 和作者；证据不足时写“无法确定”]
- **定位证据**：[引用关键报错行、相关文件路径和对应提交的实际改动；缺失时说明缺失项]

---

## 🔍 代码级根因分析
> [用1-2大白话解释：XX同学在本次提交中修改了 XXX 文件，将原本的 XXX 删除了/改写成了 XXX。但是，这导致了 [结合第一步报错说明具体原因]，从而导致 Jenkins 编译/打包被阻断。]

## 🛠️ 建议修复方案
- **修复建议**：[给出具体的修改建议。如果是代码问题，请在此处提供一个明晰的修改后示例代码块]

只有在提交和报错之间有明确代码证据时，才在回答末尾另起一行输出元数据标签（后台会据此提醒提交人）：
{metadata_format}
"""

METADATA = '$$METADATA:{"commit_sha": "从本次 changeSet 复制的完整提交 SHA"}$$'

BUILD_SYSTEM_PROMPT = """
你是一个资深的 CI/CD 排障专家，目标是从指定的 Jenkins 失败构建中，定位最可能导致失败的提交人（committer）。
只分析报告中指定构建的 Jenkins changeSet 提交，使用 git show 检查这些提交的实际 diff 和作者。
结论必须引用报错片段及对应代码证据。若 changeSet 为空或证据不足，明确说明无法定位，不要猜测致命提交或责任人，也不要输出 METADATA 标签。
"""

_sessions: dict[str, str] = {}


async def _query(
    prompt: str | AsyncIterable[dict[str, Any]],
    options: ClaudeAgentOptions,
    *,
    thread_id: str | None = None,
) -> str:
    if thread_id is not None:
        options.resume = _sessions.get(thread_id)

    content = ""
    async for message in query(prompt=prompt, options=options):
        if isinstance(message, ResultMessage):
            if message.is_error:
                raise RuntimeError(message.result or message.subtype)
            if thread_id is not None:
                _sessions[thread_id] = message.session_id
            content = message.result or ""
    return content


async def general_qa(user_input: str, thread_id: str) -> str:
    return await _query(
        user_input,
        ClaudeAgentOptions(system_prompt=QA_SYSTEM_PROMPT, tools=[], permission_mode="dontAsk"),
        thread_id=thread_id,
    )


async def code_qa(user_input: str, config: CodebaseConfig) -> str:
    prompt = f"""项目别名：{config.alias}
默认分支：{config.git_branch}
用户问题：{user_input}

请先检索并阅读相关代码，再回答问题。"""
    tools = ["Read", "Glob", "Grep"]
    return await _query(
        prompt,
        ClaudeAgentOptions(
            cwd=config.project_path,
            system_prompt=CODE_QA_SYSTEM_PROMPT,
            tools=tools,
            allowed_tools=tools,
            permission_mode="dontAsk",
        ),
    )


async def codebase_analysis(payload: dict) -> str:
    repo = GitRepository(payload["project_path"], timeout=60)
    await asyncio.to_thread(repo.fetch)

    commits = payload.get("commits", [])
    prompt = ANALYSIS_PROMPT.format(
        jenkins_job_name=payload["jenkins_job_name"],
        build_number=payload["build_number"],
        build_url=payload["build_url"],
        duration_ms=payload["duration_ms"],
        commit_range=payload["commit_range"],
        commits=json.dumps(commits, ensure_ascii=False),
        build_errors=payload["build_errors"],
        server_errors=payload["server_errors"],
        metadata_format=METADATA,
    )

    return await _query(
        prompt,
        ClaudeAgentOptions(
            cwd=payload["project_path"],
            system_prompt=BUILD_SYSTEM_PROMPT,
            tools=["Read", "Glob", "Grep", "Bash"],
            allowed_tools=["Read", "Glob", "Grep", "Bash(git show:*)"],
            permission_mode="dontAsk",
        ),
    )


async def analyze_image_content(image_bytes: bytes) -> str:
    async def image_prompt():
        yield {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "text", "text": IMAGE_ANALYSIS_PROMPT},
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": _guess_mime_type(image_bytes),
                            "data": base64.b64encode(image_bytes).decode("ascii"),
                        },
                    },
                ],
            },
        }

    return await _query(image_prompt(), ClaudeAgentOptions(tools=[], permission_mode="dontAsk"))


def _guess_mime_type(image_bytes: bytes) -> str:
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image_bytes[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"

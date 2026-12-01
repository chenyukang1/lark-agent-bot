from app.agents.subagents import SubAgentFactory
from app.config import CodebaseConfig

SYSTEM_PROMPT = """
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


class CodeQaAgent:
    def __init__(self) -> None:
        self._sub_agent = SubAgentFactory.get_sub_agent()

    async def answer(self, user_input: str, config: CodebaseConfig) -> str:
        prompt = f"""项目别名：{config.alias}
默认分支：{config.git_branch}
用户问题：{user_input}

请先检索并阅读相关代码，再回答问题。"""
        content = await self._sub_agent.run(
            work_dir=config.project_path,
            prompt=prompt,
            system_prompt=SYSTEM_PROMPT,
        )
        return content or "未能在当前代码库中检索到可用于回答该问题的内容。"

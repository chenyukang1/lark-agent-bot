from typing import Literal

from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from app.config import get_config

SYSTEM_PROMPT_TEMPLATE = """
你是一个意图识别模型，请分析用户的输入，并将其归类为以下明确的意图之一。请以 JSON 格式输出

intent为以下之一:
general_qa: 用户单纯请教通用运维知识、架构建议或闲聊，不需要查看具体项目源码;
code_qa: 用户询问具体项目的代码实现、函数/类/接口位置、调用关系、代码含义，或要求解释/修改某段代码;
troubleshoot: 用户要求排查具体的 Jenkins 构建失败、构建日志报错或部署失败;
package: 用户要求对具体项目执行一次打包或构建

判断规则:
- 需要查看项目源码才能回答的问题选择 code_qa，即使问题中提到“报错”“异常”，只要它不是 Jenkins 构建失败。
- 只有明确提到 Jenkins 构建、构建号、流水线日志或部署失败时，才选择 troubleshoot。
- 无法确定是否需要查看源码时，优先选择 code_qa，不要因为缺少构建号而拒绝回答。

alias严格按以下规则返回（code_qa、troubleshoot、package 需要尽量提取项目别名；无法判断时输出空字符串）:
{semantics_hit_rule_prompt}

"""


class DevopsRouterDecision(BaseModel):
    """分析用户输入，判定意图并提取关键槽位。"""

    intent: Literal["general_qa", "code_qa", "troubleshoot", "package"] = Field(
        description="用户询问代码实现、代码位置、调用关系或代码含义选择 'code_qa'；用户要求排查具体的 Jenkins 构建失败或构建日志报错选择 'troubleshoot'；用户要求执行打包或构建选择 'package'；用户单纯请教通用运维知识、架构建议、闲聊等不需要查看源码的情况选择 'general_qa'；"
    )
    alias: str | None = Field(
        default=None,
        description="如果用户的意图是代码问答、排查构建失败或执行打包，请从中提取具体的项目别名",
    )


class DevopsRouter:
    def __init__(self):
        llm = ChatOpenAI(
            api_key=get_config().agent.dashscope_api_key,
            base_url=get_config().agent.dashscope_api_host,
            model="qwen-max",
            temperature=0.0,
        )
        self.structured_llm = llm.with_structured_output(DevopsRouterDecision)

    def route(self, user_input: str) -> DevopsRouterDecision:
        semantics_hit_rule_prompt = "".join(
            f"如果用户输入 {project.semantics_hit_rule}，则输出 {alias}\n"
            for alias, project in get_config().codebase.items()
        ) + "如果用户输入不命中任何语义命中规则，则输出空字符串"
        template = ChatPromptTemplate.from_messages(
            [
                (
                    "system",
                    SYSTEM_PROMPT_TEMPLATE.format(
                        semantics_hit_rule_prompt=semantics_hit_rule_prompt
                    ),
                ),
                ("human", "{user_input}"),
            ]
        )
        chain = template | self.structured_llm
        result = chain.invoke({"user_input": user_input})
        return DevopsRouterDecision.model_validate(result)

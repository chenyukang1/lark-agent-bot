import asyncio

from app.agents.devops.router import DevopsRouterDecision
from app.agents.devops.router import DevopsRouter
from app.agents.devops.v2.specialists.code_qa import CodeQaAgent
from app.agents.devops.v2.specialists.codebase import CodebaseAgent, GitHubBuildReport
from app.agents.devops.v2.specialists.image import ImageAnalyzeAgent
from app.agents.devops.v2.specialists.qa import QaAgent
from app.config import CodebaseConfig, get_config
from app.tools import JENKINS_CLIENT_POOL


class DevopsAgentV2:
    def __init__(self):
        self.router = DevopsRouter()
        self.qa_agent = QaAgent()
        self.code_qa_agent = CodeQaAgent()
        self.image_analyze_agent = ImageAnalyzeAgent()
        self.codebase_agent = CodebaseAgent()

    async def analyze_failed_build(
        self, alias: str, build_number: int, card_callback
    ) -> tuple[DevopsRouterDecision, str | GitHubBuildReport]:
        decision = DevopsRouterDecision(intent="troubleshoot", alias=alias)
        card_callback(f"正在分析 Jenkins 构建 #{build_number}，请稍候...")
        jenkins_client = JENKINS_CLIENT_POOL.get_jenkins_client(alias)
        payload = await asyncio.to_thread(
            jenkins_client.get_failed_build_info, build_number
        )
        content = await self.codebase_agent.codebase_analysis(payload)
        return decision, content

    async def handle_user_query(
        self, chat_id: str, open_id: str, user_input: str, card_callback
    ):
        decision = self.router.route(user_input)
        if decision.intent == "general_qa":
            thread_id = f"{chat_id}_{open_id}"
            card_callback("正在作为【日常运维助手】回答问题，请稍候...")
            content = await self.qa_agent.run(user_input, thread_id)

        elif decision.intent == "code_qa":
            codebase_config = self._resolve_codebase(decision.alias)
            if codebase_config is None:
                available = "、".join(get_config()["codebase_configs"].keys())
                if decision.alias:
                    return (
                        decision,
                        f"未找到项目别名 `{decision.alias}`，请从以下项目中选择后重新提问：{available}",
                    )
                return (
                    decision,
                    f"请告诉我具体要查询的项目别名，可选项目：{available}",
                )

            card_callback(
                f"正在作为【代码问答专家】检索项目【{codebase_config.alias}】的代码，请稍候..."
            )
            content = await self.code_qa_agent.answer(user_input, codebase_config)

        elif decision.intent == "troubleshoot":
            if not decision.alias:
                return (
                    decision,
                    "如果您的意图是排查构建失败，请重新提问并给出具体的构建失败任务名称。",
                )

            card_callback("正在作为【构建故障分析专家】分析故障原因，请稍候...")
            jenkins_client = JENKINS_CLIENT_POOL.get_jenkins_client(decision.alias)
            payload = await asyncio.to_thread(jenkins_client.get_latest_failed_build_info)
            content = await self.codebase_agent.codebase_analysis(payload)

        elif decision.intent == "package":
            if not decision.alias:
                return (
                    decision,
                    "如果您的意图是执行打包，请重新提问并给出具体的任务名称。",
                )

            jenkins_client = JENKINS_CLIENT_POOL.get_jenkins_client(decision.alias)
            card_callback("正在获取 Jenkins 配置并执行打包，请稍候...")
            content = await asyncio.to_thread(jenkins_client.trigger_jenkins_build)

        else:
            content = "抱歉，我无法处理您的请求。"

        return decision, content

    def _resolve_codebase(self, alias: str | None) -> CodebaseConfig | None:
        configs = get_config()["codebase_configs"]
        if alias:
            return configs.get(alias)
        if len(configs) == 1:
            return next(iter(configs.values()))
        return None

    async def handle_image_query(
        self, chat_id: str, open_id: str, image_bytes: bytes, card_callback
    ):
        card_callback("收到图片故障分析任务，正在识别图片内容...")
        extracted_text = await self.image_analyze_agent.analyze_image_content(
            image_bytes
        )
        if not extracted_text:
            return "未能从图片中识别出有效内容，请发送更清晰的截图或改用文字描述故障。"

        card_callback(
            f"图片识别完成，正在分析故障...\n\n**识别内容：**\n{extracted_text}"
        )
        return await self.handle_user_query(
            chat_id, open_id, extracted_text, card_callback
        )

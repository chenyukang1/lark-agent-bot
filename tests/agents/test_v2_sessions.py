import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from claude_agent_sdk import ResultMessage
from lark_oapi.api.im.v1 import P2ImMessageReceiveV1

from app.agents.devops.v2.claude_session import ClaudeSession, SessionUnavailable
from app.agents.devops.v2.claude_tools import create_evidence_tools
from app.agents.devops.v2.store import SessionEvent, SessionStore
from app.lark import callback, handlers
from app.lark.conversation import ConversationTurns
from app.model import JenkinsBuildEvent


class V2SessionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = self.open_store()

    def open_store(self) -> SessionStore:
        store = SessionStore(self.root / "sessions.db")
        self.addCleanup(store.close)
        return store

    @staticmethod
    def message(message_id, actor="alice", destination="group", receive_type="chat_id", reply=()):
        return SessionEvent("bot", receive_type, destination, message_id, actor, "text", "请继续", reply)

    async def test_report_and_two_members_share_session_after_restart(self):
        history = {}
        observed = []

        async def claude_run(conversation, session, payload, *, turn_id):
            observed.append((conversation, session, payload))
            if session is None:
                session = str(uuid4())
                history[session] = []
            if payload["source"] == "jenkins":
                history[session].append("tool evidence omitted in report")
                return session, "构建报告", None
            return session, " / ".join(history[session]) or "日常问答", None

        agent = SimpleNamespace(run=AsyncMock(side_effect=claude_run))
        runner = ConversationTurns(self.store, agent)
        build = {"alias": "api", "job": "API", "number": 842, "commits": []}
        report = {
            "jenkins_job_name": "API",
            "build_number": 842,
            "build_url": "https://jenkins.invalid/842",
            "duration_ms": 0,
            "commit_range": "",
            "build_errors": "error",
            "server_errors": "",
        }
        runner._load_build = AsyncMock(return_value=(report, build))
        with (
            patch.object(ConversationTurns, "_send_card", side_effect=lambda event: f"card-{event.event_id}"),
            patch.object(ConversationTurns, "_deliver") as deliver,
        ):
            webhook = SessionEvent(
                "bot", "chat_id", "group", "build", "Jenkins", "jenkins", "API", alias="api", build_number=842
            )
            self.store.enqueue(webhook)
            self.store.enqueue(webhook)
            turn = self.store.claim()
            await runner.process(turn)
            self.store.mark_done(turn.id)
            original_id = self.store.session(webhook.conversation)
            self.assertIsNone(self.store.claim())

            self.store.close()
            self.store = self.open_store()
            runner = ConversationTurns(self.store, agent)
            for event in (
                self.message("a", reply=("card-build",)),
                self.message("b", "bob", reply=("card-build",)),
                self.message("private", destination="alice", receive_type="open_id"),
                self.message("private-again", destination="alice", receive_type="open_id"),
                self.message("other", destination="other-group", reply=("card-build",)),
            ):
                self.store.enqueue(event)
                turn = self.store.claim()
                await runner.process(turn)
                self.store.mark_done(turn.id)

        self.assertEqual([entry[1] for entry in observed[:3]], [None, original_id, original_id])
        self.assertEqual([entry[2]["actor"] for entry in observed[:3]], ["Jenkins", "alice", "bob"])
        self.assertEqual([entry[2]["build"]["number"] for entry in observed[:3]], [842, 842, 842])
        self.assertIn("tool evidence omitted", deliver.call_args_list[2].args[2]["text"])
        self.assertIsNone(observed[3][1])
        self.assertIsNotNone(observed[4][1])
        self.assertNotEqual(observed[4][1], original_id)
        self.assertNotIn("build", observed[5][2])

    async def test_claim_preserves_order_and_allows_another_conversation(self):
        self.store.enqueue(self.message("first"))
        self.store.enqueue(self.message("second"))
        self.store.enqueue(self.message("other", destination="other"))
        first = self.store.claim()
        other = self.store.claim()
        self.assertEqual((first.event.event_id, other.event.event_id), ("first", "other"))
        self.assertIsNone(self.store.claim())
        self.store.mark_done(first.id)
        self.assertEqual(self.store.claim().event.event_id, "second")

    async def test_sdk_resumes_same_id_with_fixed_directory_and_reports_missing_file(self):
        session = str(uuid4())
        agent = ClaudeSession(self.root)
        seen = []

        def make_client(options):
            seen.append(options)
            client = AsyncMock()

            async def responses():
                yield ResultMessage("success", 1, 1, False, 1, session, result="answer")

            client.receive_response = responses
            client.__aenter__.return_value = client
            return client

        with patch("app.agents.devops.v2.claude_session.ClaudeSDKClient", side_effect=make_client):
            self.assertEqual(await agent.run("group", None, {"text": "first"}), (session, "answer", None))
            with self.assertRaises(SessionUnavailable):
                await agent.run("group", session, {"text": "second"})
            transcript = self.root / "claude" / "projects" / "folder" / f"{session}.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.write_text("legacy transcript", encoding="utf-8")
            await agent.run("group", session, {"text": "second"})

        (relocated,) = [path for path in transcript.parent.parent.glob(f"*/{transcript.name}") if path != transcript]
        self.assertEqual(relocated.read_text(encoding="utf-8"), "legacy transcript")
        self.assertTrue(transcript.is_file())
        self.assertEqual(seen[0].cwd, seen[1].cwd)
        self.assertEqual(seen[1].resume, session)
        self.assertEqual(seen[1].tools, [])

    def package_tool(self, payload, turn_id):
        tools = create_evidence_tools(
            {},
            source=payload["source"],
            text=payload["text"],
            store=self.store,
            turn_id=turn_id,
        )
        return next(tool for tool in tools if tool.name == "trigger_jenkins_build")

    async def test_jenkins_tool_rejects_unknown_alias_and_unsigned_request(self):
        async def call_tool(conversation, session, payload, *, turn_id):
            tool = self.package_tool(payload, turn_id)
            result = await tool.handler({"alias": "missing"})
            self.assertTrue(result["isError"])
            return "session", result["content"][0]["text"], None

        agent = SimpleNamespace(run=AsyncMock(side_effect=call_tool))
        runner = ConversationTurns(self.store, agent)
        with (
            patch("app.agents.devops.v2.claude_tools.get_codebase_configs", return_value={}),
            patch("app.agents.devops.v2.claude_tools.JENKINS_CLIENT_POOL") as pool,
        ):
            for index, (text, reply) in enumerate(
                (
                    ("/build missing", "无法唯一识别项目 missing"),
                    ("帮我打包 missing", "请在当前飞书消息中发送 /build"),
                )
            ):
                event = SessionEvent("bot", "chat_id", "group", str(index), "alice", "text", text)
                self.store.enqueue(event)
                turn = self.store.claim()
                _, result = await runner._run_turn(turn)
                self.store.mark_done(turn.id)
                self.assertIn(reply, result["text"])
                self.assertIsNone(self.store.action_result(turn.id))
            pool.get_jenkins_client.assert_not_called()

    async def test_package_rejection_has_failed_status(self):
        async def call_tool(conversation, session, payload, *, turn_id):
            tool = self.package_tool(payload, turn_id)
            first = await tool.handler({"alias": "stage"})
            self.assertEqual(await tool.handler({"alias": "stage"}), first)
            return "session", "answer", None

        runner = ConversationTurns(self.store, SimpleNamespace(run=AsyncMock(side_effect=call_tool)))
        with (
            patch(
                "app.agents.devops.v2.claude_tools.get_codebase_configs",
                return_value={"stage": SimpleNamespace(jenkins_job_name="Stage")},
            ),
            patch("app.agents.devops.v2.claude_tools.JENKINS_CLIENT_POOL") as pool,
        ):
            client = pool.get_jenkins_client.return_value
            for index, (content, failed) in enumerate(
                (
                    ("触发 Jenkins 打包失败: 构建 #42 正在执行", True),
                    ("已触发 Jenkins 打包任务【stage】", False),
                )
            ):
                with self.subTest(content=content):
                    client.trigger_jenkins_build.return_value = content
                    event = SessionEvent("bot", "chat_id", "group", str(index), "alice", "text", "/build stage")
                    self.store.enqueue(event)
                    turn = self.store.claim()
                    _, result = await runner._run_turn(turn)
                    self.store.mark_done(turn.id)
                    self.assertEqual(result["intent"], "package")
                    self.assertEqual(result["failed"], failed)
                    self.assertEqual(result["text"], content)
                    self.assertEqual(client.trigger_jenkins_build.call_count, index + 1)

    async def test_bound_build_report_becomes_troubleshoot_result(self):
        bound = {
            "build": {"alias": "api", "job": "API", "number": 842, "commits": []},
            "report": {
                "jenkins_job_name": "API",
                "build_number": 842,
                "build_url": "https://jenkins.invalid/842",
                "duration_ms": 0,
                "commit_range": "",
                "commits": [],
            },
        }
        agent = SimpleNamespace(
            run=AsyncMock(
                return_value=(
                    str(uuid4()),
                    "## 🚨 Jenkins构建信息\n- **Job / 构建号**：API #842\n\n修复建议",
                    bound,
                )
            )
        )
        runner = ConversationTurns(self.store, agent)
        with (
            patch.object(ConversationTurns, "_send_card", side_effect=lambda event: "card"),
            patch.object(ConversationTurns, "_deliver") as deliver,
        ):
            event = SessionEvent("bot", "chat_id", "group", "chat", "alice", "text", "API 为什么构建失败了")
            self.store.enqueue(event)
            turn = self.store.claim()
            await runner.process(turn)

        result = deliver.call_args.args[2]
        self.assertTrue(result["report"])
        self.assertEqual(
            (result["intent"], result["alias"], result["number"]),
            ("troubleshoot", "api", 842),
        )
        self.assertNotIn("build", agent.run.call_args.args[2])
        follow = SessionEvent("bot", "chat_id", "group", "follow", "bob", "text", "继续", ("chat",))
        self.assertEqual(self.store.reply_build(follow), bound["build"])

    async def test_feishu_and_webhook_choose_same_private_or_group_key(self):
        queue = MagicMock()
        config = SimpleNamespace(alias="api", jenkins_job_name="API")
        for kind, dest in (("p2p", "ou_alice"), ("group", "oc_team")):
            data = P2ImMessageReceiveV1(
                {
                    "event": {
                        "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_alice"}},
                        "message": {
                            "message_id": "om_message",
                            "chat_type": kind,
                            "chat_id": dest,
                            "message_type": "text",
                            "content": json.dumps({"text": "你好"}),
                        },
                    },
                }
            )
            with (
                patch.dict("os.environ", {"APP_ID": "bot", "NOTIFY_CHAT_ID": dest}),
                patch.object(handlers, "get_session_queue", return_value=queue),
                patch.object(callback, "get_session_queue", return_value=queue),
                patch.object(callback, "resolve_codebase", return_value=config),
            ):
                handlers.P2ImMessageReceiveV1Handler().handle(data)
                await callback.jenkins_failure_callback(
                    JenkinsBuildEvent(job_name="API", build_number=842, build_url="https://jenkins.invalid/842"),
                )

            message, webhook = [call.args[0] for call in queue.enqueue.call_args_list[-2:]]
            self.assertEqual(message.conversation, webhook.conversation)
            self.assertEqual((message.actor, webhook.actor), ("ou_alice", "Jenkins"))

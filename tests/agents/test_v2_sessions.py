import asyncio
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
from app.agents.devops.v2.session_queue import SessionEvent, SessionStore
from app.lark import callback, handlers
from app.lark.conversation import ConversationTurns
from app.model import JenkinsBuildEvent


class V2SessionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = SessionStore(self.root / "sessions.db")

    @staticmethod
    def message(message_id, actor="alice", destination="group", receive_type="chat_id", reply=()):
        return SessionEvent("bot", receive_type, destination, message_id, actor, "text", "请继续", reply)

    async def test_report_and_two_members_share_session_after_restart(self):
        history = {}
        observed = []

        async def claude_run(conversation, session, payload, *, package):
            self.assertIsNone(package)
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
            "jenkins_job_name": "API", "build_number": 842, "build_url": "https://jenkins.invalid/842",
            "duration_ms": 0, "commit_range": "", "build_errors": "error", "server_errors": "",
        }
        runner._load_build = AsyncMock(return_value=(report, build))
        with (
            patch.object(ConversationTurns, "_send_card", side_effect=lambda event: f"card-{event.event_id}"),
            patch.object(ConversationTurns, "_deliver") as deliver,
        ):
            webhook = SessionEvent("bot", "chat_id", "group", "build", "Jenkins", "jenkins", "API", alias="api", build_number=842)
            self.store.enqueue(webhook)
            self.store.enqueue(webhook)
            row = self.store.claim()
            await runner.process(row)
            self.store.mark_done(row["id"])
            original_id = self.store.session(webhook.conversation)
            self.assertIsNone(self.store.claim())

            self.store = SessionStore(self.root / "sessions.db")
            runner = ConversationTurns(self.store, agent)
            for event in (
                self.message("a", reply=("card-build",)),
                self.message("b", "bob", reply=("card-build",)),
                self.message("private", destination="alice", receive_type="open_id"),
                self.message("private-again", destination="alice", receive_type="open_id"),
                self.message("other", destination="other-group", reply=("card-build",)),
            ):
                self.store.enqueue(event)
                row = self.store.claim()
                await runner.process(row)
                self.store.mark_done(row["id"])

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
        self.assertEqual((first["event_id"], other["event_id"]), ("first", "other"))
        self.assertIsNone(self.store.claim())
        self.store.mark_done(first["id"])
        self.assertEqual(self.store.claim()["event_id"], "second")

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
            self.assertEqual(
                await agent.run("group", None, {"text": "first"}), (session, "answer", None)
            )
            with self.assertRaises(SessionUnavailable):
                await agent.run("group", session, {"text": "second"})
            transcript = self.root / "claude" / "projects" / "folder" / f"{session}.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.touch()
            await agent.run("group", session, {"text": "second"})

        self.assertEqual(seen[0].cwd, seen[1].cwd)
        self.assertEqual(seen[1].resume, session)
        self.assertEqual(seen[1].tools, [])

    def test_package_command_is_explicit_and_unknown_alias_is_rejected(self):
        configs = {"api": SimpleNamespace(alias="api", jenkins_job_name="API")}
        with patch(
            "app.lark.conversation.get_config",
            return_value={"codebase_configs": configs},
        ):
            self.assertEqual(ConversationTurns._package_request("/build api"), ("api", "api"))
            self.assertEqual(ConversationTurns._package_request("/打包 API"), ("API", "api"))
            self.assertEqual(ConversationTurns._package_request("/build missing"), ("missing", None))
            self.assertEqual(ConversationTurns._package_request("帮我打包 api"), ("", None))

    async def test_unknown_package_alias_answers_without_running_claude(self):
        agent = SimpleNamespace(run=AsyncMock())
        runner = ConversationTurns(self.store, agent)
        configs = {"api": SimpleNamespace(alias="api", jenkins_job_name="API")}
        with (
            patch(
                "app.lark.conversation.get_config",
                return_value={"codebase_configs": configs},
            ),
            patch.object(ConversationTurns, "_send_card", side_effect=lambda event: "card"),
            patch.object(ConversationTurns, "_deliver") as deliver,
        ):
            event = SessionEvent("bot", "chat_id", "group", "pkg", "alice", "text", "/build missing")
            self.store.enqueue(event)
            row = self.store.claim()
            await runner.process(row)

        agent.run.assert_not_called()
        result = deliver.call_args.args[2]
        self.assertTrue(result["failed"])
        self.assertIn("missing", result["text"])

    async def test_package_rejection_has_failed_status(self):
        async def call_tool(conversation, session, payload, *, package):
            first = await package.trigger({})
            self.assertEqual(await package.trigger({}), first)
            return "session", "answer", None

        runner = ConversationTurns(self.store, SimpleNamespace(run=AsyncMock(side_effect=call_tool)))
        with (
            patch.object(runner, "_package_request", return_value=("stage", "stage")),
            patch("app.agents.devops.v2.claude_tools.JENKINS_CLIENT_POOL") as pool,
        ):
            client = pool.get_jenkins_client.return_value
            for index, (content, failed) in enumerate((
                ("触发 Jenkins 打包失败: 构建 #42 正在执行", True),
                ("已触发 Jenkins 打包任务【stage】", False),
            )):
                with self.subTest(content=content):
                    client.trigger_jenkins_build.return_value = content
                    event = SessionEvent("bot", "chat_id", "group", str(index), "alice", "text", "/build stage")
                    self.store.enqueue(event)
                    row = self.store.claim()
                    _, result = await runner._run_turn(event, row)
                    self.store.mark_done(row["id"])
                    self.assertEqual(result["intent"], "package")
                    self.assertEqual(result["failed"], failed)
                    self.assertEqual(result["text"], content)
                    self.assertEqual(client.trigger_jenkins_build.call_count, index + 1)

    async def test_bound_build_report_becomes_troubleshoot_result(self):
        bound = {
            "build": {"alias": "api", "job": "API", "number": 842, "commits": []},
            "report": {
                "jenkins_job_name": "API", "build_number": 842,
                "build_url": "https://jenkins.invalid/842", "duration_ms": 0,
                "commit_range": "", "commits": [],
            },
        }
        agent = SimpleNamespace(run=AsyncMock(return_value=(
            str(uuid4()),
            "## 🚨 Jenkins构建信息\n- **Job / 构建号**：API #842\n\n修复建议",
            bound,
        )))
        runner = ConversationTurns(self.store, agent)
        with (
            patch.object(ConversationTurns, "_send_card", side_effect=lambda event: "card"),
            patch.object(ConversationTurns, "_deliver") as deliver,
        ):
            event = SessionEvent("bot", "chat_id", "group", "chat", "alice", "text", "API 为什么构建失败了")
            self.store.enqueue(event)
            row = self.store.claim()
            await runner.process(row)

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
            data = P2ImMessageReceiveV1({
                "event": {
                    "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_alice"}},
                    "message": {"message_id": "om_message", "chat_type": kind, "chat_id": dest,
                                "message_type": "text", "content": json.dumps({"text": "你好"})},
                },
            })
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

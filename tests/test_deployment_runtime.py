"""Offline tests for one-shot polling, encrypted state, and submission gates."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet

from agent import (
    create_telegram_client,
    disconnect_bounded,
    run_agent,
    run_once,
    run_once_bounded,
    start_telegram_client,
    verify_telegram_owner,
)
from core.conversation import ConversationOrchestrator
from core.solver import Solver
from kit.lifecycle_store import LifecycleStore
from kit.telegram_policy import TelegramChatPolicy
from history_polling import poll_history
from providers.gemini import GeminiProviderError
from providers.gpt import GPTProviderError
from state_persistence import StatePersistenceError, decrypt_database, encrypt_database
from telegram_gateway import TelegramGateway
from telegram_auth import write_string_session


BOT_ID = 1000000001
BOT_CHAT = 1000000001
GROUP_CHAT = -1000000000002
OWNER_ID = 2000000001
STATE_KEY = Fernet.generate_key().decode("ascii")


class FakeHistoryClient:
    def __init__(self, messages=None):
        self.messages = list(messages or [])
        self.sent = []
        self.disconnect_started = False

    async def get_messages(self, _peer, limit=1):
        return sorted(self.messages, key=lambda message: message.id, reverse=True)[:limit]

    async def send_message(self, _peer, text, reply_to=None):
        self.sent.append((text, reply_to))
        return SimpleNamespace(id=900 + len(self.sent))

    async def disconnect(self):
        self.disconnect_started = True
        return True


class FakeGateway:
    def __init__(self):
        self.discovery = []
        self.logs = []

    async def send_discovery_command(self, chat_id, *, task_group=False):
        self.discovery.append((chat_id, task_group))

    async def send_log(self, text):
        self.logs.append(text)


def new_store(directory: str) -> LifecycleStore:
    store = LifecycleStore(Path(directory) / "lifecycle.db")
    store.initialize()
    return store


class DeploymentRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_string_session_and_local_session_file_selection(self):
        with patch("agent.StringSession", side_effect=lambda value: ("string-session", value)) as session_cls:
            with patch("agent.TelegramClient", side_effect=lambda session, *_: session) as client_cls:
                client, is_string = create_telegram_client(1, "api-hash", session_string="synthetic-session")
                self.assertEqual(client, ("string-session", "synthetic-session"))
                self.assertTrue(is_string)
                session_cls.assert_called_once_with("synthetic-session")
                client_cls.assert_called_once()

                local_client, is_string = create_telegram_client(1, "api-hash", session_string="")
                self.assertFalse(is_string)
                self.assertTrue(str(local_client).endswith("secrets/telegram.session"))

    async def test_noninteractive_telegram_auth_fails_without_authorized_session(self):
        client = SimpleNamespace(
            connect=AsyncMock(),
            is_user_authorized=AsyncMock(return_value=False),
            start=AsyncMock(),
        )
        with self.assertRaisesRegex(RuntimeError, "TG_SESSION"):
            await start_telegram_client(client, noninteractive=True)
        client.connect.assert_awaited_once()
        client.start.assert_not_awaited()

    async def test_authenticated_account_must_match_configured_owner(self):
        client = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id=OWNER_ID)))
        await verify_telegram_owner(client, OWNER_ID)
        with self.assertRaisesRegex(RuntimeError, "TDS_OWNER_ID"):
            await verify_telegram_owner(client, OWNER_ID + 1)

    async def test_string_session_export_is_restricted_and_not_displayed(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "secrets" / "telegram.string"
            write_string_session(path, "synthetic-session-value")
            self.assertEqual(path.read_text(encoding="ascii"), "synthetic-session-value")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    async def test_history_polling_is_ordered_deduplicated_and_persistent(self):
        with tempfile.TemporaryDirectory() as td:
            messages = [
                SimpleNamespace(id=4, sender_id=BOT_ID, out=False, fwd_from=None),
                SimpleNamespace(id=1, sender_id=BOT_ID, out=False, fwd_from=None),
                SimpleNamespace(id=2, sender_id=BOT_ID, out=True, fwd_from=None),
                SimpleNamespace(id=3, sender_id=999, out=False, fwd_from=None),
                SimpleNamespace(id=5, sender_id=BOT_ID, out=False, fwd_from=object()),
            ]
            client = FakeHistoryClient(messages)
            store = new_store(td)
            store.set_agent_state("history_cursor:10", "0")
            seen = []

            async def handle(chat_id, message):
                seen.append((chat_id, message.id))

            count = await poll_history(
                client,
                [(10, object())],
                store,
                bot_id=BOT_ID,
                on_message=handle,
                page_size=10,
            )
            self.assertEqual(count, 2)
            self.assertEqual(seen, [(10, 1), (10, 4)])
            self.assertEqual(store.get_agent_state("history_cursor:10"), "5")

            reopened = LifecycleStore(Path(td) / "lifecycle.db")
            self.assertEqual(
                await poll_history(
                    client,
                    [(10, object())],
                    reopened,
                    bot_id=BOT_ID,
                    on_message=handle,
                    page_size=10,
                ),
                0,
            )
            self.assertEqual(seen, [(10, 1), (10, 4)])

    async def test_related_continuation_updates_question_and_queued_prompt_once(self):
        with tempfile.TemporaryDirectory() as td:
            store = new_store(td)
            store.upsert_question(
                "slug:sample-task",
                BOT_CHAT,
                slug="sample-task",
                source_msg_id=100,
                question_text="Sample task prompt with enough details.",
                status="UNANSWERED",
                submission_prefix="/answer sample-task",
            )
            store.upsert_question(
                "slug:other-chat",
                GROUP_CHAT,
                source_msg_id=100,
                question_text="A different chat's question.",
                status="UNANSWERED",
            )
            self.assertEqual(
                store.list_question_source_msg_ids(BOT_CHAT),
                {100: "slug:sample-task"},
            )
            task_id = store.enqueue_task(
                "slug:sample-task", BOT_CHAT, 100, "Sample task prompt with enough details."
            )
            orchestrator = ConversationOrchestrator(store, FakeGateway())
            text = "Additional constraint: return exactly one integer."
            args = dict(
                chat_id=BOT_CHAT,
                message_id=101,
                text=text,
                reply_to_msg_id=100,
            )

            await orchestrator.handle_bot_message(**args)
            await orchestrator.handle_bot_message(**args)

            question = store.get_question("slug:sample-task")
            self.assertIn(text, question["question_text"])
            self.assertEqual(question["question_text"].count(text), 1)
            with store.connect() as conn:
                task = conn.execute("SELECT question FROM tasks WHERE id=?", (task_id,)).fetchone()
                count = conn.execute(
                    "SELECT COUNT(*) FROM question_continuations WHERE message_id=101"
                ).fetchone()[0]
            self.assertIn(text, task["question"])
            self.assertEqual(count, 1)
            correlated = store.correlate_feedback(
                BOT_CHAT,
                "ANSWER_REJECTED",
                "Incorrect. Try again.",
                reply_to_msg_id=101,
                retry_allowed=True,
            )
            self.assertEqual(correlated["question_key"], "slug:sample-task")

    async def test_answered_and_expired_open_prompts_become_protected(self):
        with tempfile.TemporaryDirectory() as td:
            store = new_store(td)
            orchestrator = ConversationOrchestrator(store, FakeGateway())
            await orchestrator.handle_bot_message(
                chat_id=BOT_CHAT,
                message_id=200,
                text=(
                    "Synthetic Guess · 1 mark\n\n"
                    "Submit a whole number estimate.\n"
                    "Attempted · Your current guess is 420\n"
                    "Reply to this message to submit to synthetic-guess. [sg1]"
                ),
            )
            answered = store.get_question("slug:synthetic-guess")
            self.assertEqual(answered["status"], "ANSWER_RECORDED")
            self.assertTrue(answered["manual_protected"])
            self.assertEqual(answered["recorded_answer"], "420")
            self.assertIsNone(
                store.enqueue_task(
                    "slug:synthetic-guess", BOT_CHAT, 201, "Do not replace an existing answer."
                )
            )

            await orchestrator.handle_bot_message(
                chat_id=BOT_CHAT,
                message_id=202,
                text=(
                    "Expired Sample · 1 mark\n\n"
                    "Submit a value.\n"
                    "/answer expired-sample VALUE\n"
                    "Submissions are closed.\n"
                    "Reply to this message to submit to expired-sample. [es1]"
                ),
            )
            expired = store.get_question("slug:expired-sample")
            self.assertEqual(expired["status"], "EXPIRED")
            self.assertIsNone(
                store.enqueue_task("slug:expired-sample", BOT_CHAT, 203, "Expired task.")
            )

    async def test_one_shot_is_bounded_and_sends_only_discovery_commands(self):
        with tempfile.TemporaryDirectory() as td:
            store = new_store(td)
            client = FakeHistoryClient()
            gateway = FakeGateway()
            summary = await run_once(
                client=client,
                chats=[
                    (BOT_CHAT, object(), False),
                    (GROUP_CHAT, object(), True),
                ],
                bot_id=BOT_ID,
                store=store,
                gateway=gateway,
                orchestrator=ConversationOrchestrator(store, gateway),
                solver=SimpleNamespace(),
                max_runtime_seconds=30,
                poll_seconds=0,
            )
            self.assertEqual(summary, {"messages": 0, "tasks": 0, "failed_tasks": 0})
            self.assertEqual(gateway.discovery, [(BOT_CHAT, False), (GROUP_CHAT, True)])
            self.assertEqual(client.sent, [])

    async def test_poll_only_preserves_queued_tasks(self):
        with tempfile.TemporaryDirectory() as td:
            store = new_store(td)
            store.upsert_question(
                "slug:queued-task",
                BOT_CHAT,
                source_msg_id=101,
                question_text="A queued task with enough detail to process.",
                status="UNANSWERED",
            )
            task_id = store.enqueue_task(
                "slug:queued-task",
                BOT_CHAT,
                101,
                "A queued task with enough detail to process.",
            )
            gateway = FakeGateway()

            summary = await run_once(
                client=FakeHistoryClient(),
                chats=[(BOT_CHAT, object(), False)],
                bot_id=BOT_ID,
                store=store,
                gateway=gateway,
                orchestrator=ConversationOrchestrator(store, gateway),
                solver=SimpleNamespace(),
                max_runtime_seconds=30,
                poll_seconds=0,
                process_tasks=False,
            )

            self.assertEqual(summary, {"messages": 0, "tasks": 0, "failed_tasks": 0})
            self.assertEqual(gateway.discovery, [(BOT_CHAT, False)])
            with store.connect() as conn:
                status = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()[0]
            self.assertEqual(status, "pending")

    async def test_poll_only_requires_one_shot_mode(self):
        with self.assertRaises(SystemExit) as raised:
            await run_agent(["--poll-only"])
        self.assertEqual(raised.exception.code, 2)

    async def test_one_shot_timeout_cancels_stalled_network_work(self):
        class HangingGateway:
            async def send_discovery_command(self, *_args, **_kwargs):
                await asyncio.sleep(5)

        with tempfile.TemporaryDirectory() as td:
            store = new_store(td)
            with self.assertRaises(asyncio.TimeoutError):
                await run_once_bounded(
                    client=FakeHistoryClient(),
                    chats=[(BOT_CHAT, object(), False)],
                    bot_id=BOT_ID,
                    store=store,
                    gateway=HangingGateway(),
                    orchestrator=ConversationOrchestrator(store, FakeGateway()),
                    solver=SimpleNamespace(),
                    max_runtime_seconds=0.01,
                    poll_seconds=0,
                )

    async def test_startup_recovers_question_persisted_before_enqueue(self):
        with tempfile.TemporaryDirectory() as td:
            store = new_store(td)
            store.upsert_question(
                "slug:interrupted",
                BOT_CHAT,
                source_msg_id=77,
                question_text="A recoverable question with sufficient detail.",
                status="UNANSWERED",
            )
            recovered = store.recover_orphaned_questions()
            self.assertEqual(len(recovered), 1)
            self.assertEqual(store.claim_next_task()["id"], recovered[0])

    async def test_replayed_solve_decision_recovers_crash_before_task_enqueue(self):
        with tempfile.TemporaryDirectory() as td:
            store = new_store(td)
            text = (
                "Synthetic arithmetic task · 1 mark\n"
                "Please calculate 2 + 2 and provide the result.\n"
                "/answer arithmetic-task VALUE\n"
                "Reply to this message to submit to arithmetic-task. [at1]"
            )
            store.save_message_decision(
                BOT_CHAT,
                300,
                content_hash="synthetic-hash",
                category="NEW_QUESTION",
                decision="SOLVE_AND_SUBMIT",
                question_key="slug:arithmetic-task",
                explanation="Synthetic recovery test.",
            )
            orchestrator = ConversationOrchestrator(store, FakeGateway())

            await orchestrator.handle_bot_message(
                chat_id=BOT_CHAT, message_id=300, text=text
            )

            self.assertIsNotNone(store.get_question("slug:arithmetic-task"))
            task = store.claim_next_task()
            self.assertEqual(task["message_id"], 300)
            self.assertEqual(task["question_key"], "slug:arithmetic-task")

    async def test_disconnect_timeout_is_bounded(self):
        async def disconnect_slowly():
            await asyncio.sleep(1)

        client = SimpleNamespace(disconnect=AsyncMock(side_effect=disconnect_slowly))
        with self.assertRaises(asyncio.TimeoutError):
            await disconnect_bounded(client, timeout_seconds=0.01)

    async def test_provider_fallback_uses_secondary_after_primary_error(self):
        task = {
            "id": 1,
            "question": "Please calculate 2 + 2 and provide the result.",
        }
        good_quota = {"available": True, "five_hour_used_pct": 5, "weekly_used_pct": 7}
        solver = Solver(workspace=Path(tempfile.gettempdir()))
        with (
            patch("core.solver.GPTProvider.solve", new=AsyncMock(side_effect=GPTProviderError("not available"))),
            patch("core.solver.GeminiProvider.solve", new=AsyncMock(return_value="4")) as gemini,
        ):
            answer, provider, _ = await solver.solve(
                task,
                quota_probe=lambda _provider: good_quota,
            )
        self.assertEqual((answer, provider), ("4", "google"))
        gemini.assert_awaited_once()

    async def test_provider_adapters_fail_closed_when_clis_are_missing(self):
        from providers.gemini import GeminiProvider
        from providers.gpt import GPTProvider

        with patch("providers.gpt.shutil.which", return_value=None):
            with self.assertRaises(GPTProviderError):
                await GPTProvider().solve("prompt", effort="medium", deadline_seconds=1)
        with patch("providers.gemini.shutil.which", return_value=None):
            with self.assertRaises(GeminiProviderError):
                await GeminiProvider().solve(
                    "prompt", effort="high", deadline_seconds=1, task_dir=Path(tempfile.gettempdir())
                )

    async def test_cancelling_provider_task_terminates_child_process(self):
        from providers.gpt import GPTProvider

        class FakeProcess:
            returncode = None

            async def communicate(self, _payload):
                await asyncio.sleep(10)

            def kill(self):
                self.returncode = -9

            async def wait(self):
                return self.returncode

        process = FakeProcess()
        with (
            patch("providers.gpt.shutil.which", return_value="/usr/bin/available"),
            patch("providers.gpt.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)),
        ):
            request = asyncio.create_task(
                GPTProvider().solve("prompt", effort="medium", deadline_seconds=30)
            )
            await asyncio.sleep(0)
            request.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request
        self.assertEqual(process.returncode, -9)

    async def test_candidate_answer_requires_independent_correctness_evidence(self):
        from core.verifier import verify_candidate

        question = "Please calculate 2 + 2 and provide the result."
        self.assertTrue(verify_candidate(question, "4").passed)
        self.assertFalse(verify_candidate(question, "5").passed)
        self.assertFalse(verify_candidate("Explain this topic in depth.", "A plausible response").passed)

    async def test_live_submission_authorization_and_duplicate_prevention(self):
        with tempfile.TemporaryDirectory() as td:
            store = new_store(td)
            store.upsert_question(
                "slug:verified",
                BOT_CHAT,
                source_msg_id=10,
                status="UNANSWERED",
                submission_prefix="/answer verified",
            )
            task_id = store.enqueue_task("slug:verified", BOT_CHAT, 10, "A long enough synthetic question.")
            store.claim_next_task()
            answer = "/answer verified 4"
            store.update_question_status("slug:verified", "SOLUTION_VERIFIED", answer=answer)
            store.update_task_status(task_id, "verified", answer=answer, verified=True)
            client = FakeHistoryClient()
            gateway = TelegramGateway(
                client=client,
                policy=TelegramChatPolicy(BOT_CHAT, GROUP_CHAT, -1000000000003),
                owner_id=OWNER_ID,
                store=store,
                dry_run=False,
                allow_graded_submissions=True,
            )
            gateway.resolve_peer = AsyncMock(return_value=object())

            sent = await gateway.submit_answer(
                chat_id=BOT_CHAT,
                reply_target_msg_id=10,
                question_key="slug:verified",
                task_id=task_id,
                answer=answer,
            )
            self.assertIsNotNone(sent)
            with self.assertRaises(PermissionError):
                await gateway.submit_answer(
                    chat_id=BOT_CHAT,
                    reply_target_msg_id=10,
                    question_key="slug:verified",
                    task_id=task_id,
                    answer=answer,
                )
            self.assertEqual(len(client.sent), 1)

    async def test_agent_logs_do_not_echo_sensitive_message_text(self):
        with tempfile.TemporaryDirectory() as td:
            store = new_store(td)
            gateway = TelegramGateway(
                client=FakeHistoryClient(),
                policy=TelegramChatPolicy(BOT_CHAT, GROUP_CHAT, 0),
                owner_id=OWNER_ID,
                store=store,
                dry_run=True,
            )
            with self.assertLogs("tds_agent", level="INFO") as captured:
                await gateway.send_log("[NEW_QUESTION -> SOLVE_AND_SUBMIT] private task title")
            output = "\n".join(captured.output)
            self.assertIn("NEW_QUESTION -> SOLVE_AND_SUBMIT", output)
            self.assertNotIn("private task title", output)

    async def test_encrypted_state_round_trips_and_rejects_tampering(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = new_store(td)
            store.set_agent_state("history_cursor:10", "543")
            store.upsert_question(
                "slug:private-example",
                BOT_CHAT,
                question_text="Synthetic private answer history.",
                status="ANSWER_RECORDED",
                recorded_answer="not-a-real-answer",
                manual_protected=True,
            )
            encrypted = root / "state.enc"
            restored_path = root / "restored.db"
            encrypt_database(root / "lifecycle.db", encrypted, STATE_KEY)
            self.assertNotIn(b"Synthetic private", encrypted.read_bytes())
            decrypt_database(encrypted, restored_path, STATE_KEY)
            restored = LifecycleStore(restored_path)
            self.assertEqual(restored.get_agent_state("history_cursor:10"), "543")
            self.assertTrue(restored.get_question("slug:private-example")["manual_protected"])

            encrypted.write_bytes(encrypted.read_bytes()[:-2] + b"xx")
            with self.assertRaises(StatePersistenceError):
                decrypt_database(encrypted, root / "tampered.db", STATE_KEY)


if __name__ == "__main__":
    unittest.main(verbosity=2)

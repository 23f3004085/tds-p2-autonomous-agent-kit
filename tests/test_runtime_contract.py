"""Mocked Tier 2 runtime contract checks."""

import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from kit.lifecycle_store import LifecycleStore
from kit.telegram_policy import TelegramChatPolicy
from telegram_gateway import TelegramGateway
from telethon.tl.types import Chat, ChatPhotoEmpty, InputPeerChat


class _FakeClient:
    def __init__(self):
        self.logs = Chat(
            id=7000000001,
            title="Private logs",
            photo=ChatPhotoEmpty(),
            participants_count=1,
            date=datetime(2026, 1, 1),
            version=1,
        )

    async def get_dialogs(self):
        return [type("Dialog", (), {"entity": self.logs, "id": -self.logs.id})()]

    def get_input_entity(self, entity):
        return InputPeerChat(entity.id)

    async def send_message(self, chat_id, text, reply_to=None):
        return type("Sent", (), {"id": 999})()

    async def get_participants(self, chat_id):
        return [type("P", (), {"id": 2000000001})()]


class TestRuntimeContract(unittest.IsolatedAsyncioTestCase):
    async def test_dry_run_never_submits_and_marks_verified_only(self):
        with tempfile.TemporaryDirectory() as td:
            store = LifecycleStore(Path(td) / "tasks.db")
            store.initialize()
            store.upsert_question(
                "slug:runtime-test",
                1000000001,
                slug="runtime-test",
                source_msg_id=100,
                status="UNANSWERED",
                submission_prefix="/answer runtime-test",
            )
            task_id = store.enqueue_task(
                "slug:runtime-test",
                1000000001,
                100,
                "Compute 2+2.",
            )
            client = _FakeClient()
            policy = TelegramChatPolicy(1000000001, -1000000000002, -client.logs.id)
            gateway = TelegramGateway(
                client=client,
                policy=policy,
                owner_id=2000000001,
                store=store,
                dry_run=True,
            )
            store.update_question_status(
                    "slug:runtime-test",
                    "SOLUTION_VERIFIED",
                    answer="/answer runtime-test 4",
                )
            sent = await gateway.submit_answer(
                chat_id=1000000001,
                reply_target_msg_id=100,
                question_key="slug:runtime-test",
                task_id=task_id,
                answer="/answer runtime-test 4",
            )
            self.assertIsNone(sent)
            task = store.connect
            with store.connect() as conn:
                row = conn.execute("SELECT status, verified FROM tasks WHERE id=?", (task_id,)).fetchone()
                self.assertEqual(row["status"], "dry_run_verified")
                self.assertEqual(row["verified"], 1)

    async def test_protected_answer_cannot_be_resubmitted(self):
        with tempfile.TemporaryDirectory() as td:
            store = LifecycleStore(Path(td) / "tasks.db")
            store.initialize()
            store.upsert_question(
                "slug:protected",
                1000000001,
                status="ANSWER_RECORDED",
                recorded_answer="420",
                manual_protected=True,
            )
            gateway = TelegramGateway(
                client=_FakeClient(),
                policy=TelegramChatPolicy(1000000001, -1000000000002, -7000000001),
                owner_id=2000000001,
                store=store,
                dry_run=False,
            )
            with self.assertRaises(PermissionError):
                await gateway.submit_answer(
                    chat_id=1000000001,
                    reply_target_msg_id=10,
                    question_key="slug:protected",
                    task_id=1,
                    answer="/answer protected 420",
                )

    def test_missing_external_sandbox_fails_closed(self):
        import shutil
        from sandbox.executor import DockerExecutor, SandboxUnavailable

        async def run():
            if shutil.which("docker") is None:
                with self.assertRaises(SandboxUnavailable):
                    await DockerExecutor().run(["python", "-c", "print(1)"], workdir=Path(tempfile.gettempdir()))

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main(verbosity=2)

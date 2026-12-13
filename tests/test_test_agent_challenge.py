"""Tests for fresh /test_agent challenge extraction and byte-exact hashing."""

import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from telegram_auth import (
    ROOT,
    extract_test_payload,
    git_hash_round_trip,
    run_test_agent,
)


class TestAgentChallengeTests(unittest.TestCase):
    def independent_git_hash(self, payload: str) -> str:
        with tempfile.NamedTemporaryFile(delete=False) as file:
            path = Path(file.name)
            file.write(payload.encode("utf-8"))
        try:
            result = subprocess.run(
                ["git", "hash-object", str(path)],
                check=True,
                capture_output=True,
                text=True,
                cwd=ROOT,
            )
            return result.stdout.strip()
        finally:
            path.unlink(missing_ok=True)

    def test_extracts_exact_practice_task_line_not_hash_instruction(self):
        challenge = (
            "Create a file containing this exact line:\n"
            "Practice task H7V0p6vubP8GMzmG\n"
            "Run `git hash-object <file>` and submit its output."
        )
        self.assertEqual(
            extract_test_payload(challenge),
            "Practice task H7V0p6vubP8GMzmG",
        )

    def test_two_payloads_hash_exact_utf8_bytes_without_newline(self):
        payloads = (
            "Practice task H7V0p6vubP8GMzmG",
            "Practice task 9Fa2KpL4q0Wz",
        )
        hashes = [git_hash_round_trip(payload) for payload in payloads]
        expected = [self.independent_git_hash(payload) for payload in payloads]
        self.assertEqual(hashes, expected)
        self.assertNotEqual(hashes[0], hashes[1])

    def test_payload_with_newline_is_rejected_not_silently_modified(self):
        with self.assertRaises(ValueError):
            git_hash_round_trip("Practice task token\n")


class _ChallengeClient:
    def __init__(self):
        self.messages = [
            SimpleNamespace(id=50, out=False, raw_text="Old challenge\nPractice task OLD"),
        ]
        self.sent_texts = []
        self.next_id = 60

    async def get_messages(self, _bot, limit=30):
        return list(reversed(self.messages[-limit:]))

    async def send_message(self, _bot, text):
        self.next_id += 1
        message = SimpleNamespace(id=self.next_id, out=True, raw_text=text)
        self.messages.append(message)
        self.sent_texts.append(text)
        if text == "/test_agent":
            self.next_id += 1
            self.messages.append(
                SimpleNamespace(
                    id=self.next_id,
                    out=False,
                    raw_text="Write this exact line:\nPractice task FRESH7",
                )
            )
        elif text.startswith("/test_agent "):
            self.next_id += 1
            self.messages.append(
                SimpleNamespace(
                    id=self.next_id,
                    out=False,
                    raw_text="Incorrect hash. Expected a different challenge value.",
                )
            )
        return message


class TestAgentFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_fresh_message_id_and_rejection_stop_after_one_hash(self):
        client = _ChallengeClient()
        with self.assertRaisesRegex(RuntimeError, "stopped without retrying"):
            await run_test_agent(client, object())
        self.assertEqual(client.sent_texts[0], "/test_agent")
        self.assertEqual(len(client.sent_texts), 2)
        self.assertNotIn("OLD", client.sent_texts[1])


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Trusted Telethon gateway for the three-chat allowlist."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Optional

from telethon import TelegramClient
from telethon.tl.types import Message

from kit.telegram_policy import TelegramChatPolicy, contains_secret, scan_text_for_violations
from kit.lifecycle_store import LifecycleStore
from telegram_entities import (
    TelegramEntityResolutionError,
    is_placeholder_chat_id,
    resolve_telegram_entity,
)


class TelegramGateway:
    def __init__(
        self,
        *,
        client: TelegramClient,
        policy: TelegramChatPolicy,
        owner_id: int,
        store: LifecycleStore,
        dry_run: bool,
        allow_graded_submissions: bool = False,
    ) -> None:
        self.client = client
        self.policy = policy
        self.owner_id = owner_id
        self.store = store
        self.dry_run = dry_run
        self.allow_graded_submissions = allow_graded_submissions
        self._resolved_peers: dict[int, object] = {}
        self.logger = logging.getLogger("tds_agent")

    async def resolve_peer(self, chat_id: int) -> object:
        if is_placeholder_chat_id(chat_id):
            raise TelegramEntityResolutionError(f"Placeholder Telegram peer ID is not usable: {chat_id}")
        if chat_id not in self._resolved_peers:
            resolved = await resolve_telegram_entity(self.client, chat_id)
            self._resolved_peers[chat_id] = resolved.input_peer
            self._resolved_peers[resolved.peer_id] = resolved.input_peer
            self._resolved_peers[getattr(resolved.entity, "id", chat_id)] = resolved.input_peer
        return self._resolved_peers[chat_id]

    async def verify_logs_group(self) -> None:
        if not self.policy.logs_group_id or is_placeholder_chat_id(self.policy.logs_group_id):
            return
        peer = await self.resolve_peer(self.policy.logs_group_id)
        participants = await self.client.get_participants(peer)
        self.policy.verify_logs_membership([getattr(p, "id", None) for p in participants], self.owner_id)

    async def send_log(self, text: str) -> Optional[Message]:
        if contains_secret(text):
            text = "[decision log suppressed: secret-shaped content]"
        if scan_text_for_violations(text):
            text = "[decision log suppressed: PII or sensitive path]"
        decision = re.match(r"^\[([A-Z_]+ -> [A-Z_]+)\]", text)
        if decision:
            self.logger.info("Private decision logged: %s", decision.group(1))
        else:
            self.logger.info("Private agent event logged.")
        if not self.policy.logs_group_id or is_placeholder_chat_id(self.policy.logs_group_id):
            return None
        self.policy.validate_log_destination(self.policy.logs_group_id)
        await self.verify_logs_group()
        peer = await self.resolve_peer(self.policy.logs_group_id)
        return await self.client.send_message(peer, text)

    async def send_discovery_command(self, chat_id: int, *, task_group: bool = False) -> Optional[Message]:
        self.policy.validate_task_destination(chat_id)
        command = "/games@bot" if task_group else "/games"
        try:
            peer = await self.resolve_peer(chat_id)
            sent = await self.client.send_message(peer, command)
            self.store.record_discovery_run(chat_id, command, message_id=getattr(sent, "id", None))
            return sent
        except Exception as exc:
            self.store.record_discovery_run(chat_id, command, status="failed", error=str(exc))
            raise

    async def discover_click_button(self, chat_id: int, message_id: int, button_text: str) -> Optional[Message]:
        self.policy.validate_task_destination(chat_id)
        if self.dry_run:
            await self.send_log(f"[DRY-RUN] Would open '{button_text}' in chat {chat_id}.")
            return None
        peer = await self.resolve_peer(chat_id)
        message = await self.client.get_messages(peer, ids=message_id)
        if not message or not getattr(message, "buttons", None):
            raise RuntimeError("Discovery message or inline buttons unavailable")
        rows = await message.get_buttons()
        for row in rows or []:
            buttons = row if isinstance(row, (list, tuple)) else [row]
            for button in buttons:
                if getattr(button, "text", "").strip() == button_text:
                    await button.click()
                    return None
        raise RuntimeError("Requested discovery button not found")

    async def submit_answer(
        self,
        *,
        chat_id: int,
        reply_target_msg_id: int,
        question_key: str,
        task_id: int,
        answer: str,
    ) -> Optional[Message]:
        self.policy.validate_task_destination(chat_id)
        q = self.store.get_question(question_key)
        if q and (q["manual_protected"] or q["status"] in {"ANSWER_RECORDED", "ACCEPTED", "EXPIRED", "CLOSED", "SUBMISSION_PENDING", "SUBMISSION_UNKNOWN"}):
            raise PermissionError("Submission blocked: question already protected or recorded")
        if not q or q["status"] != "SOLUTION_VERIFIED" or q.get("answer") != answer:
            raise PermissionError("Submission blocked: answer lacks matching persisted verification state")
        if contains_secret(answer) or scan_text_for_violations(answer):
            raise PermissionError("Submission blocked: secret or PII violation")

        if self.dry_run:
            self.store.update_task_status(task_id, "dry_run_verified", answer=answer, verified=True)
            await self.send_log(f"[DRY-RUN] Verified answer withheld for {question_key}.")
            return None

        is_test_agent = question_key.startswith("test_agent:")
        if not is_test_agent and not self.allow_graded_submissions:
            self.store.update_task_status(task_id, "awaiting_authorization", answer=answer, verified=True)
            await self.send_log(f"Verified answer for {question_key} was held: graded submissions are disabled.")
            return None

        self.store.update_task_status(task_id, "submission_unknown", answer=answer, verified=True)
        self.store.update_question_status(question_key, "SUBMISSION_UNKNOWN", answer=answer)
        try:
            peer = await self.resolve_peer(chat_id)
            sent = await self.client.send_message(peer, answer, reply_to=reply_target_msg_id)
        except Exception:
            # The request may have reached Telegram even when the response was lost.
            # Keep SUBMISSION_UNKNOWN and never retry automatically.
            await self.send_log(f"Submission outcome is uncertain for {question_key}; manual reconciliation required.")
            raise
        self.store.record_outbound_message(question_key, chat_id, sent.id, task_id)
        self.store.update_task_status(task_id, "submitted", answer=answer, verified=True)
        self.store.update_question_status(question_key, "SUBMISSION_PENDING", answer=answer)
        return sent

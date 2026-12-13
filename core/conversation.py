"""Trusted conversation orchestration and multi-message handling."""

from __future__ import annotations

import asyncio
from typing import Callable, Optional

from kit.lifecycle_store import LifecycleStore
from kit.protocol_classifier import (
    ActionDecision,
    MessageCategory,
    authorise_action,
    classify_message,
    classify_with_ai_fallback,
    compute_content_hash,
    normalize_title_slug,
)


class MessageCoalescer:
    def __init__(self, delay_seconds: float = 1.5) -> None:
        self.delay_seconds = delay_seconds
        self.buffers: dict[tuple[int, int], list[str]] = {}
        self.tasks: dict[tuple[int, int], asyncio.Task] = {}

    def add(self, chat_id: int, message_id: int, text: str, callback: Callable) -> None:
        key = (chat_id, message_id)
        self.buffers.setdefault(key, []).append(text)
        if key in self.tasks:
            self.tasks[key].cancel()
        self.tasks[key] = asyncio.create_task(self._flush(chat_id, key, callback))

    async def _flush(self, chat_id: int, key: tuple[int, int], callback: Callable) -> None:
        await asyncio.sleep(self.delay_seconds)
        parts = self.buffers.pop(key, [])
        self.tasks.pop(key, None)
        await callback(chat_id, key[1], "\n".join(parts))


class ConversationOrchestrator:
    def __init__(self, store: LifecycleStore, gateway, *, ai_classifier=None) -> None:
        self.store = store
        self.gateway = gateway
        self.ai_classifier = ai_classifier
        self.coalescer = MessageCoalescer()

    async def handle_bot_message(
        self,
        *,
        chat_id: int,
        message_id: int,
        text: str,
        buttons=None,
        reply_to_msg_id: Optional[int] = None,
        attachment_path: Optional[str] = None,
    ) -> tuple[ActionDecision, str]:
        existing = self.store.get_message_decision(chat_id, message_id)
        if existing:
            category = MessageCategory(existing["category"])
            question_key = existing.get("question_key")
            replayed = classify_message(
                text,
                reply_to_msg_id=reply_to_msg_id,
                known_questions=self.store.list_questions(),
                known_source_msg_ids=self.store.list_question_source_msg_ids(chat_id),
            )
            if (
                category == MessageCategory.QUESTION_CONTINUATION
                and question_key
            ):
                self.store.append_question_continuation(
                    question_key, chat_id, message_id, text
                )
            elif category == MessageCategory.QUESTION_ALREADY_ANSWERED and question_key:
                self.store.upsert_question(
                    question_key,
                    chat_id,
                    canonical_title=replayed.canonical_title,
                    slug=replayed.slug,
                    source_msg_id=message_id,
                    question_text=text,
                    status="ANSWER_RECORDED",
                    recorded_answer=replayed.recorded_answer,
                    manual_protected=True,
                    submission_prefix=replayed.submission_prefix,
                )
            elif category == MessageCategory.QUESTION_EXPIRED and question_key:
                self.store.upsert_question(
                    question_key,
                    chat_id,
                    canonical_title=replayed.canonical_title,
                    slug=replayed.slug,
                    source_msg_id=message_id,
                    question_text=text,
                    status="EXPIRED",
                )

            decision = ActionDecision(existing["decision"])
            if (
                decision in {ActionDecision.SOLVE_AND_SUBMIT, ActionDecision.SOLVE_AND_RETRY}
                and question_key
            ):
                question = self.store.get_question(question_key)
                if question is None and category in {
                    MessageCategory.NEW_QUESTION,
                    MessageCategory.QUESTION_UPDATE,
                }:
                    self.store.upsert_question(
                        question_key,
                        chat_id,
                        canonical_title=replayed.canonical_title or text.splitlines()[0][:64],
                        slug=replayed.slug,
                        source_msg_id=message_id,
                        question_text=text,
                        status="UNANSWERED",
                        submission_prefix=replayed.submission_prefix,
                    )
                self.store.enqueue_task(
                    question_key,
                    chat_id,
                    message_id,
                    text,
                    allow_retry=decision == ActionDecision.SOLVE_AND_RETRY,
                )
            return ActionDecision(existing["decision"]), existing["explanation"]

        known = self.store.list_questions()
        source_ids = self.store.list_question_source_msg_ids(chat_id)

        parsed = classify_message(
            text,
            buttons=buttons,
            reply_to_msg_id=reply_to_msg_id,
            known_questions=known,
            known_source_msg_ids=source_ids,
        )
        if parsed.category == MessageCategory.UNKNOWN_MESSAGE:
            ch = compute_content_hash(text)
            cached = self.store.get_cached_classification(ch)
            parsed = await classify_with_ai_fallback(
                text,
                ai_classifier=self.ai_classifier,
                cached_result=cached,
                known_questions=known,
                known_source_msg_ids=source_ids,
            )
            if parsed.category != MessageCategory.UNKNOWN_MESSAGE:
                self.store.save_cached_classification(
                    ch,
                    category=parsed.category.value,
                    recommended_action=parsed.recommended_action.value,
                    reason=parsed.ai_reason,
                )

        q = known.get(parsed.question_key) if parsed.question_key else None
        correlated = None
        if parsed.category in {
            MessageCategory.ANSWER_REJECTED,
            MessageCategory.ANSWER_RECORDED,
            MessageCategory.ANSWER_ACCEPTED,
            MessageCategory.ANSWER_FEEDBACK,
        }:
            correlated = self.store.correlate_feedback(
                chat_id,
                parsed.category.value,
                parsed.raw_text,
                reply_to_msg_id=reply_to_msg_id,
                question_key=parsed.question_key,
                retry_allowed=parsed.retry_allowed,
            )

        decision, explanation = authorise_action(parsed, existing_question=q, correlated_question=correlated)
        ch = compute_content_hash(text)
        recorded = self.store.save_message_decision(
            chat_id,
            message_id,
            content_hash=ch,
            category=parsed.category.value,
            decision=decision.value,
            question_key=parsed.question_key,
            explanation=explanation,
            classification_source=parsed.confidence,
        )
        if not recorded:
            return decision, "Duplicate Telegram message ignored; prior decision is already persisted."
        await self.gateway.send_log(f"[{parsed.category.value} -> {decision.value}] {explanation}")

        if parsed.category == MessageCategory.QUESTION_CONTINUATION and parsed.question_key:
            self.store.append_question_continuation(
                parsed.question_key, chat_id, message_id, text
            )

        if parsed.category == MessageCategory.QUESTION_ALREADY_ANSWERED and parsed.question_key:
            self.store.upsert_question(
                parsed.question_key,
                chat_id,
                canonical_title=parsed.canonical_title,
                slug=parsed.slug,
                source_msg_id=message_id,
                question_text=text,
                status="ANSWER_RECORDED",
                recorded_answer=parsed.recorded_answer,
                manual_protected=True,
                submission_prefix=parsed.submission_prefix,
            )

        if parsed.category == MessageCategory.QUESTION_EXPIRED and parsed.question_key:
            self.store.upsert_question(
                parsed.question_key,
                chat_id,
                canonical_title=parsed.canonical_title,
                slug=parsed.slug,
                source_msg_id=message_id,
                question_text=text,
                status="EXPIRED",
            )

        if parsed.category == MessageCategory.QUESTION_LIST:
            for entry in parsed.menu_entries:
                question_key = f"title:{normalize_title_slug(entry.title)}"
                if entry.is_attempted or entry.is_completed or entry.is_graded or entry.is_closed:
                    state = "CLOSED" if entry.is_closed and not entry.is_attempted else (
                        "ACCEPTED" if entry.is_completed or entry.is_graded else "ANSWER_RECORDED"
                    )
                    self.store.upsert_question(
                        question_key,
                        chat_id,
                        canonical_title=entry.title,
                        status=state,
                        recorded_answer=entry.recorded_answer,
                        manual_protected=True,
                    )
                    continue
                if not entry.is_not_attempted or not entry.open_button_text:
                    continue
                existing_entry = self.store.get_question(question_key)
                if existing_entry and existing_entry["status"] not in {"DISCOVERED", "OPENING"}:
                    continue
                self.store.upsert_question(
                    question_key,
                    chat_id,
                    canonical_title=entry.title,
                    status="DISCOVERED",
                )
                await self.gateway.send_log(f"Unattempted Project 2 question discovered: {entry.title}. Opening its official bot prompt.")
                await self.gateway.discover_click_button(chat_id, message_id, entry.open_button_text)
                self.store.update_question_status(question_key, "OPENING")

        if parsed.category in {MessageCategory.NEW_QUESTION, MessageCategory.QUESTION_UPDATE}:
            question_key = parsed.question_key or f"content:{ch[:16]}"
            status = "UNANSWERED"
            self.store.upsert_question(
                question_key,
                chat_id,
                canonical_title=parsed.canonical_title,
                slug=parsed.slug,
                source_msg_id=message_id,
                question_text=text,
                status=status,
                recorded_answer=parsed.recorded_answer,
                manual_protected=parsed.already_answered,
                submission_prefix=parsed.submission_prefix,
            )

        if decision in {ActionDecision.SOLVE_AND_SUBMIT, ActionDecision.SOLVE_AND_RETRY}:
            question_key = parsed.question_key or f"content:{ch[:16]}"
            existing_q = self.store.get_question(question_key)
            if not existing_q:
                self.store.upsert_question(
                    question_key,
                    chat_id,
                    canonical_title=parsed.canonical_title,
                    slug=parsed.slug,
                    source_msg_id=message_id,
                    question_text=text,
                    status="UNANSWERED",
                )
            allow_retry = decision == ActionDecision.SOLVE_AND_RETRY
            task_id = self.store.enqueue_task(
                question_key,
                chat_id,
                message_id,
                text,
                allow_retry=allow_retry,
            )
            if task_id:
                return decision, f"{explanation} Enqueued task {task_id}."
        return decision, explanation

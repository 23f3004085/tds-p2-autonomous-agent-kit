#!/usr/bin/env python3
"""Operational TDS Project 2 Telegram autonomous agent entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import logging
from logging.handlers import RotatingFileHandler
import os
import signal
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError

from kit.lifecycle_store import LifecycleStore
from kit.protocol_classifier import ActionDecision, MessageCategory, classify_message
from kit.telegram_policy import TelegramChatPolicy, authorised_bot_message
from telegram_gateway import TelegramGateway
from core.conversation import ConversationOrchestrator
from core.instance_lock import InstanceLock
from core.owner_commands import OwnerCommandRunner
from core.solver import Solver
from core.verifier import verify_candidate
from telegram_entities import is_placeholder_chat_id, resolve_telegram_entity


ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
WORKSPACE_DIR = ROOT / "workspace"


def load_secrets() -> None:
    for env_file in (
        ROOT / "secrets" / "telegram.env",
        ROOT / "secrets" / "allowed_chats.env",
        ROOT / "secrets" / "providers.env",
        ROOT / "secrets" / "github.env",
        ROOT / "secrets" / "runtime.env",
    ):
        if env_file.exists():
            load_dotenv(env_file, override=False)


def configure_logging() -> logging.Logger:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("tds_agent")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = RotatingFileHandler(
            DATA_DIR / "agent.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        stream = logging.StreamHandler()
        stream.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(stream)
    return logger


def _int_env(name: str) -> int:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Missing required configuration: {name}")
    return int(value)


async def process_task(
    task: dict,
    *,
    store: LifecycleStore,
    gateway: TelegramGateway,
    solver: Solver | None = None,
    test_agent_only: bool = False,
) -> dict:
    """Process one persisted task through solve, verify, and crash-safe submit."""
    if test_agent_only and not str(task.get("question_key") or "").startswith("test_agent:"):
        store.update_task_status(task["id"], "failed", error="blocked_non_test_agent_task")
        return {"ok": False, "reason": "test_agent_only"}
    if store.is_paused():
        return {"ok": False, "reason": "persistent_pause"}
    solver = solver or Solver(workspace=WORKSPACE_DIR, store=store)
    feedback = None
    q = store.get_question(str(task["question_key"]))
    if not q:
        store.update_task_status(task["id"], "failed", error="question_record_missing")
        return {"ok": False, "reason": "question_record_missing"}
    feedback = q.get("feedback")
    if q.get("status") in {"ANSWER_RECORDED", "ACCEPTED", "SUBMISSION_PENDING", "SUBMISSION_UNKNOWN", "EXPIRED", "CLOSED"} or q.get("manual_protected"):
        store.update_task_status(task["id"], "failed", error="protected_question")
        return {"ok": False, "reason": "protected_question"}

    store.update_question_status(str(task["question_key"]), "PROCESSING")
    await gateway.send_log(f"Solving started for task {task['id']} ({task['question_key']}).")
    try:
        answer, provider, model = await solver.solve(task, feedback=feedback)
        q = store.get_question(str(task["question_key"]))
        prefix = q.get("submission_prefix") if q else None
        verification = verify_candidate(str(task["question"]), answer, prefix)
        evidence = "; ".join(verification.evidence)
        store.save_task_solution(
            int(task["id"]),
            answer=answer,
            provider=provider,
            model=model,
            verification_evidence=evidence,
            confidence=verification.confidence,
            verified=verification.passed,
        )
        await gateway.send_log(
            f"Answer generated for task {task['id']} via {provider}/{model}; "
            f"independent verification {'passed' if verification.passed else 'failed'}; "
            f"confidence={verification.confidence:.2f}."
        )
        if not verification.passed:
            store.update_question_status(str(task["question_key"]), "NEEDS_REVIEW", answer=answer)
            await gateway.send_log(
                f"Task {task['id']} requires owner review; no answer was submitted. Evidence: {evidence}"
            )
            return {"ok": False, "reason": "independent_verification_failed", "evidence": evidence}

        store.update_question_status(str(task["question_key"]), "SOLUTION_VERIFIED", answer=answer)
        sent = await gateway.submit_answer(
            chat_id=int(task["chat_id"]),
            reply_target_msg_id=int(q["reply_target_msg_id"] or task["message_id"]) if q else int(task["message_id"]),
            question_key=str(task["question_key"]),
            task_id=int(task["id"]),
            answer=answer,
        )
        if sent is None:
            await gateway.send_log(
                f"Task {task['id']} answer is persisted and was not sent; check dry-run or graded authorization."
            )
        return {"ok": True, "provider": provider, "model": model, "submitted": sent is not None}
    except Exception as exc:
        latest = store.get_question(str(task["question_key"]))
        error = type(exc).__name__ + ": " + str(exc)[:500]
        if latest and latest.get("status") == "SUBMISSION_UNKNOWN":
            await gateway.send_log(
                f"Task {task['id']} submission outcome is uncertain; automatic retry disabled. Manual reconciliation required."
            )
            return {"ok": False, "reason": "submission_unknown"}
        delay = min(300, 10 * (2 ** int(task.get("retry_count") or 0)))
        will_retry = store.defer_task(int(task["id"]), error, delay_seconds=delay)
        if will_retry:
            store.update_question_status(str(task["question_key"]), "UNANSWERED")
            await gateway.send_log(
                f"Task {task['id']} failed safely and is scheduled for retry in {delay}s: {error}"
            )
        else:
            store.update_question_status(str(task["question_key"]), "NEEDS_REVIEW")
            await gateway.send_log(f"Task {task['id']} exhausted retries and needs owner review: {error}")
        return {"ok": False, "reason": str(exc)[:500]}


async def run_agent(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TDS P2 Autonomous Telegram Agent")
    parser.add_argument("--dry-run", action="store_true", help="Never submit answers or tap discovery buttons")
    parser.add_argument("--test-agent-only", action="store_true", help="Permit only ungraded /test_agent integration challenges")
    controls = parser.add_mutually_exclusive_group()
    controls.add_argument("--status", action="store_true", help="Show local persistent agent status")
    controls.add_argument("--pause", action="store_true", help="Persistently pause task processing")
    controls.add_argument("--resume", action="store_true", help="Clear the persistent pause")
    args = parser.parse_args(argv)

    load_secrets()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    os.umask(0o077)
    logger = configure_logging()

    lock = InstanceLock(DATA_DIR / "agent.lock")
    try:
        lock.acquire()
    except (FileExistsError, BlockingIOError):
        print("BLOCKER: another agent instance holds the single-instance lock", file=sys.stderr)
        return 2

    db_path = Path(os.environ.get("TDS_DATABASE_PATH", DATA_DIR / "tasks.db"))
    if not db_path.is_absolute():
        db_path = ROOT / db_path
    store = LifecycleStore(db_path)
    store.initialize()
    if args.status:
        print(f"paused={store.is_paused()}")
        print(f"recent_tasks={store.list_tasks(limit=10)}")
        return 0
    if args.pause or args.resume:
        store.set_paused(bool(args.pause))
        print("paused" if args.pause else "resumed")
        return 0
    store.migrate_non_question_pending()
    store.recover_interrupted()

    try:
        api_id = int(os.environ.get("TELEGRAM_API_ID") or os.environ.get("TG_API_ID") or "0")
        api_hash = os.environ["TELEGRAM_API_HASH"]
        bot_id = _int_env("TDS_BOT_ID")
        p2_group_id = _int_env("TDS_P2_GROUP_ID")
        configured_logs_id = int(os.environ.get("TDS_LOGS_GROUP_ID") or "0")
        owner_id = int(os.environ.get("TDS_OWNER_ID") or os.environ["TG_OWNER_ID"])
    except (KeyError, ValueError, RuntimeError) as exc:
        lock.release()
        print(f"BLOCKER: missing or invalid Telegram configuration: {exc}", file=sys.stderr)
        return 3
    if api_id == 0:
        lock.release()
        print("BLOCKER: TELEGRAM_API_ID is missing or zero", file=sys.stderr)
        return 3
    session_path = ROOT / "secrets" / "telegram.session"
    client = TelegramClient(str(session_path), api_id, api_hash)
    try:
        await client.start()
        bot_resolved = await resolve_telegram_entity(client, "@tdsiitmbot")
        if getattr(bot_resolved.entity, "id", None) != bot_id:
            raise RuntimeError("Configured TDS_BOT_ID does not match @tdsiitmbot")
        p2_resolved = await resolve_telegram_entity(client, p2_group_id)
        logs_resolved = None
        if configured_logs_id and not is_placeholder_chat_id(configured_logs_id):
            logs_resolved = await resolve_telegram_entity(client, configured_logs_id)
    except Exception as exc:
        await client.disconnect()
        lock.release()
        print(f"BLOCKER: Telegram peer configuration could not be resolved: {exc}", file=sys.stderr)
        return 3

    bot_chat_id = bot_resolved.peer_id
    p2_chat_id = p2_resolved.peer_id
    logs_chat_id = logs_resolved.peer_id if logs_resolved else 0
    logs_group_id = logs_chat_id
    policy = TelegramChatPolicy(bot_chat_id, p2_chat_id, logs_chat_id)
    gateway = TelegramGateway(
        client=client,
        policy=policy,
        owner_id=owner_id,
        store=store,
        dry_run=bool(args.dry_run or os.environ.get("TDS_DRY_RUN", "1") != "0"),
        allow_graded_submissions=os.environ.get("TDS_ALLOW_GRADED_SUBMISSIONS", "0").strip() == "1",
    )
    orchestrator = ConversationOrchestrator(store, gateway)
    owner = OwnerCommandRunner(store=store, gateway=gateway, owner_id=owner_id, logs_group_id=logs_group_id)

    question_buffers: dict[int, list[tuple[int, str]]] = {}
    coalesce_tasks: dict[int, asyncio.Task] = {}

    async def flush_question(chat_id: int) -> None:
        await asyncio.sleep(1.5)
        items = question_buffers.pop(chat_id, [])
        coalesce_tasks.pop(chat_id, None)
        if not items:
            return
        message_id = items[0][0]
        text = "\n".join(part for _, part in items)
        try:
            await orchestrator.handle_bot_message(chat_id=chat_id, message_id=message_id, text=text)
        except Exception:
            logger.exception("Question coalescing failed for chat=%s message=%s", chat_id, message_id)

    @client.on(events.NewMessage)
    async def ingress(event):
        if getattr(event, "outgoing", False):
            if logs_group_id and event.chat_id == logs_group_id:
                text = event.raw_text or ""
                await owner.handle(event, text)
            return
        if getattr(event.message, "fwd_from", None):
            return
        if not authorised_bot_message(
            chat_id=event.chat_id,
            sender_id=event.sender_id,
            outgoing=False,
            task_chats=policy.task_chats,
            bot_id=bot_id,
            is_forwarded=bool(getattr(event.message, "fwd_from", None)),
        ):
            return

        text = event.raw_text or ""
        buttons = getattr(event.message, "buttons", None)
        parsed = classify_message(text, buttons=buttons)
        if args.test_agent_only and not (
            "/test_agent" in text.lower()
            or (parsed.question_key or "").startswith("test_agent:")
            or "agent test" in text.lower()
        ):
            return
        if parsed.category in {MessageCategory.NEW_QUESTION, MessageCategory.QUESTION_CONTINUATION, MessageCategory.QUESTION_UPDATE}:
            question_buffers.setdefault(event.chat_id, []).append((event.id, text))
            if len(question_buffers[event.chat_id]) > 50:
                question_buffers[event.chat_id] = question_buffers[event.chat_id][-50:]
            if event.chat_id in coalesce_tasks:
                coalesce_tasks[event.chat_id].cancel()
            coalesce_tasks[event.chat_id] = asyncio.create_task(flush_question(event.chat_id))
        else:
            try:
                await orchestrator.handle_bot_message(
                    chat_id=event.chat_id,
                    message_id=event.id,
                    text=text,
                    buttons=await event.message.get_buttons() if buttons else None,
                    reply_to_msg_id=event.message.reply_to_msg_id,
                )
            except FloodWaitError as exc:
                logger.warning("Flood wait handling message %s: %s seconds", event.id, exc.seconds)
            except Exception:
                logger.exception("Incoming Telegram event processing failed for message=%s", event.id)

    async def discovery_loop() -> None:
        interval = max(60, int(os.environ.get("TDS_DISCOVERY_INTERVAL_SECONDS", "300")))
        while True:
            if not store.is_paused():
                for chat_id, task_group in ((bot_chat_id, False), (p2_chat_id, True)):
                    try:
                        await gateway.send_discovery_command(chat_id, task_group=task_group)
                    except FloodWaitError as exc:
                        logger.warning("Telegram flood wait during discovery; sleeping %s seconds", exc.seconds)
                        await asyncio.sleep(exc.seconds + 1)
                    except (OSError, asyncio.TimeoutError) as exc:
                        logger.warning("Temporary Telegram discovery failure: %s", type(exc).__name__)
            await asyncio.sleep(interval)

    async def task_loop() -> None:
        solver = Solver(workspace=WORKSPACE_DIR)
        while True:
            task = store.claim_next_task()
            if task:
                await process_task(
                    task,
                    store=store,
                    gateway=gateway,
                    solver=solver,
                    test_agent_only=bool(args.test_agent_only),
                )
            else:
                await asyncio.sleep(2)

    async def heartbeat_loop() -> None:
        heartbeat = DATA_DIR / "heartbeat"
        while True:
            heartbeat.write_text(str(int(time.time())), encoding="utf-8")
            await asyncio.sleep(30)

    stop_event = asyncio.Event()

    def stop_signal(*_: object) -> None:
        stop_event.set()

    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, stop_signal)
    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, stop_signal)

    try:
        await gateway.verify_logs_group()
        await gateway.send_log(
            "TDS P2 agent online in "
            + ("DRY-RUN" if gateway.dry_run else "LIVE")
            + " mode. All outbound bot submissions remain fail-closed where state is protected."
        )
        await gateway.send_discovery_command(bot_chat_id)
        if gateway.dry_run:
            await gateway.send_discovery_command(p2_chat_id, task_group=True)

        tasks = [
            asyncio.create_task(discovery_loop()),
            asyncio.create_task(task_loop()),
            asyncio.create_task(heartbeat_loop()),
        ]
        await asyncio.gather(
            client.disconnected,
            stop_event.wait(),
        )
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_value_exceptions=True)
        await client.disconnect()
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(run_agent()))
    except KeyboardInterrupt:
        raise SystemExit(0)

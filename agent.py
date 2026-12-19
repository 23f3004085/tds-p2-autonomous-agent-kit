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
from types import SimpleNamespace

from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession

from kit.lifecycle_store import LifecycleStore
from kit.protocol_classifier import ActionDecision, MessageCategory, classify_message
from kit.telegram_policy import TelegramChatPolicy, authorised_bot_message
from telegram_gateway import TelegramGateway
from core.conversation import ConversationOrchestrator
from core.instance_lock import InstanceLock
from core.owner_commands import OwnerCommandRunner
from core.solver import Solver
from core.verifier import verify_candidate
from history_polling import initialize_history_cursors, poll_history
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


def create_telegram_client(api_id: int, api_hash: str, *, session_string: str | None = None):
    """Prefer a supplied StringSession, retaining the existing local session-file path."""
    token = (session_string if session_string is not None else os.environ.get("TG_SESSION", "")).strip()
    session = StringSession(token) if token else str(ROOT / "secrets" / "telegram.session")
    return TelegramClient(session, api_id, api_hash), bool(token)


async def start_telegram_client(client, *, noninteractive: bool) -> None:
    if not noninteractive:
        await client.start()
        return
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("Telegram session is not authorized; provide TG_SESSION or a valid local session file")


async def verify_telegram_owner(client, owner_id: int) -> None:
    me = await client.get_me()
    if getattr(me, "id", None) != owner_id:
        raise RuntimeError("Authenticated Telegram account does not match configured TDS_OWNER_ID")


async def disconnect_bounded(client, timeout_seconds: float = 10.0) -> None:
    await asyncio.wait_for(client.disconnect(), timeout=max(0.1, timeout_seconds))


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
        error = type(exc).__name__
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


async def run_once(
    *,
    client,
    chats: list[tuple[int, object, bool]],
    bot_id: int,
    store: LifecycleStore,
    gateway: TelegramGateway,
    orchestrator: ConversationOrchestrator,
    solver: Solver,
    max_runtime_seconds: float,
    poll_seconds: float,
    test_agent_only: bool = False,
    owner_chat: tuple[int, object] | None = None,
    owner_id: int | None = None,
    owner_runner: OwnerCommandRunner | None = None,
    process_tasks: bool = True,
) -> dict[str, int]:
    """Poll Telegram history, discover questions, and drain eligible work within a deadline."""
    started = time.monotonic()
    deadline = started + max(1.0, max_runtime_seconds)
    history_chats = [(chat_id, peer) for chat_id, peer, _ in chats]
    cursor_chats = history_chats + ([owner_chat] if owner_chat else [])
    await initialize_history_cursors(client, cursor_chats, store)

    async def handle_history_message(chat_id: int, message) -> None:
        text = getattr(message, "raw_text", "") or ""
        if test_agent_only:
            parsed = classify_message(text)
            if not (
                "/test_agent" in text.lower()
                or (parsed.question_key or "").startswith("test_agent:")
                or "agent test" in text.lower()
            ):
                return
        buttons = getattr(message, "buttons", None)
        if buttons and hasattr(message, "get_buttons"):
            buttons = await message.get_buttons()
        await orchestrator.handle_bot_message(
            chat_id=chat_id,
            message_id=int(message.id),
            text=text,
            buttons=buttons,
            reply_to_msg_id=getattr(message, "reply_to_msg_id", None),
        )

    async def handle_owner_message(chat_id: int, message) -> None:
        if owner_runner is None:
            return
        event = SimpleNamespace(chat_id=chat_id, sender_id=getattr(message, "sender_id", None), message=message)
        await owner_runner.handle(event, getattr(message, "raw_text", "") or "")

    history_count = await poll_history(
        client,
        history_chats,
        store,
        bot_id=bot_id,
        on_message=handle_history_message,
    )
    if owner_chat and owner_id is not None:
        history_count += await poll_history(
            client,
            [owner_chat],
            store,
            bot_id=owner_id,
            on_message=handle_owner_message,
            include_outgoing=True,
        )

    if not store.is_paused():
        for chat_id, _, task_group in chats:
            if time.monotonic() >= deadline:
                break
            await gateway.send_discovery_command(chat_id, task_group=task_group)

        poll_deadline = min(deadline, time.monotonic() + max(0.0, poll_seconds))
        while time.monotonic() < poll_deadline:
            history_count += await poll_history(
                client,
                history_chats,
                store,
                bot_id=bot_id,
                on_message=handle_history_message,
            )
            if owner_chat and owner_id is not None:
                history_count += await poll_history(
                    client,
                    [owner_chat],
                    store,
                    bot_id=owner_id,
                    on_message=handle_owner_message,
                    include_outgoing=True,
                )
            await asyncio.sleep(min(1.0, max(0.0, poll_deadline - time.monotonic())))

    processed_tasks = 0
    failed_tasks = 0
    while process_tasks and not store.is_paused() and time.monotonic() < deadline:
        task = store.claim_next_task()
        if not task:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            break
        result = await asyncio.wait_for(
            process_task(
                task,
                store=store,
                gateway=gateway,
                solver=solver,
                test_agent_only=test_agent_only,
            ),
            timeout=remaining,
        )
        processed_tasks += 1
        failed_tasks += int(not result.get("ok"))

    return {"messages": history_count, "tasks": processed_tasks, "failed_tasks": failed_tasks}


async def run_once_bounded(**kwargs) -> dict[str, int]:
    timeout = max(0.1, float(kwargs["max_runtime_seconds"]))
    return await asyncio.wait_for(run_once(**kwargs), timeout=timeout)


async def run_agent(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TDS P2 Autonomous Telegram Agent")
    parser.add_argument("--dry-run", action="store_true", help="Never submit answers or tap discovery buttons")
    parser.add_argument("--test-agent-only", action="store_true", help="Permit only ungraded /test_agent integration challenges")
    parser.add_argument("--once", action="store_true", help="Poll recent Telegram history and exit after bounded processing")
    parser.add_argument("--poll-only", action="store_true", help="Poll and discover questions without processing queued tasks")
    parser.add_argument(
        "--once-timeout-seconds",
        type=int,
        default=int(os.environ.get("TDS_ONCE_MAX_RUNTIME_SECONDS", "480")),
        help="Maximum runtime for --once (default: 480 seconds)",
    )
    controls = parser.add_mutually_exclusive_group()
    controls.add_argument("--status", action="store_true", help="Show local persistent agent status")
    controls.add_argument("--pause", action="store_true", help="Persistently pause task processing")
    controls.add_argument("--resume", action="store_true", help="Clear the persistent pause")
    args = parser.parse_args(argv)
    if args.once_timeout_seconds < 30 or args.once_timeout_seconds > 3600:
        parser.error("--once-timeout-seconds must be between 30 and 3600")
    if args.poll_only and not args.once:
        parser.error("--poll-only requires --once")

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
    recovered = store.recover_orphaned_questions()
    if recovered:
        logger.info("Recovered %s unanswered question(s) interrupted before task enqueue.", len(recovered))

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
    client, has_string_session = create_telegram_client(api_id, api_hash)
    try:
        noninteractive = has_string_session or os.environ.get("TDS_NONINTERACTIVE", "0") == "1"
        await start_telegram_client(client, noninteractive=noninteractive)
        await verify_telegram_owner(client, owner_id)
        bot_resolved = await resolve_telegram_entity(client, "@tdsiitmbot")
        if getattr(bot_resolved.entity, "id", None) != bot_id:
            raise RuntimeError("Configured TDS_BOT_ID does not match @tdsiitmbot")
        p2_resolved = await resolve_telegram_entity(client, p2_group_id)
        logs_resolved = None
        if configured_logs_id and not is_placeholder_chat_id(configured_logs_id):
            logs_resolved = await resolve_telegram_entity(client, configured_logs_id)
    except Exception as exc:
        try:
            await disconnect_bounded(client)
        except Exception as disconnect_exc:
            print(f"BLOCKER: Telegram disconnect failed: {type(disconnect_exc).__name__}", file=sys.stderr)
        finally:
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
        if args.once:
            return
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
        solver = Solver(workspace=WORKSPACE_DIR, store=store)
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
        if args.once:
            try:
                summary = await run_once_bounded(
                    client=client,
                    chats=[
                        (bot_chat_id, bot_resolved.input_peer, False),
                        (p2_chat_id, p2_resolved.input_peer, True),
                    ],
                    bot_id=bot_id,
                    store=store,
                    gateway=gateway,
                    orchestrator=orchestrator,
                    solver=Solver(workspace=WORKSPACE_DIR, store=store),
                    max_runtime_seconds=args.once_timeout_seconds,
                    poll_seconds=float(os.environ.get("TDS_ONCE_POLL_SECONDS", "15")),
                    test_agent_only=bool(args.test_agent_only),
                    owner_chat=(logs_chat_id, logs_resolved.input_peer) if logs_resolved else None,
                    owner_id=owner_id,
                    owner_runner=owner,
                    process_tasks=not args.poll_only,
                )
                await gateway.send_log(
                    f"One-shot run completed: {summary['messages']} new Telegram messages processed; "
                    f"{summary['tasks']} tasks handled; {summary['failed_tasks']} task failures."
                )
                return 5 if summary["failed_tasks"] else 0
            except Exception as exc:
                logger.error("One-shot execution failed: %s", type(exc).__name__)
                return 4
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
        tasks.extend(coalesce_tasks.values())
        for task in tasks:
            task.cancel()
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=10,
            )
        except asyncio.TimeoutError:
            logger.error("Background worker shutdown exceeded its ten-second deadline")
        return 0
    finally:
        try:
            await disconnect_bounded(client)
        except Exception as exc:
            logger.error("Telegram disconnect did not complete: %s", type(exc).__name__)
        finally:
            lock.release()


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(run_agent()))
    except KeyboardInterrupt:
        raise SystemExit(0)

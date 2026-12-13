#!/usr/bin/env python3
"""Interactive Telethon login and test-only Telegram bot verification."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession
from telegram_entities import is_placeholder_chat_id, resolve_telegram_entity


ROOT = Path(__file__).resolve().parent
SESSION_DIR = ROOT / "secrets"
SESSION_PATH = SESSION_DIR / "telegram.session"
BOT_USERNAME = "@tdsiitmbot"


def load_config() -> None:
    for path in (ROOT / ".env", ROOT / ".env.local", ROOT / ".env.local.draft"):
        if path.exists():
            load_dotenv(path, override=False)
    for path in (
        SESSION_DIR / "telegram.env",
        SESSION_DIR / "allowed_chats.env",
        SESSION_DIR / "github.env",
        SESSION_DIR / "runtime.env",
    ):
        if path.exists():
            load_dotenv(path, override=False)


def require_api_credentials() -> tuple[int, str]:
    api_id = os.environ.get("TELEGRAM_API_ID")
    api_hash = os.environ.get("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        raise RuntimeError(
            "Missing TELEGRAM_API_ID or TELEGRAM_API_HASH. Put them in a local .env or "
            "secrets/telegram.env (both are gitignored); do not paste them into chat."
        )
    try:
        return int(api_id), api_hash
    except ValueError as exc:
        raise RuntimeError("TELEGRAM_API_ID must be an integer") from exc


async def authenticate(phone: str | None) -> TelegramClient:
    api_id, api_hash = require_api_credentials()
    SESSION_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    client = TelegramClient(str(SESSION_PATH), api_id, api_hash)

    await client.connect()
    if await client.is_user_authorized():
        return client

    def phone_prompt() -> str:
        if phone:
            return phone
        return input("Telegram phone number (international format, e.g. +91...): ").strip()

    def code_prompt() -> str:
        return getpass.getpass("Telegram OTP (hidden input): ").strip()

    def password_prompt() -> str:
        return getpass.getpass("Telegram 2FA password (hidden input): ").strip()

    await client.start(
        phone=phone_prompt,
        code_callback=code_prompt,
        password=password_prompt,
    )
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("Telegram authentication did not complete")
    return client


def redact(text: str) -> str:
    out = text
    for name in (
        "TELEGRAM_API_HASH",
        "GITHUB_CREATE_TOKEN",
        "GITHUB_WRITE_TOKEN",
    ):
        value = os.environ.get(name)
        if value:
            out = out.replace(value, "[REDACTED]")
    return out


def write_string_session(path: Path, session_string: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=".telegram-string-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(session_string)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        temporary.unlink(missing_ok=True)


async def send_and_show_response(client: TelegramClient, bot, command: str) -> None:
    latest = await client.get_messages(bot, limit=1)
    last_id = latest[0].id if latest else 0
    await client.send_message(bot, command)
    print(f"Sent {command}; waiting for the bot response...")
    deadline = asyncio.get_running_loop().time() + 15
    shown: set[int] = set()
    while asyncio.get_running_loop().time() < deadline:
        messages = await client.get_messages(bot, limit=10)
        responses = [
            message
            for message in reversed(messages)
            if message.id > last_id and not getattr(message, "out", False) and message.id not in shown
        ]
        for message in responses:
            text = getattr(message, "raw_text", None) or ""
            if text:
                print(redact(text))
                shown.add(message.id)
        if responses:
            return
        await asyncio.sleep(0.5)
    print(f"No incoming response observed for {command} within 15 seconds.")


def extract_test_payload(text: str) -> str | None:
    lines = (text or "").splitlines()
    practice_lines = [
        match.group(1)
        for line in lines
        if (match := re.fullmatch(r"[ \t]*(Practice task[ \t]+[A-Za-z0-9_-]+)[ \t]*", line))
    ]
    if len(practice_lines) == 1:
        return practice_lines[0]
    if len(practice_lines) > 1:
        raise ValueError("Challenge message contains multiple Practice task lines")

    marker = re.compile(
        r"(?:exact(?:ly)?\s+line|following\s+line|line\s+to\s+(?:write|hash))\s*[:：]?\s*",
        re.I,
    )
    match = marker.search(text or "")
    if match:
        remainder = (text or "")[match.end():]
        for line in remainder.splitlines():
            candidate = line.strip()
            if not candidate or candidate.startswith("```"):
                continue
            if len(candidate) >= 2 and candidate[0] == candidate[-1] == "`":
                candidate = candidate[1:-1]
            if candidate:
                return candidate
    return None


def git_hash_round_trip(payload: str) -> str:
    if not payload or "\n" in payload or "\r" in payload:
        raise ValueError("Challenge payload must be one exact, non-empty line")
    with tempfile.NamedTemporaryFile(prefix="tds-test-agent-", suffix=".txt", delete=False) as file:
        path = Path(file.name)
        file.write(payload.encode("utf-8"))
    try:
        proc = subprocess.run(
            ["git", "hash-object", str(path)],
            check=True,
            capture_output=True,
            text=True,
            cwd=ROOT,
        )
        digest = proc.stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{40,64}", digest):
            raise RuntimeError("git hash-object returned an invalid object ID")
        return digest
    finally:
        path.unlink(missing_ok=True)


async def _new_incoming_messages(client: TelegramClient, bot, after_id: int) -> list:
    messages = await client.get_messages(bot, limit=30)
    return [
        message
        for message in reversed(messages)
        if message.id > after_id and not getattr(message, "out", False)
    ]


async def _wait_for_challenge(
    client: TelegramClient,
    bot,
    *,
    after_id: int,
    deadline: float,
) -> tuple[object, str]:
    while time.monotonic() < deadline:
        messages = await _new_incoming_messages(client, bot, after_id)
        for message in reversed(messages):
            payload = extract_test_payload(getattr(message, "raw_text", "") or "")
            if payload is not None:
                return message, payload
        await asyncio.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    raise TimeoutError("No fresh /test_agent challenge with an exact payload arrived before the 10-minute deadline")


def _is_rejection(text: str) -> bool:
    return bool(
        re.search(
            r"\b(?:incorrect|wrong|rejected|not accepted|not correct|does not match|doesn't match|invalid|try again|expected)\b",
            text,
            re.I,
        )
    )


def _is_acceptance(text: str) -> bool:
    return bool(re.search(r"\b(?:accepted|correct|success|verified|full marks|hash matches)\b", text, re.I))


async def _wait_for_test_result(
    client: TelegramClient,
    bot,
    *,
    after_id: int,
    deadline: float,
) -> tuple[str, str] | None:
    seen: set[int] = set()
    while time.monotonic() < deadline:
        messages = await _new_incoming_messages(client, bot, after_id)
        for message in messages:
            if message.id in seen:
                continue
            seen.add(message.id)
            text = getattr(message, "raw_text", "") or ""
            if _is_rejection(text):
                return "rejected", text
            if _is_acceptance(text):
                return "accepted", text
        await asyncio.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    return None


async def run_test_agent(client: TelegramClient, bot) -> tuple[str, str, str]:
    """Run one fresh challenge, submit exactly once, and require explicit acceptance."""
    deadline = time.monotonic() + 600
    latest = await client.get_messages(bot, limit=1)
    baseline_id = latest[0].id if latest else 0
    sent = await client.send_message(bot, "/test_agent")
    print(f"Sent /test_agent; command message id={sent.id}")

    challenge, payload = await _wait_for_challenge(
        client,
        bot,
        after_id=max(baseline_id, sent.id),
        deadline=deadline,
    )
    if time.monotonic() >= deadline:
        raise TimeoutError("The /test_agent challenge expired before hashing")
    digest = git_hash_round_trip(payload)
    if time.monotonic() >= deadline:
        raise TimeoutError("The /test_agent challenge expired before hash submission")
    print(f"Challenge message id={challenge.id}")
    print(f"Challenge payload: {payload}")
    print(f"Generated hash: {digest}")

    answer = await client.send_message(bot, f"/test_agent {digest}")
    print(f"Submitted hash once; answer message id={answer.id}")
    result = await _wait_for_test_result(
        client,
        bot,
        after_id=answer.id,
        deadline=deadline,
    )
    if result is None:
        raise TimeoutError("No explicit bot acceptance or rejection arrived before the 10-minute deadline")
    status, response = result
    print(f"Bot {status} response: {redact(response)}")
    if status != "accepted":
        raise RuntimeError("Bot rejected the /test_agent hash; stopped without retrying")
    return payload, digest, response


async def run_commands(
    client: TelegramClient,
    bot,
    *,
    send_start: bool,
    send_games: bool,
    test_agent: bool,
) -> None:
    if send_start:
        await send_and_show_response(client, bot, "/start")
    if send_games:
        await send_and_show_response(client, bot, "/games")

    if test_agent:
        await run_test_agent(client, bot)


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Secure local Telethon login and Telegram bot verification")
    parser.add_argument("--phone", help="Phone number in international format")
    parser.add_argument("--start", action="store_true", help="Send /start to @tdsiitmbot")
    parser.add_argument("--games", action="store_true", help="Send /games to @tdsiitmbot")
    parser.add_argument("--test-agent", action="store_true", help="Run the ungraded /test_agent git hash round-trip")
    parser.add_argument(
        "--export-string-session",
        nargs="?",
        const=str(SESSION_DIR / "telegram.string"),
        type=Path,
        help="Write the authenticated StringSession to a mode-0600 file (default: secrets/telegram.string)",
    )
    args = parser.parse_args(argv)

    load_config()
    try:
        client = await authenticate(args.phone)
        me = await client.get_me()
        bot = await client.get_entity(BOT_USERNAME)
        print(f"Authenticated Telegram account id={me.id}")
        print(f"Verified bot {BOT_USERNAME} id={bot.id}")
        configured_bot = os.environ.get("TDS_BOT_ID")
        if configured_bot and int(configured_bot) != bot.id:
            raise RuntimeError(
                f"Configured TDS_BOT_ID={configured_bot} does not match @tdsiitmbot id={bot.id}"
            )
        owner_id = os.environ.get("TDS_OWNER_ID")
        if owner_id and int(owner_id) != me.id:
            raise RuntimeError(
                f"Configured TDS_OWNER_ID={owner_id} does not match authenticated account id={me.id}"
            )
        p2_group_id = os.environ.get("TDS_P2_GROUP_ID")
        bot_peer = await client.get_input_entity(bot)
        if p2_group_id:
            dialogs = await client.get_dialogs()
            p2 = await resolve_telegram_entity(client, p2_group_id, dialogs=dialogs)
            print(f"Verified Project 2 peer: type={type(p2.entity).__name__} dialog_id={p2.peer_id}")
        logs_group_id = os.environ.get("TDS_LOGS_GROUP_ID")
        if logs_group_id and not is_placeholder_chat_id(logs_group_id):
            logs = await resolve_telegram_entity(client, logs_group_id)
            participants = await client.get_participants(logs.input_peer)
            if len(participants) != 1 or participants[0].id != me.id:
                raise RuntimeError(
                    "TDS_LOGS_GROUP_ID is not a verified one-member logs group for this account"
                )
        await run_commands(
            client,
            bot_peer,
            send_start=args.start,
            send_games=args.games,
            test_agent=args.test_agent,
        )
        string_session = StringSession.save(client.session) if args.export_string_session else None
        if string_session:
            write_string_session(args.export_string_session, string_session)
        await client.disconnect()
        os.chmod(SESSION_PATH, 0o600)
        print(f"Persisted secure Telethon session at {SESSION_PATH}")
        if string_session:
            print(f"StringSession exported to {args.export_string_session} with mode 0600.")
        return 0
    except Exception as exc:
        print(f"BLOCKER: {type(exc).__name__}: {exc}")
        return 3


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

#!/usr/bin/env python3
"""Interactive Telegram ID discovery and allowed-chat configuration."""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
from typing import Iterable

from telegram_auth import authenticate, load_config
from telegram_entities import (
    TelegramEntityResolutionError,
    is_placeholder_chat_id,
    resolve_telegram_entity,
)


ROOT = Path(__file__).resolve().parent
SECRETS_DIR = ROOT / "secrets"
ALLOWED_CHATS_FILE = SECRETS_DIR / "allowed_chats.env"
BOT_USERNAME = "@tdsiitmbot"


def dialog_type(dialog) -> str:
    entity = dialog.entity
    cls = entity.__class__.__name__.lower()
    if "channel" in cls:
        if getattr(entity, "broadcast", False):
            return "channel"
        return "supergroup"
    if "chat" in cls:
        return "group"
    if "user" in cls:
        if getattr(entity, "bot", False):
            return "bot"
        return "personal"
    return cls or "unknown"


def dialog_name(dialog) -> str:
    entity = dialog.entity
    return (
        getattr(entity, "title", None)
        or " ".join(
            part
            for part in (
                getattr(entity, "first_name", None),
                getattr(entity, "last_name", None),
            )
            if part
        ).strip()
        or getattr(entity, "username", None)
        or "(unnamed)"
    )


def find_project_group(dialogs: Iterable) -> object | None:
    candidates = []
    for dialog in dialogs:
        name = dialog_name(dialog)
        kind = dialog_type(dialog)
        if kind not in {"group", "supergroup"}:
            continue
        lowered = name.lower()
        if any(marker in lowered for marker in ("project 2", "project2", " p2 ", "tds p2")):
            candidates.append(dialog)
    return candidates[0] if len(candidates) == 1 else None


def find_logs_group(dialogs: Iterable) -> object | None:
    candidates = []
    for dialog in dialogs:
        name = dialog_name(dialog)
        kind = dialog_type(dialog)
        if kind not in {"group", "supergroup"}:
            continue
        lowered = name.lower()
        if any(marker in lowered for marker in ("tds p2 agent logs", "agent logs", "tds logs", "logging")):
            candidates.append(dialog)
    return candidates[0] if len(candidates) == 1 else None


def confirm(message: str, *, default_no: bool = True) -> bool:
    suffix = "[y/N]" if default_no else "[Y/n]"
    reply = input(f"{message} {suffix}: ").strip().lower()
    if not reply:
        return not default_no
    return reply in {"y", "yes"}


def read_allowed_chats() -> dict[str, str]:
    values: dict[str, str] = {}
    if not ALLOWED_CHATS_FILE.exists():
        return values
    for raw in ALLOWED_CHATS_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def write_allowed_chats(discovered: dict[str, str], *, overwrite_existing: bool = False) -> None:
    SECRETS_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    existing = read_allowed_chats()
    lines = []
    other_keys = {}

    if ALLOWED_CHATS_FILE.exists():
        for raw in ALLOWED_CHATS_FILE.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            other_keys[key.strip()] = value.strip()

    for key, value in discovered.items():
        if key in existing and existing[key] != value:
            if not overwrite_existing:
                continue
            if not confirm(
                f"Existing {key}={existing[key]} differs from discovered {value}. Overwrite?",
                default_no=True,
            ):
                continue
        other_keys[key] = value

    lines = [f"{key}={value}" for key, value in other_keys.items()]
    ALLOWED_CHATS_FILE.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    os.chmod(ALLOWED_CHATS_FILE, 0o600)


async def discover(phone: str | None, *, write: bool) -> int:
    load_config()
    client = await authenticate(phone)
    try:
        me = await client.get_me()
        bot = await client.get_entity(BOT_USERNAME)
        dialogs = await client.get_dialogs()

        bot_id = getattr(bot, "id", None)
        existing = read_allowed_chats()
        project = None
        configured_project = existing.get("TDS_P2_GROUP_ID")
        if configured_project and not is_placeholder_chat_id(configured_project):
            try:
                resolved_project = await resolve_telegram_entity(
                    client, configured_project, dialogs=dialogs
                )
                candidate = next(
                    (
                        dialog
                        for dialog in dialogs
                        if getattr(dialog.entity, "id", None) == getattr(resolved_project.entity, "id", None)
                    ),
                    None,
                )
                if candidate and dialog_type(candidate) in {"group", "supergroup"}:
                    project = candidate
            except TelegramEntityResolutionError:
                project = None
        if project is None:
            project = find_project_group(dialogs)
        logs = find_logs_group(dialogs)

        print("\nTelegram ID discovery")
        print("-" * 72)
        print(f"{'Purpose':24} {'Name':28} {'Type':12} {'Numeric ID':12}")
        print("-" * 72)
        print(f"{'Personal account':24} {getattr(me, 'first_name', 'Personal account')[:28]:28} {'personal':12} {me.id:12}")
        bot_dialog = next((d for d in dialogs if d.entity.id == bot_id), None)
        bot_name = dialog_name(bot_dialog) if bot_dialog else (getattr(bot, "username", None) or BOT_USERNAME)
        print(f"{BOT_USERNAME:24} {bot_name[:28]:28} {'bot':12} {bot_id:12}")
        if project:
            print(f"{'Project 2 group':24} {dialog_name(project)[:28]:28} {dialog_type(project):12} {project.entity.id:12}")
        else:
            print(f"{'Project 2 group':24} {'NOT FOUND':28} {'':12} {'':12}")
        if logs:
            print(f"{'Private logs group':24} {dialog_name(logs)[:28]:28} {dialog_type(logs):12} {logs.entity.id:12}")
        else:
            print(f"{'Private logs group':24} {'NOT FOUND':28} {'':12} {'':12}")
        print("-" * 72)

        print("\nDialogs")
        print("-" * 72)
        print(f"{'Name':42} {'Type':12} {'Numeric ID':12}")
        print("-" * 72)
        for dialog in dialogs:
            print(f"{dialog_name(dialog)[:42]:42} {dialog_type(dialog):12} {dialog.entity.id:12}")

        discovered: dict[str, str] = {
            "TDS_OWNER_ID": str(me.id),
            "TDS_BOT_ID": str(bot_id),
        }
        if project:
            discovered["TDS_P2_GROUP_ID"] = str(project.entity.id)
        configured_logs = existing.get("TDS_LOGS_GROUP_ID")
        if configured_logs and not is_placeholder_chat_id(configured_logs):
            try:
                configured_logs_entity = await resolve_telegram_entity(
                    client, configured_logs, dialogs=dialogs
                )
                configured_logs_dialog = next(
                    (
                        dialog
                        for dialog in dialogs
                        if getattr(dialog.entity, "id", None)
                        == getattr(configured_logs_entity.entity, "id", None)
                    ),
                    None,
                )
                if not configured_logs_dialog or dialog_type(configured_logs_dialog) not in {"group", "supergroup"}:
                    raise TelegramEntityResolutionError("configured logs peer is not a group")
                participants = await client.get_participants(configured_logs_entity.input_peer)
                if len(participants) == 1 and participants[0].id == me.id:
                    discovered["TDS_LOGS_GROUP_ID"] = str(configured_logs_entity.peer_id)
                else:
                    print(
                        "\nConfigured private logs group rejected: it must contain exactly the authenticated owner account."
                    )
            except TelegramEntityResolutionError as exc:
                print(f"\nConfigured logs group was not accessed: {exc}")
        elif logs and not configured_logs:
            print(
                "\nA logs-group candidate exists, but no real TDS_LOGS_GROUP_ID is configured; "
                "it will not be written automatically."
            )

        configured = {}
        for key in ("TDS_OWNER_ID", "TDS_BOT_ID", "TDS_P2_GROUP_ID", "TDS_LOGS_GROUP_ID"):
            if key in existing:
                try:
                    if key == "TDS_OWNER_ID":
                        if int(existing[key]) != me.id:
                            raise TelegramEntityResolutionError("owner ID mismatch")
                        entity = me
                    elif key == "TDS_BOT_ID":
                        if int(existing[key]) != bot_id:
                            raise TelegramEntityResolutionError("bot ID mismatch")
                        entity = bot
                    elif is_placeholder_chat_id(existing[key]):
                        raise TelegramEntityResolutionError("placeholder ID")
                    else:
                        entity = (
                            await resolve_telegram_entity(client, existing[key], dialogs=dialogs)
                        ).entity
                    configured[key] = f"{getattr(entity, 'title', getattr(entity, 'first_name', 'verified'))} ({existing[key]})"
                except Exception:
                    configured[key] = f"INVALID OR INACCESSIBLE ({existing[key]})"

        if configured:
            print("\nExisting configuration verification")
            for key, result in configured.items():
                print(f"{key}: {result}")

        if write:
            if not confirm(
                f"Write verified discovered values to {ALLOWED_CHATS_FILE.relative_to(ROOT)}?",
                default_no=True,
            ):
                print("No values written.")
            else:
                write_allowed_chats(discovered, overwrite_existing=True)
                print(f"Updated {ALLOWED_CHATS_FILE}")
        else:
            print("\nUse --write to offer verified values for secrets/allowed_chats.env.")
        return 0
    finally:
        await client.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(description="Discover Telegram IDs and configure the TDS agent")
    sub = parser.add_subparsers(dest="command", required=True)
    discover_parser = sub.add_parser("discover", help="Authenticate and list Telegram dialogs and IDs")
    discover_parser.add_argument("--phone", help="Phone number in international format")
    discover_parser.add_argument("--write", action="store_true", help="Offer to write discovered values")
    args = parser.parse_args()
    if args.command == "discover":
        try:
            return asyncio.run(discover(args.phone, write=args.write))
        except Exception as exc:
            print(f"BLOCKER: {type(exc).__name__}: {exc}")
            return 3
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

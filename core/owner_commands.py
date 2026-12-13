"""Authenticated owner command runner."""

from __future__ import annotations

from kit.telegram_policy import authorised_owner_command, VALID_OWNER_COMMANDS
from kit.lifecycle_store import LifecycleStore


class OwnerCommandRunner:
    def __init__(self, *, store: LifecycleStore, gateway, owner_id: int, logs_group_id: int) -> None:
        self.store = store
        self.gateway = gateway
        self.owner_id = owner_id
        self.logs_group_id = logs_group_id

    async def handle(self, event, text: str) -> bool:
        chat_id = event.chat_id
        sender_id = getattr(event, "sender_id", None)
        if hasattr(sender_id, "value"):
            sender_id = sender_id.value
        if not authorised_owner_command(
            chat_id=chat_id,
            sender_id=sender_id,
            owner_id=self.owner_id,
            logs_group_id=self.logs_group_id,
            text=text,
            is_forwarded=bool(getattr(event.message, "fwd_from", None)),
            via_bot_id=getattr(event.message, "via_bot_id", None),
        ):
            return False

        command = text.strip().split()[0].lower()
        if command == "!stop":
            self.store.set_paused(True)
            await self.gateway.send_log("Persistent pause enabled. Active task submission and discovery are blocked.")
        elif command == "!resume":
            self.store.set_paused(False)
            await self.gateway.send_log("Persistent pause disabled. Normal scheduling may resume.")
        elif command == "!status":
            await self.gateway.send_log("Agent status: " + ("PAUSED" if self.store.is_paused() else "RUNNING"))
        elif command == "!health":
            await self.gateway.send_log("Health: SQLite and chat policy initialized; provider/sandbox availability checked at task time.")
        elif command in VALID_OWNER_COMMANDS:
            await self.gateway.send_log(f"Owner command {command} acknowledged. No live mutation performed unless explicitly implemented by the command.")
        else:
            await self.gateway.send_log("Unknown owner command; no action taken.")
        return True

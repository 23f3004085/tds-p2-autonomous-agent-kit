"""Bounded, ordered Telegram history polling with durable per-chat cursors."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import Any


def cursor_key(chat_id: int) -> str:
    return f"history_cursor:{chat_id}"


async def initialize_history_cursors(client: Any, chats: Iterable[tuple[int, Any]], store: Any) -> None:
    """Start new deployments at the current history tail rather than replaying old questions."""
    for chat_id, peer in chats:
        if store.get_agent_state(cursor_key(chat_id)) is not None:
            continue
        latest = await client.get_messages(peer, limit=1)
        message_id = max((int(message.id) for message in latest or []), default=0)
        store.set_agent_state(cursor_key(chat_id), str(message_id))


async def poll_history(
    client: Any,
    chats: Iterable[tuple[int, Any]],
    store: Any,
    *,
    bot_id: int,
    on_message: Callable[[int, Any], Awaitable[None]],
    page_size: int = 500,
    include_outgoing: bool = False,
) -> int:
    """Process newly arrived bot messages in ascending ID order and checkpoint each result."""
    processed = 0
    for chat_id, peer in chats:
        key = cursor_key(chat_id)
        cursor = int(store.get_agent_state(key, "0") or "0")
        while True:
            messages = await _messages_after(client, peer, cursor, page_size)
            if not messages:
                break
            for message in sorted(messages, key=lambda item: int(item.id)):
                message_id = int(message.id)
                if message_id <= cursor:
                    continue
                if (
                    bool(getattr(message, "out", False)) == include_outgoing
                    and not getattr(message, "fwd_from", None)
                    and getattr(message, "sender_id", None) == bot_id
                ):
                    await on_message(chat_id, message)
                    processed += 1
                cursor = message_id
                store.set_agent_state(key, str(cursor))
            if len(messages) < page_size:
                break
    return processed


async def _messages_after(client: Any, peer: Any, cursor: int, limit: int) -> list[Any]:
    if hasattr(client, "iter_messages"):
        result = client.iter_messages(peer, min_id=cursor, reverse=True, limit=limit)
        messages = [message async for message in result]
    else:
        messages = await client.get_messages(peer, limit=limit)
    return [message for message in messages if int(message.id) > cursor]

"""Telegram entity resolution that never guesses a peer type from numeric IDs."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Iterable

from telethon import utils


PLACEHOLDER_CHAT_IDS = frozenset({
    -1000000000002,
    -1000000000003,
    1000000001,
})


class TelegramEntityResolutionError(ValueError):
    """A configured Telegram peer could not be matched to an accessible entity."""


@dataclass(frozen=True)
class ResolvedTelegramEntity:
    entity: Any
    input_peer: Any
    peer_id: int


def is_placeholder_chat_id(chat_id: int | str | None) -> bool:
    if chat_id is None:
        return True
    try:
        return int(chat_id) in PLACEHOLDER_CHAT_IDS
    except (TypeError, ValueError):
        return True


async def _resolved(client: Any, entity: Any) -> ResolvedTelegramEntity:
    try:
        input_peer = client.get_input_entity(entity)
        if inspect.isawaitable(input_peer):
            input_peer = await input_peer
        peer_id = utils.get_peer_id(entity)
    except (TypeError, ValueError, KeyError) as exc:
        raise TelegramEntityResolutionError(
            f"Telegram entity is not cached or cannot be converted to an input peer: {type(entity).__name__}"
        ) from exc
    return ResolvedTelegramEntity(entity=entity, input_peer=input_peer, peer_id=peer_id)


async def resolve_telegram_entity(
    client: Any,
    identifier: int | str,
    *,
    dialogs: Iterable[Any] | None = None,
) -> ResolvedTelegramEntity:
    """Resolve usernames via Telegram and numeric IDs only by matching dialogs.

    Positive numeric IDs can identify users or basic groups; their type is not
    inferable from the number alone. Accessible dialog entities provide the
    authoritative type and access data.
    """
    if isinstance(identifier, str) and not identifier.lstrip("-").isdigit():
        try:
            entity = await client.get_entity(identifier)
        except Exception as exc:
            raise TelegramEntityResolutionError(
                f"Telegram username/entity could not be resolved: {identifier}"
            ) from exc
        return await _resolved(client, entity)

    try:
        numeric_id = int(identifier)
    except (TypeError, ValueError) as exc:
        raise TelegramEntityResolutionError("Telegram entity identifier must be a username or numeric ID") from exc

    if dialogs is None:
        dialogs = await client.get_dialogs()
    matches = []
    for dialog in dialogs:
        entity = dialog.entity
        entity_id = getattr(entity, "id", None)
        dialog_id = getattr(dialog, "id", None)
        try:
            peer_id = utils.get_peer_id(entity)
        except (TypeError, ValueError):
            continue
        if numeric_id in {entity_id, dialog_id, peer_id}:
            matches.append(entity)

    unique = { (type(entity), getattr(entity, "id", None)): entity for entity in matches }
    if len(unique) != 1:
        reason = "unresolved" if not unique else "ambiguous"
        raise TelegramEntityResolutionError(
            f"Telegram numeric peer ID {numeric_id} is {reason} in accessible dialogs"
        )
    return await _resolved(client, next(iter(unique.values())))

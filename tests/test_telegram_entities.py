"""Focused tests for resolving Telethon peers from verified dialogs."""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from telethon.tl.types import (
    Channel,
    Chat,
    ChatPhotoEmpty,
    InputPeerChannel,
    InputPeerChat,
    InputPeerUser,
    User,
)

from kit.lifecycle_store import LifecycleStore
from kit.telegram_policy import TelegramChatPolicy
from telegram_entities import (
    TelegramEntityResolutionError,
    resolve_telegram_entity,
)
from telegram_gateway import TelegramGateway


class FakeClient:
    def __init__(self, entities):
        self.entities = entities
        self.sent = []
        self.get_entity_calls = []

    async def get_dialogs(self):
        return [
            SimpleNamespace(entity=entity, id=self.peer_id(entity))
            for entity in self.entities
        ]

    @staticmethod
    def peer_id(entity):
        if isinstance(entity, Chat):
            return -entity.id
        if isinstance(entity, Channel):
            return int(f"-100{entity.id}")
        return entity.id

    def get_input_entity(self, entity):
        if isinstance(entity, Chat):
            return InputPeerChat(entity.id)
        if isinstance(entity, Channel):
            return InputPeerChannel(entity.id, entity.access_hash)
        if isinstance(entity, User):
            return InputPeerUser(entity.id, entity.access_hash)
        raise TypeError(type(entity).__name__)

    async def get_entity(self, identifier):
        self.get_entity_calls.append(identifier)
        raise AssertionError("Numeric resolution must not call get_entity")

    async def send_message(self, peer, text, **kwargs):
        self.sent.append((peer, text, kwargs))
        return SimpleNamespace(id=100)


def basic_group() -> Chat:
    return Chat(
        id=5377377082,
        title="Iitm tds p2",
        photo=ChatPhotoEmpty(),
        participants_count=12,
        date=datetime(2026, 1, 1),
        version=1,
    )


def channel() -> Channel:
    return Channel(
        id=3896158978,
        title="Project 2 channel",
        photo=ChatPhotoEmpty(),
        date=datetime(2026, 1, 1),
        megagroup=True,
        access_hash=7890123456,
    )


def bot() -> User:
    return User(
        id=9048444908,
        bot=True,
        access_hash=123456789,
        first_name="TDS",
        username="tdsiitmbot",
    )


class TelegramEntityResolutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_positive_basic_group_id_resolves_from_dialog_not_as_user(self):
        group = basic_group()
        client = FakeClient([group])
        resolved = await resolve_telegram_entity(client, group.id)
        self.assertIsInstance(resolved.entity, Chat)
        self.assertIsInstance(resolved.input_peer, InputPeerChat)
        self.assertEqual(resolved.peer_id, -group.id)
        self.assertEqual(client.get_entity_calls, [])

    async def test_channel_resolves_by_raw_or_marked_dialog_id(self):
        group_channel = channel()
        client = FakeClient([group_channel])
        raw = await resolve_telegram_entity(client, group_channel.id)
        marked = await resolve_telegram_entity(client, int(f"-100{group_channel.id}"))
        self.assertIsInstance(raw.input_peer, InputPeerChannel)
        self.assertEqual(raw.peer_id, marked.peer_id)

    async def test_unresolved_id_fails_closed_without_guessing_entity_type(self):
        client = FakeClient([basic_group()])
        with self.assertRaisesRegex(TelegramEntityResolutionError, "unresolved"):
            await resolve_telegram_entity(client, 123456789)
        self.assertEqual(client.get_entity_calls, [])

    async def test_bot_discovery_message_uses_cached_input_peer(self):
        bot_user = bot()
        group = basic_group()
        client = FakeClient([bot_user, group])
        with tempfile.TemporaryDirectory() as td:
            store = LifecycleStore(Path(td) / "state.db")
            store.initialize()
            policy = TelegramChatPolicy(
                bot_user.id,
                -group.id,
                -1007000000001,
            )
            gateway = TelegramGateway(
                client=client,
                policy=policy,
                owner_id=2000000001,
                store=store,
                dry_run=False,
            )
            await gateway.send_discovery_command(bot_user.id)
        self.assertEqual(len(client.sent), 1)
        peer, text, _ = client.sent[0]
        self.assertIsInstance(peer, InputPeerUser)
        self.assertEqual(text, "/games")


if __name__ == "__main__":
    unittest.main(verbosity=2)

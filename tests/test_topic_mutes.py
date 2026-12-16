import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

with patch.dict(os.environ, {"BOT_TOKEN": "123456:unused", "OWNER_IDS": "1"}):
    from bot.db import Database
    from bot.handlers import antispam, moderation


class TopicMuteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Database()
        await self.store.connect(":memory:")
        self.addAsyncCleanup(self.store.close)
        for module in (antispam, moderation):
            self.enterContext(patch.object(module, "db", self.store))
            self.enterContext(patch.object(module, "is_admin", AsyncMock(return_value=False)))
        self.enterContext(patch.object(antispam.settings, "get", AsyncMock(
            return_value=dict(antispam.settings.DEFAULTS, autoban=False, antiflood=False))))
        self.bot = SimpleNamespace(id=1, get_chat_member=AsyncMock(
            return_value=SimpleNamespace(can_delete_messages=True)), send_message=AsyncMock())
        self.author = SimpleNamespace(id=12, full_name="Member")
        self.message = SimpleNamespace(
            chat=SimpleNamespace(id=-1001, type="supergroup", is_forum=True, title="Chat"),
            message_thread_id=10, is_topic_message=True, ephemeral_message_id=None,
            from_user=self.author, sender_chat=None, reply_to_message=None,
            reply=AsyncMock(), text=None, caption=None, forward_origin=None, entities=None,
            caption_entities=None, reply_markup=None)

    async def test_permanent_mute_is_scoped_and_can_be_removed_by_id(self):
        await moderation._moderate(self.message, self.bot, "topic_mute", "12", False)
        checker = antispam.Antispam(edited=True)
        self.assertEqual(await checker.check(self.bot, self.message), ("topic_mute", None, []))
        with patch.object(self.message, "message_thread_id", 11):
            self.assertIsNone(await checker.check(self.bot, self.message))
        await moderation._moderate(self.message, self.bot, "topic_unmute", "12", False)
        self.assertIsNone(await checker.check(self.bot, self.message))

    async def test_temporary_mute_expires_and_invalid_duration_keeps_it(self):
        with patch.object(moderation, "time", return_value=100):
            await moderation._moderate(self.message, self.bot, "topic_mute", "12 2ч", False)
            await moderation._moderate(self.message, self.bot, "topic_mute", "12 nonsense", False)
        checker = antispam.Antispam(edited=True)
        with patch.object(antispam.time, "time", return_value=7299):
            self.assertEqual(await checker.check(self.bot, self.message), ("topic_mute", 1, []))
        with patch.object(antispam.time, "time", return_value=7300):
            self.assertIsNone(await checker.check(self.bot, self.message))

    async def test_notification_stays_private_when_both_routes_fail(self):
        self.bot.send_message.side_effect = TelegramForbiddenError(
            method=SendMessage(chat_id=-1001, text="restricted"), message="forbidden")
        with patch.dict(antispam._slow_notified, clear=True):
            await antispam.tell_author(self.bot, self.message, "restricted", None, "topic_mute")
        ephemeral, dm = self.bot.send_message.await_args_list
        self.assertEqual(ephemeral.kwargs["ephemeral_message_parameters"].receiver_user_id, 12)
        self.assertEqual(dm.args[0], 12)

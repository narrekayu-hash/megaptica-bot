import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

with patch.dict(os.environ, {"BOT_TOKEN": "123456:unused", "OWNER_IDS": "1"}):
    from bot.comment_pins import CommentPins


class CommentPinsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.worker = CommentPins()
        self.chat = SimpleNamespace(type="supergroup", username="thatskycomments", id=-1001,
                                    linked_chat_id=-1002, pinned_message=object())
        self.bot = SimpleNamespace(get_chat=AsyncMock(return_value=self.chat),
                                   unpin_all_chat_messages=AsyncMock())

    async def test_sweep_clears_all_existing_pins_in_comments(self):
        await self.worker.sweep(self.bot)
        self.bot.get_chat.assert_awaited_once_with("@thatskycomments")
        self.bot.unpin_all_chat_messages.assert_awaited_once_with(self.chat.id)

    async def test_sweep_skips_unlinked_or_wrong_groups_and_empty_pin_lists(self):
        for field, value in (("linked_chat_id", None), ("username", "other_group"), ("pinned_message", None)):
            with self.subTest(field=field), patch.object(self.chat, field, value):
                await self.worker.sweep(self.bot)
        self.bot.unpin_all_chat_messages.assert_not_awaited()

    async def test_pin_and_automatic_forward_wake_worker_only_in_comments(self):
        handler = AsyncMock()
        message = SimpleNamespace(chat=self.chat, pinned_message=None, is_automatic_forward=False)
        update = SimpleNamespace(message=message)
        await self.worker(handler, update, {})
        self.assertFalse(self.worker.wake.is_set())
        with patch.object(message, "pinned_message", object()):
            await self.worker(handler, update, {})
            self.assertTrue(self.worker.wake.is_set())
        self.worker.wake.clear()
        message.is_automatic_forward = True
        with patch.object(self.chat, "username", "other_group"):
            await self.worker(handler, update, {})
            self.assertFalse(self.worker.wake.is_set())
        await self.worker(handler, update, {})
        self.assertTrue(self.worker.wake.is_set())
        self.assertEqual(handler.await_count, 4)

import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import CopyMessages
from aiogram.types import Message

with patch.dict(os.environ, {"BOT_TOKEN": "123456:unused", "OWNER_IDS": "1"}):
    from bot.db import Database
    from bot.handlers import reposts


class RepostTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Database()
        await self.store.connect(":memory:")
        self.addAsyncCleanup(self.store.close)
        self.enterContext(patch.object(reposts, "db", self.store))
        self.enterContext(patch.object(reposts.settings, "get", AsyncMock(return_value={"posts_link": False})))
        self.target = (-1002, 15)
        self.bot = SimpleNamespace(
            send_photo=AsyncMock(return_value=SimpleNamespace(message_id=50)),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=51)),
            copy_message=AsyncMock(return_value=SimpleNamespace(message_id=50)),
            edit_message_caption=AsyncMock(), edit_message_text=AsyncMock(), delete_messages=AsyncMock(),
            copy_messages=AsyncMock(), send_media_group=AsyncMock(
                return_value=[SimpleNamespace(message_id=50), SimpleNamespace(message_id=52)]))

    def photo(self, post_id, caption):
        return Message(message_id=post_id, date=datetime(2026, 12, 18, tzinfo=timezone.utc),
                       chat={"id": -1001, "type": "channel", "username": "channel"},
                       caption=caption, photo=[{"file_id": f"file{post_id}", "file_unique_id": f"unique{post_id}",
                                               "width": 500, "height": 500}])

    async def test_long_caption_is_published_edited_and_removed_with_copy(self):
        post = self.photo(1, "Длинная подпись ✨ " * 90)
        await reposts._publish(self.bot, post, self.target, "sky")
        self.bot.copy_message.assert_not_awaited()
        self.assertEqual(self.bot.send_photo.await_args.kwargs["photo"], "file1")
        self.assertEqual(self.bot.send_message.await_args.args[1], post.caption)
        self.assertEqual(self.bot.send_message.await_args.kwargs["reply_parameters"].message_id, 50)
        row = await self.store.one("SELECT * FROM reposts")
        self.bot.edit_message_caption.side_effect = TelegramBadRequest(
            method=CopyMessages(chat_id=-1002, from_chat_id=-1001, message_ids=[1]), message="message is not modified")
        edited = self.photo(1, post.caption + "правка")
        await reposts._update(self.bot, row, edited, True)
        self.assertEqual(self.bot.edit_message_text.await_args.args[0], edited.caption)
        self.bot.edit_message_caption.side_effect = None
        await reposts._update(self.bot, row, self.photo(1, "Короткая подпись"), True)
        self.assertEqual(self.bot.edit_message_caption.await_args.kwargs["caption"], "Короткая подпись")
        self.bot.delete_messages.assert_awaited_once_with(-1002, [51])
        self.assertEqual(await reposts._caption_parts(-1002, 50), [])

    async def test_album_rebuilds_after_forward_error(self):
        posts = {1: self.photo(1, "Подпись"), 2: self.photo(2, None)}
        for post_id in posts:
            await self.store.execute("INSERT INTO channel_albums VALUES (?, ?, ?, ?, ?, ?)",
                                     -1001, "album", post_id, int(post_id == 1), "sky", f"unique{post_id}")
        self.bot.copy_messages.side_effect = TelegramBadRequest(
            method=CopyMessages(chat_id=-1002, from_chat_id=-1001, message_ids=[1, 2]),
            message='failed to send message #1 with the error message "Message was not forwarded"')
        await reposts._publish_album(self.bot, -1001, "album", posts, self.target, "sky")
        self.assertEqual([item.media for item in self.bot.send_media_group.await_args.args[1]], ["file1", "file2"])
        rows = await self.store.all("SELECT post_id, message_id FROM reposts ORDER BY post_id")
        self.assertEqual([tuple(row) for row in rows], [(1, 50), (2, 52)])

    def test_splits_text_on_unicode_character_boundaries(self):
        text = "a" * 4095 + "🌌" + "b" * 4095
        chunks = list(reposts._chunks(text))
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(reposts._length(chunk) <= 4096 for chunk in chunks))

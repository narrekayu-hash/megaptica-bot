import os
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendPhoto

with patch.dict(os.environ, {"BOT_TOKEN": "123456:unused", "OWNER_IDS": "1"}):
    from bot import sky
    from bot.handlers.sky import send_reminder


class SkyReminderMediaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = SimpleNamespace(send_photo=AsyncMock(), send_message=AsyncMock())
        self.settings = {"sky_topic": "12", "sky_reminder_media": {
            "geyser": {"kind": "photo", "file": "geyser_id"},
            "forest.boneyard": {"kind": "photo", "file": "boneyard_id"},
        }}

    async def test_saved_picture_follows_the_map_across_dates(self):
        for day in (date(2026, 12, 2), date(2027, 1, 2)):
            shard = sky.Shard(day, True, False, "forest", "forest.boneyard", None, [])
            result = await send_reminder(self.bot, -1001, "shard", shard, "Могильник", self.settings)
            self.bot.send_photo.assert_awaited_with(-1001, photo="boneyard_id", caption="Могильник",
                                                    message_thread_id=12)
            self.assertIs(result, self.bot.send_photo.return_value)

    async def test_regular_event_and_unconfigured_map_use_separate_settings(self):
        await send_reminder(self.bot, -1001, "geyser", None, "Гейзер", self.settings)
        self.bot.send_photo.assert_awaited_once_with(-1001, photo="geyser_id", caption="Гейзер",
                                                     message_thread_id=12)
        await send_reminder(self.bot, -1001, "shard", SimpleNamespace(map="forest.brook"),
                            "Лесной ручей", self.settings)
        self.bot.send_message.assert_awaited_once_with(-1001, "Лесной ручей", message_thread_id=12)

    async def test_rejected_media_falls_back_to_text(self):
        self.bot.send_photo.side_effect = TelegramBadRequest(
            method=SendPhoto(chat_id=-1001, photo="geyser_id"), message="wrong file identifier")
        result = await send_reminder(self.bot, -1001, "geyser", None, "Гейзер", self.settings)
        self.bot.send_message.assert_awaited_once_with(-1001, "Гейзер", message_thread_id=12)
        self.assertIs(result, self.bot.send_message.return_value)

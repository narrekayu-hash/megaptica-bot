import os
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from aiogram.types import Message

with patch.dict(os.environ, {"BOT_TOKEN": "123456:unused", "OWNER_IDS": "1"}):
    from bot import settings
    from bot.handlers import antispam, panel


class TopicMediaTests(unittest.IsolatedAsyncioTestCase):
    def message(self, thread=10, **content):
        return Message(
            message_id=100, message_thread_id=thread, is_topic_message=True,
            date=datetime(2026, 12, 18, tzinfo=timezone.utc),
            chat={"id": -1001, "type": "supergroup", "is_forum": True},
            from_user={"id": 12, "first_name": "Member", "is_bot": False}, **content)

    async def test_only_selected_attachments_pass_in_configured_topic(self):
        defaults = dict(settings.DEFAULTS, topic_media={"10": ["photo", "video"]}, autoban=False, antiflood=False)
        middleware = antispam.Antispam(edited=True)
        photo = [{"file_id": "photo", "file_unique_id": "id", "width": 100, "height": 100}]
        sticker = {"file_id": "sticker", "file_unique_id": "id", "type": "regular", "width": 100, "height": 100,
                   "is_animated": False, "is_video": False}
        with (patch.object(settings, "get", AsyncMock(return_value=defaults)),
              patch.object(antispam, "is_admin", AsyncMock(return_value=False)) as is_admin,
              patch.object(antispam.db, "one", AsyncMock(return_value=None))):
            for content in ({"text": "обычный текст"}, {"sticker": sticker}):
                verdict = await middleware.check(None, self.message(**content))
                self.assertEqual(verdict[0], "topic_media")
            self.assertIsNone(await middleware.check(None, self.message(photo=photo, caption="Подпись")))
            self.assertIsNone(await middleware.check(None, self.message(thread=11, text="обычный текст")))
            self.assertIsNone(await middleware.check(None, self.message(forum_topic_created={
                "name": "Фото", "icon_color": 123})))
            is_admin.return_value = True
            self.assertIsNone(await middleware.check(None, self.message(text="Сообщение модератора")))

    async def test_topic_controls_show_current_types(self):
        with patch.object(panel.db, "topics", AsyncMock(return_value=[{"thread_id": 10, "name": "Скриншоты"}])):
            title, keyboard = await panel.topic_media_view(-1001, "10", {"photo", "video"})
        self.assertIn("Скриншоты", title)
        labels = {button.text for row in keyboard.inline_keyboard for button in row}
        self.assertTrue({"✅ Фото", "✅ Видео", "❌ Стикеры"} <= labels)

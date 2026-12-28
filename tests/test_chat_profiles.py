import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

with patch.dict(os.environ, {"BOT_TOKEN": "123456:unused", "OWNER_IDS": "1"}):
    from bot import settings
    from bot.handlers import panel


class ChatProfileTests(unittest.IsolatedAsyncioTestCase):
    async def test_admin_mode_disables_group_activity_and_keeps_source_routes(self):
        source = dict(settings.DEFAULTS, sky_topic="4", report_chat={"chat_id": -1002, "thread_id": 5})
        admin = dict(source, admin_only=True, discussion_channel=-1003)
        with patch.object(settings, "_get", AsyncMock(side_effect=[source, admin, dict(admin, discussion_only=True)])):
            main, destination, comments = [await settings.get(chat) for chat in (-1001, -1002, -1003)]
        self.assertEqual(main["sky_topic"], "4")
        self.assertEqual(main["report_chat"]["thread_id"], 5)
        self.assertIsNone(destination["sky_topic"])
        self.assertIsNone(destination["discussion_channel"])
        self.assertFalse(destination["posts_on"])
        self.assertFalse(destination["games"])
        self.assertEqual(settings.chat_profile(comments), "discussion")
        self.assertEqual(admin["sky_topic"], "4")

    async def test_admin_view_lists_routing_without_public_chat_features(self):
        source = dict(settings.DEFAULTS, report_chat={"chat_id": -1002, "thread_id": 5})
        with (patch.object(panel, "managed_chats", AsyncMock(return_value=[{"chat_id": -1001, "title": "Sky"}])),
              patch.object(settings, "get", AsyncMock(return_value=source)),
              patch.object(panel, "is_chief", AsyncMock(return_value=True))):
            _, keyboard = await panel.admin_chat_view(None, 1, -1002)
        labels = [button.text for row in keyboard.inline_keyboard for button in row]
        self.assertEqual(labels, ["👥 Чат · Sky ✓", "Вернуть режим обычного чата", "« Чаты"])

    async def test_admin_panel_refuses_a_topic_from_a_different_group(self):
        bot = SimpleNamespace(get_chat=AsyncMock(return_value=SimpleNamespace(
            id=-1003, type="supergroup", is_forum=True)), send_message=AsyncMock())
        with self.assertRaisesRegex(ValueError, "из выбранного админчата"):
            await panel.parse_value(bot, SimpleNamespace(text="https://t.me/c/3/8", forward_origin=None), "chat", None,
                                    admin_chat=-1002)
        bot.send_message.assert_not_awaited()

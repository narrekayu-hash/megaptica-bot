import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import Message

with patch.dict(os.environ, {"BOT_TOKEN": "123456:unused", "OWNER_IDS": "1"}):
    from bot import actions, settings
    from bot.handlers import admin_reports, panel


class AdminReportTests(unittest.IsolatedAsyncioTestCase):
    def message(self, **fields):
        return Message(
            message_id=100, date=datetime(2026, 12, 24, tzinfo=timezone.utc),
            chat={"id": -10012345, "type": "supergroup", "title": "Чат", "is_forum": True},
            from_user={"id": 12, "first_name": "Member", "is_bot": False}, **fields)

    async def test_report_contains_link_and_copies_attachment_into_selected_thread(self):
        target = self.message(caption="Проверить <текст>", photo=[
            {"file_id": "photo", "file_unique_id": "p", "width": 100, "height": 100}])
        report = self.message(text="@admin спам", reply_to_message=target)
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=52)),
                              copy_message=AsyncMock())
        with (patch.dict(admin_reports._cooldown, clear=True),
              patch.object(settings, "get", AsyncMock(return_value={
                  "report_chat": {"chat_id": -100200, "thread_id": 25}}))):
            await admin_reports.report_to_admins(report, bot)
        sent = bot.send_message.await_args_list[0]
        self.assertIn("Проверить &lt;текст&gt;", sent.args[1])
        self.assertEqual(sent.kwargs["message_thread_id"], 25)
        self.assertEqual([x.text for x in sent.kwargs["reply_markup"].inline_keyboard[0]], ["Перейти", "Забанить"])
        self.assertEqual(bot.copy_message.await_args.kwargs["reply_parameters"].message_id, 52)

    async def test_ban_requires_permissions_in_source_chat(self):
        bot = SimpleNamespace(get_chat_member=AsyncMock(return_value=SimpleNamespace(status="member")),
                              ban_chat_member=AsyncMock())
        report = self.message(text="Карточка", message_thread_id=5, is_topic_message=True)
        callback = SimpleNamespace(message=report, from_user=SimpleNamespace(id=12), answer=AsyncMock())
        data = admin_reports.ReportAction(action="confirm", chat_id=-100999, user_id=34)
        with patch.object(settings, "get", AsyncMock(return_value={
                "report_chat": {"chat_id": report.chat.id, "thread_id": 5}})):
            await admin_reports.on_report_action(callback, data, bot)
        bot.get_chat_member.assert_awaited_once_with(-100999, 12)
        bot.ban_chat_member.assert_not_awaited()

    async def test_topic_from_telegram_link_and_legacy_private_logs(self):
        bot = SimpleNamespace(get_chat=AsyncMock(return_value=SimpleNamespace(
            type="supergroup", is_forum=True, id=-10012345)), send_message=AsyncMock())
        parsed = await panel.parse_value(bot, self.message(text="https://t.me/c/12345/97?thread=25"), "chat", "topic")
        self.assertEqual(parsed, {"chat_id": -10012345, "thread_id": 25})
        with patch.object(settings, "get", AsyncMock(return_value={"log_chat": parsed})):
            await actions.log(bot, self.message().chat, "событие")
        self.assertEqual(bot.send_message.await_args.kwargs["message_thread_id"], 25)
        with patch.object(settings, "get", AsyncMock(return_value={"log_chat": 12})):
            await actions.log(bot, self.message().chat, "событие")
        self.assertEqual(bot.send_message.await_args.args[0], 12)
        self.assertIsNone(bot.send_message.await_args.kwargs["message_thread_id"])

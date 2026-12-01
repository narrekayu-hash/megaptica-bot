import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import ChatMemberBanned

with patch.dict(os.environ, {"BOT_TOKEN": "123456:unused", "OWNER_IDS": "1"}):
    from bot import ban_sync
    from bot.db import Database


class BanSyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = SimpleNamespace(id=1, get_chat=AsyncMock(), get_chat_member=AsyncMock(),
                                   ban_chat_member=AsyncMock(return_value=True),
                                   unban_chat_member=AsyncMock(return_value=True))
        self.user = SimpleNamespace(id=12)

    async def asyncSetUp(self):
        self.store = Database()
        await self.store.connect(":memory:")
        self.addAsyncCleanup(self.store.close)
        self.enterContext(patch.object(ban_sync, "db", self.store))

    def banned(self, until):
        return ChatMemberBanned.model_validate({
            "status": "kicked",
            "user": {"id": self.user.id, "first_name": "Test", "is_bot": False},
            "until_date": until,
        })

    async def test_observes_bans_by_another_admin_only_in_main_chat(self):
        event = SimpleNamespace(chat=SimpleNamespace(type="supergroup", id=-1001, username="ThatGameChat"),
                                from_user=SimpleNamespace(id=74), old_chat_member=SimpleNamespace(status="member"),
                                new_chat_member=self.banned(0))
        update = SimpleNamespace(update_id=50, chat_member=event)
        next_handler = AsyncMock()
        with patch.object(ban_sync.db, "execute", new_callable=AsyncMock) as execute:
            await ban_sync.ObserveBans()(next_handler, update, {"bot": self.bot})
            event.chat.username = "othergroup"
            await ban_sync.ObserveBans()(next_handler, update, {"bot": self.bot})
        execute.assert_awaited_once()
        self.assertEqual(execute.await_args.args[1:4], (-1001, self.user.id, 50))
        self.assertEqual(next_handler.await_count, 2)

    async def test_kick_or_unban_is_skipped(self):
        for status in ("left", "member", "restricted"):
            with self.subTest(status=status):
                self.bot.get_chat_member.side_effect = [
                    SimpleNamespace(status="member"), SimpleNamespace(status=status, user=self.user)]
                await ban_sync.apply_ban(self.bot, -1001, -1002, self.user.id)
        self.bot.ban_chat_member.assert_not_awaited()
        self.bot.unban_chat_member.assert_not_awaited()

    async def test_unban_removes_a_recorded_ban(self):
        self.bot.get_chat_member.side_effect = [SimpleNamespace(status="left"), self.banned(0)]
        await ban_sync.apply_ban(self.bot, -1001, -1002, self.user.id)
        unbanned = SimpleNamespace(status="left", user=self.user)
        event = SimpleNamespace(chat=SimpleNamespace(type="supergroup", id=-1001, username=ban_sync.SOURCE),
                                old_chat_member=self.banned(0), new_chat_member=unbanned)
        with patch.object(ban_sync.time, "time", return_value=100):
            await ban_sync.ObserveBans()(AsyncMock(), SimpleNamespace(chat_member=event, update_id=51),
                                       {"bot": self.bot})
        self.assertIsNotNone(await self.store.one("SELECT 1 FROM comment_ban_queue WHERE update_id=51"))
        self.bot.get_chat.return_value = SimpleNamespace(id=-1001, type="supergroup")
        self.bot.get_chat_member.side_effect = [self.banned(0), unbanned]
        with patch.object(ban_sync, "verified_destination", AsyncMock(return_value=-1002)):
            await ban_sync.drain(self.bot)
        self.bot.unban_chat_member.assert_awaited_once_with(-1002, self.user.id, only_if_banned=True)
        self.assertIsNone(await self.store.one("SELECT 1 FROM mirrored_comment_bans"))

    async def test_preserves_bans_changed_by_a_comment_admin(self):
        self.bot.get_chat_member.side_effect = [SimpleNamespace(status="left"), self.banned(0)]
        await ban_sync.apply_ban(self.bot, -1001, -1002, self.user.id)
        event = SimpleNamespace(
            chat=SimpleNamespace(type="supergroup", id=-1002, username=ban_sync.DISCUSSION_USERNAME),
            from_user=SimpleNamespace(id=74), old_chat_member=self.banned(0), new_chat_member=self.banned(0))
        await ban_sync.ObserveBans()(AsyncMock(), SimpleNamespace(chat_member=event, update_id=52),
                                   {"bot": self.bot})
        self.bot.get_chat_member.side_effect = [self.banned(0)]
        await ban_sync.apply_ban(self.bot, -1001, -1002, self.user.id)
        self.bot.unban_chat_member.assert_not_awaited()

    async def test_permanent_and_temporary_bans_keep_their_duration(self):
        now = 1_800_000_000
        for until in (0, now + 3600):
            with self.subTest(until=until):
                self.bot.get_chat_member.side_effect = [SimpleNamespace(status="left"), self.banned(until)]
                await ban_sync.apply_ban(self.bot, -1001, -1002, self.user.id, now=now)
                expected = datetime.fromtimestamp(until, timezone.utc) if until else None
                self.bot.ban_chat_member.assert_awaited_with(-1002, self.user.id, until_date=expected)

    async def test_almost_expired_ban_never_becomes_permanent(self):
        now = 1_800_000_000
        self.bot.get_chat_member.side_effect = [SimpleNamespace(status="member"), self.banned(now + 20)]
        await ban_sync.apply_ban(self.bot, -1001, -1002, self.user.id, now=now)
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_leaves_comment_admins_and_existing_bans_untouched(self):
        for status in ("creator", "administrator", "kicked"):
            with self.subTest(status=status):
                self.bot.get_chat_member.return_value = SimpleNamespace(status=status)
                await ban_sync.apply_ban(self.bot, -1001, -1002, self.user.id)
        self.bot.ban_chat_member.assert_not_awaited()

    async def test_verifies_link_and_moderation_rights(self):
        group = SimpleNamespace(type="supergroup", id=-1002, linked_chat_id=-1003)
        channel = SimpleNamespace(type="channel", id=-1003)
        admin = SimpleNamespace(status="administrator", can_restrict_members=True)
        self.bot.get_chat_member.return_value = admin
        self.bot.get_chat.side_effect = [group, channel]
        self.assertEqual(await ban_sync.verified_destination(self.bot), group.id)
        self.bot.get_chat.side_effect = [group, channel]
        admin.can_restrict_members = False
        with self.assertRaises(ban_sync.DestinationUnavailable):
            await ban_sync.verified_destination(self.bot)
        self.bot.get_chat.side_effect = [group, channel]
        group.linked_chat_id = -1004
        with self.assertRaises(ban_sync.DestinationUnavailable):
            await ban_sync.verified_destination(self.bot)

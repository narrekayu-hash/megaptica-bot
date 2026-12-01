import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import errors, functions, types

with patch.dict(os.environ, {"BOT_TOKEN": "123456:unused", "OWNER_IDS": "1"}):
    from bot import __main__ as app
    from bot import cleanup_jobs as jobs
    from bot.cleanup_mtproto import ParticipantsPage, TelegramParticipants, Unavailable, configured
    from bot.db import db


class CleanupSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = TelegramParticipants()
        self.api.client = AsyncMock()
        self.channel = types.InputChannel(321, 654)
        self.member = types.ChannelParticipant(user_id=12, date=None)

    def reply(self, *users, participant=None):
        self.api.client.return_value = SimpleNamespace(participant=participant or self.member, users=list(users))

    async def verify(self, *, dry_run=False, access_hash=999):
        return await jobs.verified_action(self.api, self.channel, 12, access_hash, dry_run)

    def writes(self):
        return [call.args[0] for call in self.api.client.await_args_list
                if isinstance(call.args[0], functions.channels.EditBannedRequest)]

    async def test_active_user_in_candidate_queue_is_never_removed(self):
        self.reply(types.User(id=12, deleted=False, first_name="Deleted Account"))
        self.assertEqual(await self.verify(), "skipped")
        self.assertEqual(self.writes(), [])

    async def test_absence_of_identity_fields_does_not_count_as_deleted(self):
        self.reply(types.User(id=12))
        self.assertEqual(await self.verify(), "skipped")
        self.assertEqual(self.writes(), [])

    async def test_missing_hash_is_skipped_without_requests(self):
        self.assertEqual(await self.verify(access_hash=None), "skipped")
        self.api.client.assert_not_awaited()

    async def test_partial_wrong_or_contradictory_user_objects_never_remove(self):
        cases = [
            [types.User(id=12, deleted=True, min=True)],
            [types.User(id=99, deleted=True)],
            [types.UserEmpty(id=12)],
            [types.User(id=12, deleted=False), types.User(id=12, deleted=True)],
        ]
        for result in cases:
            with self.subTest(result=result):
                self.reply(*result)
                self.assertEqual(await self.verify(), "skipped")
        self.assertEqual(self.writes(), [])

    async def test_nonmember_is_skipped(self):
        self.api.client.side_effect = errors.UserNotParticipantError(request=None)
        self.assertEqual(await self.verify(), "skipped")
        self.assertEqual(self.writes(), [])

    async def test_creator_and_administrator_are_not_removal_targets(self):
        for participant in (
            types.ChannelParticipantCreator(user_id=12, admin_rights=types.ChatAdminRights()),
            types.ChannelParticipantAdmin(user_id=12, promoted_by=10, date=None, admin_rights=types.ChatAdminRights()),
            types.ChannelParticipant(user_id=99, date=None),
        ):
            self.reply(types.User(id=12, deleted=True), participant=participant)
            self.assertEqual(await self.verify(), "skipped")
        self.assertEqual(self.writes(), [])

    async def test_test_mode_never_writes_even_for_confirmed_deleted_users(self):
        self.reply(types.User(id=12, deleted=True))
        self.assertEqual(await self.verify(dry_run=True), "eligible")
        self.assertEqual(self.writes(), [])

    async def test_deleted_member_receives_exactly_one_targeted_removal(self):
        self.reply(types.User(id=12, deleted=True))
        self.assertEqual(await self.verify(), "removed")
        request, = self.writes()
        self.assertEqual(request.participant.user_id, 12)
        self.assertEqual(request.channel.channel_id, 321)
        self.assertTrue(request.banned_rights.view_messages)
        self.assertTrue(bytes(request))

    async def test_cancellation_between_verification_and_write_prevents_removal(self):
        self.reply(types.User(id=12, deleted=True))
        with self.assertRaises(jobs.LeaseLost):
            await jobs.verified_action(
                self.api, self.channel, 12, 999, False, AsyncMock(side_effect=jobs.LeaseLost))
        self.assertEqual(self.writes(), [])

    async def test_bot_mode_only_needs_api_id_and_hash_and_reuses_bot_token(self):
        client = SimpleNamespace(connect=AsyncMock(), disconnect=AsyncMock(),
                                 sign_in=AsyncMock(return_value=SimpleNamespace(bot=True)))
        with patch.dict(os.environ, {"CLEANUP_API_ID": "123", "CLEANUP_API_HASH": "dummy",
                                     "CLEANUP_SESSION": "", "CLEANUP_SESSION_FILE": ""}):
            with patch("bot.cleanup_mtproto.TelegramClient", return_value=client):
                adapter = TelegramParticipants()
                self.assertTrue(configured())
                self.assertIs(await adapter.connect(), client)
        client.sign_in.assert_awaited_once_with(bot_token="123456:unused")
        self.assertEqual(adapter.candidate_hash(types.User(id=12, deleted=True)), 0)

    async def test_bot_mode_resolves_public_name_only_for_the_exact_requested_group(self):
        self.api.bot_mode = True
        self.api.client.is_connected = lambda: True
        self.api.client.get_input_entity = AsyncMock(side_effect=[ValueError(), types.InputPeerChannel(432, 89)])
        group_id = -1_000_000_000_321
        with self.assertRaises(Unavailable):
            await self.api.channel(group_id, "stale_public_name")
        self.assertEqual([call.args[0] for call in self.api.client.get_input_entity.await_args_list],
                         [group_id, "@stale_public_name"])

    async def test_bot_zero_hash_still_requires_explicit_deleted_flag(self):
        self.reply(types.User(id=12, deleted=False))
        self.assertEqual(await self.verify(access_hash=0), "skipped")
        self.assertEqual(self.writes(), [])

    async def test_scan_includes_restricted_members_and_skips_accounts_that_left(self):
        rights = types.ChatBannedRights(until_date=None, send_messages=True)
        restricted = types.ChannelParticipantBanned(types.PeerUser(12), 1, None, rights)
        left = types.ChannelParticipantBanned(types.PeerUser(13), 1, None, rights, left=True)
        self.api.client.return_value = types.channels.ChannelParticipants(
            2, [restricted, left], [], [types.User(id=12, deleted=True), types.User(id=13, deleted=True)])
        page = await self.api.page(self.channel, 0, 200)
        self.assertEqual(page.member_ids, (12, None))
        self.assertEqual([user.id for user in page.users], [12])
        request = self.api.client.await_args.args[0]
        self.assertIsInstance(request.filter, types.ChannelParticipantsSearch)
        self.assertEqual(request.filter.q, "")


class CleanupStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        await db.connect(str(Path(self.directory.name) / "bot.db"))
        self.bot = SimpleNamespace(get_chat_member_count=AsyncMock(return_value=4))
        self.progress = AsyncMock()
        self.service = jobs.Cleanup(self.bot, self.progress)
        self.addAsyncCleanup(self.close_store)

    async def close_store(self):
        await self.service.close()
        await db.close()
        self.directory.cleanup()

    async def test_partial_result_needs_confirmation_and_excludes_active_users(self):
        run_id = await self.service.create(-1001, 21, True, target=(21, 100))
        self.assertIsNone(await self.service.create(-1001, 22, False))
        self.service.transport.page = AsyncMock(side_effect=[
            ParticipantsPage((12, 13), [types.User(id=12, deleted=True, access_hash=999),
                                         types.User(id=13, deleted=False)]),
            ParticipantsPage((), []),
        ])
        await self.service.scan(await jobs.current(run_id), object())
        row = await jobs.current(run_id)
        self.assertEqual((row["status"], row["checked"], row["found"], row["complete"]), ("confirm", 2, 1, 0))
        self.assertIn("частичное сканирование", jobs.summary(row))
        candidates = await db.all("SELECT user_id FROM cleanup_candidates WHERE run_id=?", run_id)
        self.assertEqual([candidate["user_id"] for candidate in candidates], [12])
        self.service.launch = lambda _: None
        self.assertTrue(await self.service.approve(-1001, run_id, 21))
        self.assertFalse(await self.service.approve(-1001, run_id, 21))
        self.service.transport.confirmed_deleted = AsyncMock(return_value=True)
        self.service.transport.remove = AsyncMock()
        with patch.object(jobs, "permitted", new=AsyncMock(return_value=True)), patch.object(jobs, "REMOVE_INTERVAL", 0):
            await self.service.clean(await jobs.current(run_id), object())
        finished = await jobs.current(run_id)
        self.assertEqual((finished["status"], finished["eligible"], finished["removed"]), ("done", 1, 0))
        self.service.transport.remove.assert_not_awaited()
        self.assertEqual(await db.all("SELECT * FROM cleanup_candidates WHERE run_id=?", run_id), [])

    async def test_flood_wait_rechecks_account_before_retrying_removal(self):
        run_id = await self.service.create(-1001, 21, False)
        transport = SimpleNamespace(
            confirmed_deleted=AsyncMock(side_effect=[True, False]),
            remove=AsyncMock(side_effect=errors.FloodWaitError(request=None, capture=1)),
        )
        with patch.object(jobs.asyncio, "sleep", new=AsyncMock()):
            result = await self.service.retry(run_id, lambda: jobs.verified_action(transport, None, 12, 999, False))
        self.assertEqual(result, "skipped")
        self.assertEqual(transport.confirmed_deleted.await_count, 2)
        transport.remove.assert_awaited_once()

    async def test_cancellation_releases_the_chat_and_discards_candidate_identifiers(self):
        run_id = await self.service.create(-1001, 21, False)
        await db.execute("INSERT INTO cleanup_candidates(run_id,user_id,access_hash) VALUES(?,?,?)", run_id, 12, 999)
        await self.service.cancel(-1001, run_id)
        self.assertEqual((await jobs.current(run_id))["status"], "cancelled")
        self.assertEqual(await db.all("SELECT * FROM cleanup_candidates WHERE run_id=?", run_id), [])
        self.assertIsNotNone(await self.service.create(-1001, 21, True))

    async def test_same_operation_cannot_be_claimed_by_another_worker(self):
        run_id = await self.service.create(-1001, 21, False)
        other = jobs.Cleanup(self.bot, self.progress)
        await self.service.claim(run_id)
        with self.assertRaises(jobs.LeaseLost):
            await other.claim(run_id)
        await self.service.cancel(-1001, run_id)
        with self.assertRaises(jobs.LeaseLost):
            await self.service.claim(run_id)

    async def test_automatic_schedule_defaults_to_off_and_uses_calendar_month(self):
        self.assertEqual(await jobs.prefs(-1001), {"period": None, "next_at": None, "dry_run": 1})
        start = datetime(2026, 1, 31, 12, tzinfo=timezone.utc)
        with patch.object(jobs, "now", return_value=int(start.timestamp())):
            await jobs.save_prefs(-1001, 21, "month", True)
        plan = await jobs.prefs(-1001)
        self.assertEqual(datetime.fromtimestamp(plan["next_at"], timezone.utc),
                         datetime(2026, 2, 28, 12, tzinfo=timezone.utc))
        self.assertEqual(plan["actor_id"], 21)
        self.assertEqual(app.cleanup_panel.router.name, "cleanup")

    async def test_ten_thousand_participants_can_be_paged_without_saving_active_ids(self):
        run_id = await self.service.create(-1001, 21, True)
        self.bot.get_chat_member_count.return_value = 10_000

        async def page(_, offset, limit):
            ids = range(offset + 1, min(offset + limit, 10_000) + 1)
            return ParticipantsPage(tuple(ids), [types.User(id=uid, deleted=uid in {2, 9_999}) for uid in ids])

        self.service.transport.page = AsyncMock(side_effect=page)
        with patch.object(jobs.asyncio, "sleep", new=AsyncMock()):
            await self.service.scan(await jobs.current(run_id), object())
        self.assertEqual(self.service.transport.page.await_count, 51)
        row = await jobs.current(run_id)
        self.assertEqual((row["checked"], row["found"], row["complete"]), (10_000, 2, 1))
        ids = await db.all("SELECT user_id FROM cleanup_candidates WHERE run_id=? ORDER BY user_id", run_id)
        self.assertEqual([row["user_id"] for row in ids], [2, 9_999])

    async def test_missing_user_object_does_not_stop_later_pages(self):
        run_id = await self.service.create(-1001, 21, True)
        self.bot.get_chat_member_count.return_value = 2
        self.service.transport.page = AsyncMock(side_effect=[
            ParticipantsPage((12,), []),
            ParticipantsPage((13,), [types.User(id=13, deleted=True)]),
            ParticipantsPage((), []),
        ])
        with patch.object(jobs.asyncio, "sleep", new=AsyncMock()):
            await self.service.scan(await jobs.current(run_id), object())
        row = await jobs.current(run_id)
        self.assertEqual((row["checked"], row["found"], row["problem"]), (1, 1, "profiles"))
        self.assertIn("Осталось без проверки по счётчику Telegram: 1.", jobs.summary(row))

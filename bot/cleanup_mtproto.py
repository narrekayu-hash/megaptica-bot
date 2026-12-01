"""Обычные MTProto-запросы для обхода и проверки участников супергруппы."""

import os
from pathlib import Path

from telethon import TelegramClient, errors, functions, types, utils
from telethon.sessions import StringSession


class Unavailable(Exception):
    """Функция отключена, сессия недействительна или группа недоступна с этой сессии."""


def configured() -> bool:
    return bool(os.getenv("CLEANUP_API_ID") and os.getenv("CLEANUP_API_HASH")
                and (os.getenv("CLEANUP_SESSION_FILE") or os.getenv("CLEANUP_SESSION")))


class TelegramParticipants:
    def __init__(self):
        self.client = None

    async def connect(self):
        if self.client is not None and self.client.is_connected():
            return self.client
        if not configured():
            raise Unavailable("session")
        try:
            session_path = os.getenv("CLEANUP_SESSION_FILE")
            source = (Path(session_path).read_text(encoding="utf-8") if session_path
                      else os.environ["CLEANUP_SESSION"])
            api_id = int(os.environ["CLEANUP_API_ID"])
            if api_id <= 0 or not source.strip():
                raise ValueError
            session = StringSession(source.strip())
        except (OSError, ValueError, UnicodeError) as exc:
            raise Unavailable("session") from exc
        client = TelegramClient(session, api_id, os.environ["CLEANUP_API_HASH"],
                                receive_updates=False, flood_sleep_threshold=0,
                                request_retries=0, raise_last_call_error=True)
        try:
            await client.connect()
            me = await client.get_me()
            if me is None or me.bot:
                raise Unavailable("session")
        except BaseException:
            await client.disconnect()
            raise
        self.client = client
        return client

    async def close(self):
        if self.client is not None:
            await self.client.disconnect()
            self.client = None

    async def channel(self, chat_id: int):
        client = await self.connect()
        try:
            peer = await client.get_input_entity(chat_id)
        except ValueError:
            # Строковая сессия не хранит справочник приватных групп. Ищем строго по ID в своих диалогах.
            async for dialog in client.iter_dialogs():
                if dialog.id == chat_id:
                    peer = dialog.input_entity
                    break
            else:
                raise Unavailable("group")
        if not isinstance(peer, types.InputPeerChannel):
            raise Unavailable("group")
        return utils.get_input_channel(peer)

    async def page(self, channel, offset: int, limit: int):
        result = await self.client(functions.channels.GetParticipantsRequest(
            channel=channel, filter=types.ChannelParticipantsRecent(), offset=offset, limit=limit, hash=0))
        if not isinstance(result, types.channels.ChannelParticipants):
            raise Unavailable("list")
        users = {u.id: u for u in result.users if isinstance(u, types.User) and not u.min}
        # Смещение соответствует строкам Telegram, а статистика — уникальным подтверждённым участникам.
        ids = [getattr(row, "user_id", None) for row in result.participants]
        return len(ids), [users[uid] for uid in ids if uid in users]

    async def can_remove(self, channel) -> bool:
        result = await self.client(functions.channels.GetParticipantRequest(channel, types.InputPeerSelf()))
        participant = result.participant
        return isinstance(participant, types.ChannelParticipantCreator) or (
            isinstance(participant, types.ChannelParticipantAdmin) and participant.admin_rights.ban_users is True
        )

    async def confirmed_deleted(self, channel, user_id: int, access_hash: int) -> bool:
        try:
            response = await self.client(functions.channels.GetParticipantRequest(
                channel, types.InputPeerUser(user_id, access_hash)))
        except (errors.UserNotParticipantError, errors.UserIdInvalidError, errors.PeerIdInvalidError):
            return False
        participant = response.participant
        member = (isinstance(participant, types.ChannelParticipant)
                  and participant.user_id == user_id) or (
            isinstance(participant, types.ChannelParticipantBanned) and not participant.left
            and isinstance(participant.peer, types.PeerUser) and participant.peer.user_id == user_id)
        matches = [user for user in response.users if isinstance(user, types.User) and user.id == user_id]
        return member and len(matches) == 1 and not matches[0].min and matches[0].deleted is True

    async def remove(self, channel, user_id: int, access_hash: int):
        await self.client(functions.channels.EditBannedRequest(
            channel=channel, participant=types.InputPeerUser(user_id, access_hash),
            banned_rights=types.ChatBannedRights(until_date=None, view_messages=True)))

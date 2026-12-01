"""Обычные MTProto-запросы для обхода и проверки участников супергруппы."""

import os
from dataclasses import dataclass
from pathlib import Path

from telethon import TelegramClient, errors, functions, types, utils
from telethon.sessions import StringSession

from .config import config


class Unavailable(Exception):
    """Функция отключена, сессия недействительна или группа недоступна с этой сессии."""


@dataclass(frozen=True)
class ParticipantsPage:
    member_ids: tuple[int | None, ...]
    users: list[types.User]


def participant_id(participant) -> int | None:
    if isinstance(participant, types.ChannelParticipantLeft):
        return None
    if isinstance(participant, types.ChannelParticipantBanned):
        if not participant.left and isinstance(participant.peer, types.PeerUser):
            return participant.peer.user_id
        return None
    return getattr(participant, "user_id", None)


def configured() -> bool:
    return bool(os.getenv("CLEANUP_API_ID") and os.getenv("CLEANUP_API_HASH"))


class TelegramParticipants:
    def __init__(self):
        self.client = None
        self.bot_mode = False

    async def connect(self):
        if self.client is not None and self.client.is_connected():
            return self.client
        if not configured():
            raise Unavailable("session")
        try:
            session_path = os.getenv("CLEANUP_SESSION_FILE")
            personal = bool(session_path or os.getenv("CLEANUP_SESSION"))
            source = (Path(session_path).read_text(encoding="utf-8") if session_path
                      else os.getenv("CLEANUP_SESSION", ""))
            api_id = int(os.environ["CLEANUP_API_ID"])
            if api_id <= 0 or (personal and not source.strip()):
                raise ValueError
            session = StringSession(source.strip())
        except (OSError, ValueError, UnicodeError) as exc:
            raise Unavailable("session") from exc
        client = TelegramClient(session, api_id, os.environ["CLEANUP_API_HASH"],
                                receive_updates=False, flood_sleep_threshold=0,
                                request_retries=0, raise_last_call_error=True)
        try:
            await client.connect()
            if personal:
                me = await client.get_me()
            else:
                me = await client.sign_in(bot_token=config.token)
            if me is None or bool(me.bot) == personal:
                raise Unavailable("session")
        except BaseException:
            await client.disconnect()
            raise
        self.client = client
        self.bot_mode = not personal
        return client

    async def close(self):
        if self.client is not None:
            await self.client.disconnect()
            self.client = None

    async def channel(self, chat_id: int, username=None):
        client = await self.connect()
        try:
            peer = await client.get_input_entity(chat_id)
        except ValueError:
            if self.bot_mode:
                if not username:
                    raise Unavailable("group") from None
                try:
                    peer = await client.get_input_entity(f"@{username}")
                except ValueError:
                    raise Unavailable("group") from None
            else:
                # Строковая сессия не хранит справочник приватных групп.
                async for dialog in client.iter_dialogs():
                    if dialog.id == chat_id:
                        peer = dialog.input_entity
                        break
                else:
                    raise Unavailable("group") from None
        if not isinstance(peer, types.InputPeerChannel) or utils.get_peer_id(peer) != chat_id:
            raise Unavailable("group")
        return utils.get_input_channel(peer)

    def candidate_hash(self, user) -> int | None:
        # Telegram позволяет ботам использовать 0 без кэша. В БД не нужен хэш от старой MTProto-сессии.
        return 0 if self.bot_mode else user.access_hash

    async def page(self, channel, offset: int, limit: int) -> ParticipantsPage:
        result = await self.client(functions.channels.GetParticipantsRequest(
            channel=channel, filter=types.ChannelParticipantsSearch(""), offset=offset, limit=limit, hash=0))
        if not isinstance(result, types.channels.ChannelParticipants):
            raise Unavailable("list")
        users = {u.id: u for u in result.users if isinstance(u, types.User) and not u.min}
        # Смещение соответствует строкам Telegram, а статистика — уникальным подтверждённым участникам.
        ids = tuple(participant_id(row) for row in result.participants)
        return ParticipantsPage(ids, [users[uid] for uid in ids if uid in users])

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
        member = isinstance(participant, (types.ChannelParticipant, types.ChannelParticipantBanned))
        matches = [user for user in response.users if isinstance(user, types.User) and user.id == user_id]
        return (member and participant_id(participant) == user_id and len(matches) == 1
                and not matches[0].min and matches[0].deleted is True)

    async def remove(self, channel, user_id: int, access_hash: int):
        await self.client(functions.channels.EditBannedRequest(
            channel=channel, participant=types.InputPeerUser(user_id, access_hash),
            banned_rights=types.ChatBannedRights(until_date=None, view_messages=True)))

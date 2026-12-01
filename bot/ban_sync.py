"""Перенос банов и разбанов из основного чата в группу комментариев."""

import asyncio
import logging
import time

from aiogram import BaseMiddleware, Bot
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError,
                                TelegramRetryAfter, TelegramServerError)

from .db import db
from .settings import DISCUSSION_USERNAME

SOURCE = "thatgamechat"
CHANNEL = "thatskygame"
CHECK_DELAY = 8  # Дать команде «кик» закончить пару бан → разбан.
MAX_ATTEMPTS = 10
logger = logging.getLogger(__name__)


class ObserveBans(BaseMiddleware):
    async def __call__(self, handler, update, data):
        event = update.chat_member
        if event and event.chat.type == "supergroup":
            username = (event.chat.username or "").lower()
            user = event.new_chat_member.user
            is_ban_change = "kicked" in (event.old_chat_member.status, event.new_chat_member.status)
            if username == SOURCE and is_ban_change and user.id != data["bot"].id:
                await db.execute(
                    "INSERT INTO comment_ban_queue(source_id,user_id,update_id,due) VALUES(?,?,?,?) "
                    "ON CONFLICT(source_id,user_id) DO UPDATE SET update_id=excluded.update_id,"
                    "due=excluded.due,attempts=0 WHERE excluded.update_id>comment_ban_queue.update_id",
                    event.chat.id, user.id, update.update_id, int(time.time()) + CHECK_DELAY)
            elif username == DISCUSSION_USERNAME.lower() and is_ban_change and event.from_user.id != data["bot"].id:
                # Местный модератор теперь управляет этим баном.
                await forget_ban(event.chat.id, user.id)
        return await handler(update, data)


class DestinationUnavailable(Exception):
    pass


async def verified_destination(bot: Bot):
    group = await bot.get_chat(f"@{DISCUSSION_USERNAME}")
    channel = await bot.get_chat(f"@{CHANNEL}")
    if group.type != "supergroup" or channel.type != "channel" or group.linked_chat_id != channel.id:
        raise DestinationUnavailable
    member = await bot.get_chat_member(group.id, bot.id)
    if member.status != "administrator" or not member.can_restrict_members:
        raise DestinationUnavailable
    return group.id


async def forget_ban(destination_id: int, user_id: int):
    await db.execute("DELETE FROM mirrored_comment_bans WHERE destination_id=? AND user_id=?",
                     destination_id, user_id)


async def apply_ban(bot: Bot, source_id: int, destination_id: int, user_id: int, *, now=None):
    """Сверяет актуальное состояние и синхронизирует принадлежащие боту баны."""
    if source_id == destination_id or user_id == bot.id:
        return
    tracked = await db.one(
        "SELECT expires FROM mirrored_comment_bans WHERE source_id=? AND destination_id=? AND user_id=?",
        source_id, destination_id, user_id)
    destination = None
    try:
        destination = await bot.get_chat_member(destination_id, user_id)
    except TelegramBadRequest as exc:
        # Telegram может не знать этого пользователя в группе, в которую он ещё не вступил.
        if exc.message.lower().removeprefix("bad request: ") not in {
            "user not found", "member not found", "user_not_participant", "participant_id_invalid"
        }:
            raise
    if destination and destination.status in {"creator", "administrator"}:
        if tracked:
            await forget_ban(destination_id, user_id)
        return
    if destination and destination.status == "kicked":
        if not tracked:
            return
        if (destination.user.id != user_id or int(destination.until_date.timestamp()) != tracked["expires"]
                or (tracked["expires"] and tracked["expires"] <= (time.time() if now is None else now))):
            await forget_ban(destination_id, user_id)
            return
    elif tracked:
        await forget_ban(destination_id, user_id)
        tracked = None
    source = await bot.get_chat_member(source_id, user_id)
    if source.user.id != user_id:
        return
    if source.status != "kicked":
        if tracked and await bot.unban_chat_member(destination_id, user_id, only_if_banned=True):
            await forget_ban(destination_id, user_id)
        return
    expires = int(source.until_date.timestamp())
    if expires:
        remaining = expires - (time.time() if now is None else now)
        # Telegram превращает слишком короткий или слишком длинный срок в бессрочный.
        if not 35 <= remaining <= 366 * 86400:
            return
    if tracked and tracked["expires"] == expires:
        return
    if await bot.ban_chat_member(destination_id, user_id, until_date=source.until_date if expires else None):
        await db.execute(
            "INSERT OR REPLACE INTO mirrored_comment_bans(source_id,destination_id,user_id,expires) VALUES (?,?,?,?)",
            source_id, destination_id, user_id, expires)


async def finish(row):
    await db.execute("DELETE FROM comment_ban_queue WHERE source_id=? AND user_id=? AND update_id=?",
                     row["source_id"], row["user_id"], row["update_id"])


async def postpone(row, delay: int | None = None):
    attempts = row["attempts"] + 1
    if attempts >= MAX_ATTEMPTS and delay is None:
        logger.warning("Перенос бана остановлен после повторных ошибок Telegram или проверки прав")
        return await finish(row)
    # FloodWait не тратит попытки. Дополнительная секунда исключает ранний повтор из-за округления.
    retry_at = int(time.time()) + (delay + 1 if delay is not None else min(15 * 2 ** (attempts - 1), 900))
    await db.execute(
        "UPDATE comment_ban_queue SET due=?,attempts=? WHERE source_id=? AND user_id=? AND update_id=?",
        retry_at, row["attempts"] if delay is not None else attempts, row["source_id"], row["user_id"], row["update_id"])


async def drain(bot: Bot):
    rows = await db.all("SELECT * FROM comment_ban_queue WHERE due<=? ORDER BY due LIMIT 20", int(time.time()))
    if not rows:
        return 0
    try:
        source = await bot.get_chat(f"@{SOURCE}")
        if source.type != "supergroup":
            raise DestinationUnavailable
        destination_id = await verified_destination(bot)
    except TelegramRetryAfter as exc:
        return exc.retry_after + 1
    except (DestinationUnavailable, TelegramBadRequest, TelegramForbiddenError,
            TelegramNetworkError, TelegramServerError):
        for row in rows:
            await postpone(row)
        return 0
    for row in rows:
        if row["source_id"] != source.id:
            await finish(row)
            continue
        try:
            await apply_ban(bot, source.id, destination_id, row["user_id"])
        except TelegramRetryAfter as exc:
            await postpone(row, exc.retry_after)
            return exc.retry_after + 1
        except (TelegramForbiddenError, TelegramNetworkError, TelegramServerError):
            await postpone(row)
        except TelegramBadRequest:
            # Например, Telegram отклонил запрос из-за изменения прав участника.
            await postpone(row)
        else:
            await finish(row)
    return 0


async def run(bot: Bot):
    while True:
        try:
            delay = await drain(bot)
        except Exception as exc:
            logger.error("Ошибка переноса банов в комментарии (%s)", type(exc).__name__)
            delay = 15
        await asyncio.sleep(max(4, delay))

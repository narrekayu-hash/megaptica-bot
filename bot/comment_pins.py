"""Автоматическое открепление сообщений в группе комментариев."""

import asyncio
import logging

from aiogram import BaseMiddleware, Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter

from .settings import DISCUSSION_USERNAME

log = logging.getLogger(__name__)
CHECK_INTERVAL = 60
MIN_INTERVAL = 3


def is_comment_group(chat):
    return chat.type == "supergroup" and (chat.username or "").lower() == DISCUSSION_USERNAME


class CommentPins(BaseMiddleware):
    def __init__(self):
        self.wake = asyncio.Event()

    async def __call__(self, handler, update, data):
        message = update.message
        if (message and (message.pinned_message or message.is_automatic_forward)
                and is_comment_group(message.chat)):
            self.wake.set()
        return await handler(update, data)

    async def sweep(self, bot: Bot):
        chat = await bot.get_chat(f"@{DISCUSSION_USERNAME}")
        if is_comment_group(chat) and chat.linked_chat_id and chat.pinned_message:
            await bot.unpin_all_chat_messages(chat.id)

    async def run(self, bot: Bot):
        while True:
            self.wake.clear()
            try:
                await self.sweep(bot)
            except TelegramRetryAfter as exc:
                await asyncio.sleep(max(MIN_INTERVAL, exc.retry_after + 1))
                continue
            except TelegramAPIError as exc:
                log.warning("Не удалось проверить или снять закрепы в @%s (%s)", DISCUSSION_USERNAME, type(exc).__name__)
                await asyncio.sleep(CHECK_INTERVAL)
                continue
            await asyncio.sleep(MIN_INTERVAL)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=CHECK_INTERVAL - MIN_INTERVAL)
            except TimeoutError:
                pass

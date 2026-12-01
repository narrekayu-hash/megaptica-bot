"""Публикация и модерация комментариев привязанного канала."""
import asyncio
import logging
import time
from urllib.parse import urlsplit

from aiogram import F, BaseMiddleware, Bot, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.filters.command import CommandObject
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyParameters

from .. import settings
from ..actions import warn
from ..config import config
from ..db import db
from ..utils import is_admin, user_mention

router = Router(name="discussion")
router.message.filter(F.chat.type == "supergroup", ~F.chat.is_forum)
log = logging.getLogger(__name__)

USER_CONTENT = {
    "animation", "audio", "checklist", "contact", "dice", "document", "game",
    "location", "paid_media", "photo", "poll", "sticker", "story", "text",
    "venue", "video", "video_note", "voice",
}
OUTSIDE = "discussion_outside"
FIRST = "discussion_first"
WARNED_ALBUM = "discussion_warned_album"
TEMPLATE_HELP = (
    "Отправь одним сообщением:\n"
    "/commenttemplate Текст первого комментария\n"
    "---\n"
    "Правила | https://example.org/rules\n"
    "Гид | https://example.org/guide\n\n"
    "Одна кнопка на строку. /commenttemplate off выключает автокомментарий."
)
_albums: dict[tuple[int, str], list[Message]] = {}
_links: dict[int, tuple[int | None, float]] = {}
# Не даём одновременным сообщениям участника перезаписать счётчик предупреждений.
_warn_locks = [asyncio.Lock() for _ in range(32)]


def parse_template(raw: str) -> dict:
    text, separator, buttons = raw.replace("\r\n", "\n").partition("\n---\n")
    text = text.strip()
    rows = []
    if not separator or not 1 <= len(text.encode("utf-16-le")) // 2 <= 4096:
        raise ValueError("Нужен текст комментария до 4096 символов и строка «---» перед кнопками.")
    for line in buttons.splitlines():
        if not line.strip():
            continue
        label, pipe, url = line.partition("|")
        label, url = label.strip(), url.strip()
        parsed = urlsplit(url)
        if (not pipe or not label or not parsed.hostname
                or parsed.scheme not in {"https", "http", "tg"} or any(c.isspace() for c in url)):
            raise ValueError("Укажи название кнопки и полную ссылку через «|».")
        rows.append([label, url])
    if not rows:
        raise ValueError("Добавь хотя бы одну кнопку.")
    return {"text": text, "rows": rows}


def template_buttons(template: dict) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, url=url)] for label, url in template["rows"]
    ])


@router.message(Command("comments"))
async def configure(message: Message, command: CommandObject, bot: Bot):
    if not message.from_user or message.sender_chat or message.from_user.id not in config.owners:
        raise SkipHandler
    chat_id = message.chat.id
    mode = (command.args or "status").strip().lower()
    if mode == "off":
        await settings.put(chat_id, "discussion_channel", 0)
        _links.pop(chat_id, None)
        return await message.reply("Режим комментариев выключен.")
    if mode == "status":
        current = await settings.get(chat_id)
        enabled = "включён" if current["discussion_channel"] else "выключен"
        template = "сохранён" if current["discussion_template"] else "выключен"
        return await message.reply(f"Режим комментариев {enabled}. Шаблон {template}.\n"
                                   "/comments on — включить · /comments off — выключить")
    if mode != "on":
        return await message.reply("/comments on · /comments off · /comments status")

    group = await bot.get_chat(chat_id)
    if not group.linked_chat_id or group.is_forum:
        return await message.reply("Эта супергруппа должна быть привязана к каналу через «Обсуждение».")
    member = await bot.get_chat_member(chat_id, bot.id)
    if not getattr(member, "can_delete_messages", False) or not getattr(member, "can_restrict_members", False):
        return await message.reply("Сначала дай боту права удалять сообщения и блокировать участников.")
    await settings.put(chat_id, "spambot_cmd", True)
    await settings.put(chat_id, "discussion_channel", group.linked_chat_id)
    _links[chat_id] = (group.linked_chat_id, time.monotonic() + 300)
    return await message.reply("Режим комментариев и команда /бот включены. "
                               "Шаблон первого комментария задаётся через /commenttemplate.")


@router.message(Command("commenttemplate"))
async def set_template(message: Message, command: CommandObject):
    if not message.from_user or message.sender_chat or message.from_user.id not in config.owners:
        raise SkipHandler
    raw = (command.args or "").strip()
    if not raw:
        return await message.reply(TEMPLATE_HELP, parse_mode=None)
    if raw.lower() == "off":
        await settings.put(message.chat.id, "discussion_template", None)
        return await message.reply("Автокомментарий выключен.")
    try:
        template = parse_template(raw)
    except ValueError as exc:
        return await message.reply(f"⚠️ {exc}\n\n{TEMPLATE_HELP}", parse_mode=None)
    try:
        await message.reply(template["text"], reply_markup=template_buttons(template), parse_mode=None)
    except TelegramAPIError as exc:
        log.warning("Telegram не принял шаблон комментария: %s", exc)
        return await message.reply("Telegram не принял шаблон. Проверь текст и ссылки.")
    await settings.put(message.chat.id, "discussion_template", template)
    await message.reply("Шаблон сохранён для новых постов.")


async def post_first(bot: Bot, root: Message, template: dict, key: str):
    chat_id = root.chat.id
    if not await db.seen_add(chat_id, 0, FIRST, key, root.date.timestamp()):
        return
    try:
        await bot.send_message(
            chat_id, template["text"], parse_mode=None,
            reply_parameters=ReplyParameters(message_id=root.message_id, allow_sending_without_reply=False),
            reply_markup=template_buttons(template),
        )
    except TelegramAPIError:
        await db.seen_del(chat_id, 0, FIRST, key)
        log.exception("Не удалось оставить комментарий под сообщением %s в %s", root.message_id, chat_id)


async def on_forward(bot: Bot, message: Message, template: dict):
    if not message.media_group_id:
        await post_first(bot, message, template, f"post:{message.message_id}")
        return
    key = (message.chat.id, message.media_group_id)
    if key in _albums:
        _albums[key].append(message)
        return
    _albums[key] = [message]
    # У альбома несколько апдейтов. Комментарий нужен у первого сообщения альбома.
    try:
        await asyncio.sleep(0.7)
        root = min(_albums[key], key=lambda part: part.message_id)
        current = await settings.get(root.chat.id)
        if root.sender_chat and current["discussion_channel"] == root.sender_chat.id and current["discussion_template"]:
            await post_first(bot, root, current["discussion_template"], f"album:{message.media_group_id}")
    finally:
        _albums.pop(key, None)


async def outside_comments(message: Message) -> bool:
    parent = message.reply_to_message
    if parent:
        if parent.is_automatic_forward:
            return False
        return bool(await db.seen_ts(message.chat.id, 0, OUTSIDE, str(parent.message_id)))
    # У вложенного ответа Telegram может не прислать родителя целиком.
    # При наличии признаков ответа не удаляем его без подтверждения.
    return not any((message.message_thread_id, message.external_reply, message.quote,
                    message.reply_to_story, message.reply_to_checklist_task_id, message.reply_to_poll_option_id))


async def still_linked(bot: Bot, chat_id: int, channel: int) -> bool:
    now = time.monotonic()
    linked, expires = _links.get(chat_id, (None, 0))
    if now >= expires:
        try:
            linked = (await bot.get_chat(chat_id)).linked_chat_id
        except TelegramAPIError:
            log.warning("Не удалось проверить привязку канала к группе %s", chat_id)
            _links[chat_id] = (None, now + 30)
            return False
        _links[chat_id] = (linked, now + 300)
    return linked == channel


class CommentsOnly(BaseMiddleware):
    async def __call__(self, handler, event: Message, data):
        if event.chat.type != "supergroup" or event.chat.is_forum or event.ephemeral_message_id:
            return await handler(event, data)

        chat_id, user, sender = event.chat.id, event.from_user, event.sender_chat
        current = await settings.get(chat_id)
        channel, template = current["discussion_channel"], current["discussion_template"]
        if not channel:
            return await handler(event, data)

        bot: Bot = data["bot"]
        if event.is_automatic_forward:
            if template and sender and sender.id == channel:
                await on_forward(bot, event, template)
            return await handler(event, data)
        if (event.content_type not in USER_CONTENT or not await outside_comments(event)
                or not await still_linked(bot, chat_id, channel)):
            return await handler(event, data)

        await db.seen_add(chat_id, 0, OUTSIDE, str(event.message_id), event.date.timestamp())
        if (sender and sender.id == chat_id) or (not sender and user and (
                user.is_bot or await is_admin(bot, chat_id, user.id))):
            return await handler(event, data)
        try:
            if not await event.delete():
                return
        except TelegramAPIError as exc:
            log.warning("Не удалось удалить сообщение вне комментариев в %s: %s", chat_id, exc)
            return
        # Сообщение от имени канала можно удалить, но его автора Telegram не раскрывает.
        if not user or sender:
            return
        if event.media_group_id and not await db.seen_add(
                chat_id, user.id, WARNED_ALBUM, event.media_group_id, event.date.timestamp()):
            return
        async with _warn_locks[hash((chat_id, user.id)) % len(_warn_locks)]:
            await warn(bot, event.chat, user.id, user_mention(user),
                       "Сообщение вне комментариев. Открой пост в канале и нажми «Комментировать».")


"""Публикация и модерация комментариев привязанного канала."""
import asyncio
import logging
import time
from html import escape
from urllib.parse import urlsplit

from aiogram import F, BaseMiddleware, Bot, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.filters.command import CommandObject
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message

from .. import menu, settings
from ..actions import announce, warn
from ..config import config
from ..db import db
from ..utils import drop_admins, is_admin, send_content, user_mention

router = Router(name="discussion")
router.message.filter(F.chat.type == "supergroup", ~F.chat.is_forum)
log = logging.getLogger(__name__)

USER_CONTENT = {
    "animation", "audio", "checklist", "contact", "dice", "document", "game",
    "location", "paid_media", "photo", "poll", "sticker", "story", "text",
    "venue", "video", "video_note", "voice",
}
FIRST = "discussion_first"
WARNED_ALBUM = "discussion_warned_album"
WARNED_MESSAGE = "discussion_warned_message"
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


async def discover_profile(bot: Bot):
    try:
        chat = await bot.get_chat(f"@{settings.DISCUSSION_USERNAME}")
        membership = await bot.get_chat_member(chat.id, bot.id)
    except TelegramAPIError:
        return
    if membership.status not in {"left", "kicked"} and await settings.observe_discussion(chat):
        await menu.sync_chat(bot, chat.id)


class ObserveDiscussion(BaseMiddleware):
    async def __call__(self, handler, update, data):
        event = (update.message or update.edited_message or update.chat_member or update.my_chat_member
                 or update.message_reaction or update.message_reaction_count)
        chat = getattr(event, "chat", None)
        if chat and chat.type == "supergroup":
            if await settings.observe_discussion(chat):
                await menu.sync_chat(data["bot"], chat.id)
            if update.event_type in {"chat_member", "message_reaction", "message_reaction_count"}:
                if (await settings.get(chat.id))["discussion_only"]:
                    if update.event_type == "chat_member":
                        drop_admins(chat.id)
                    return
        return await handler(update, data)


def parse_template(raw: str) -> dict:
    text, separator, buttons = raw.replace("\r\n", "\n").partition("\n---\n")
    text = text.strip()
    if not separator or not 1 <= len(text.encode("utf-16-le")) // 2 <= 4096:
        raise ValueError("Нужен текст комментария до 4096 символов и строка «---» перед кнопками.")
    rows = parse_buttons(buttons)
    if not rows:
        raise ValueError("Добавь хотя бы одну кнопку.")
    return {"text": text, "rows": rows}


def parse_buttons(buttons: str) -> list:
    rows = []
    for line in buttons.splitlines():
        if not line.strip():
            continue
        label, pipe, url = line.partition("|")
        label, url = label.strip(), url.strip()
        if not pipe or not label or not valid_url(url, {"https", "http", "tg"}):
            raise ValueError("Укажи название кнопки и полную ссылку через «|».")
        rows.append([label, url])
    return rows


def valid_url(url: str, schemes: set[str]) -> bool:
    try:
        parsed = urlsplit(url)
        return bool(parsed.scheme in schemes and parsed.hostname and not any(c.isspace() for c in url))
    except ValueError:
        return False


def parse_article(raw: str) -> dict:
    label, pipe, url = raw.partition("|")
    title = label.strip() if pipe else "Открыть статью"
    url = (url if pipe else label).strip()
    if "\n" in title or not title or not valid_url(url, {"https", "http"}):
        raise ValueError("Отправь ссылку на статью или «Название | https://ссылка».")
    return {"title": title, "url": url}


def has_content(template: dict) -> bool:
    return any(template.get(key) for key in ("text", "rows", "article", "media"))


async def send_template(bot: Bot, chat_id: int, template: dict, reply_to=None):
    rows = template.get("rows", [])
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, url=url)] for label, url in rows
    ]) if rows else None
    text = template.get("text") or ""
    if not template.get("html"):
        text = escape(text)
    article, media = template.get("article"), template.get("media")
    preview = None
    if article:
        url = article["url"]
        link = f'<a href="{escape(url, quote=True)}">{escape(article["title"])}</a>'
        text = f"{text}\n\n{link}" if text else link
        if not media:
            preview = LinkPreviewOptions(is_disabled=False, url=url)
    if media:
        payload = {**media, "text": text or None}
    else:
        payload = {"kind": "text", "text": text or "Полезные ссылки"}
    await send_content(bot, chat_id, payload, reply_to=reply_to, allow_sending_without_reply=False,
                       reply_markup=markup, link_preview_options=preview)


async def check_permissions(bot: Bot, chat_id: int, choices: dict):
    try:
        member = await bot.get_chat_member(chat_id, bot.id)
    except TelegramAPIError as exc:
        raise ValueError("Не удалось проверить права бота в группе.") from exc
    if member.status != "administrator":
        raise ValueError("Сначала назначь бота администратором группы.")
    if (choices["discussion_delete"] or choices["spambot_cmd"]) and not member.can_delete_messages:
        raise ValueError("Дай боту право удалять сообщения или выключи удаление и команду /бот.")
    restrict = choices["spambot_cmd"] or (choices["discussion_warn"] and choices["warn_action"] != "reset")
    if restrict and not member.can_restrict_members:
        raise ValueError("Дай боту право блокировать участников для /бот и наказаний за лимит предупреждений.")


async def set_channel(bot: Bot, chat_id: int, enabled: bool):
    if not enabled:
        await settings.put(chat_id, "discussion_channel", 0)
        _links.pop(chat_id, None)
        return
    try:
        group = await bot.get_chat(chat_id)
    except TelegramAPIError as exc:
        raise ValueError("Не удалось проверить группу. Убедись, что бот добавлен в неё.") from exc
    if group.type != "supergroup" or not group.linked_chat_id or group.is_forum:
        raise ValueError("Эта супергруппа должна быть привязана к каналу через «Обсуждение».")
    await check_permissions(bot, chat_id, await settings.get(chat_id))
    await settings.put(chat_id, "discussion_channel", group.linked_chat_id)
    _links[chat_id] = (group.linked_chat_id, time.monotonic() + 300)


@router.message(Command("comments"))
async def configure(message: Message, command: CommandObject, bot: Bot):
    if not message.from_user or message.sender_chat or message.from_user.id not in config.owners:
        raise SkipHandler
    chat_id = message.chat.id
    mode = (command.args or "status").strip().lower()
    if mode == "off":
        await set_channel(bot, chat_id, False)
        return await message.reply("Режим комментариев выключен.")
    if mode == "status":
        current = await settings.get(chat_id)
        enabled = "включён" if current["discussion_channel"] else "выключен"
        return await message.reply(f"Режим комментариев {enabled}. "
                                   "Все настройки — в личке: /start → группа → «💬 Комментарии канала».")
    if mode != "on":
        return await message.reply("/comments on · /comments off · /comments status")

    try:
        await set_channel(bot, chat_id, True)
    except ValueError as exc:
        return await message.reply(str(exc))
    return await message.reply("Режим комментариев включён. "
                               "Все настройки — в личке: /start → группа → «💬 Комментарии канала».")


@router.message(Command("commenttemplate"))
async def set_template(message: Message, command: CommandObject, bot: Bot):
    if not message.from_user or message.sender_chat or message.from_user.id not in config.owners:
        raise SkipHandler
    raw = (command.args or "").strip()
    if not raw:
        return await message.reply(TEMPLATE_HELP, parse_mode=None)
    if raw.lower() == "off":
        await settings.put(message.chat.id, "discussion_autopost", False)
        return await message.reply("Автокомментарий выключен.")
    try:
        previous = (await settings.get(message.chat.id))["discussion_template"] or {}
        template = {**previous, **parse_template(raw), "html": False}
    except ValueError as exc:
        return await message.reply(f"⚠️ {exc}\n\n{TEMPLATE_HELP}", parse_mode=None)
    try:
        await send_template(bot, message.chat.id, template, reply_to=message.message_id)
    except TelegramAPIError as exc:
        log.warning("Telegram не принял шаблон комментария: %s", exc)
        return await message.reply("Telegram не принял шаблон. Проверь текст и ссылки.")
    await settings.put(message.chat.id, "discussion_template", template)
    await settings.put(message.chat.id, "discussion_autopost", True)
    await message.reply("Шаблон сохранён для новых постов.")


async def post_first(bot: Bot, root: Message, template: dict, key: str):
    chat_id = root.chat.id
    if not await db.seen_add(chat_id, 0, FIRST, key, root.date.timestamp()):
        return
    try:
        await send_template(bot, chat_id, template, reply_to=root.message_id)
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
        template = active_template(current)
        if root.sender_chat and current["discussion_channel"] == root.sender_chat.id and template:
            await post_first(bot, root, template, f"album:{message.media_group_id}")
    finally:
        _albums.pop(key, None)


def active_template(current: dict):
    template = current["discussion_template"]
    return template if current["discussion_autopost"] and template and has_content(template) else None


def outside_comments(message: Message) -> bool:
    # У вложенного ответа Telegram может не прислать родителя целиком.
    # При наличии признаков ответа не удаляем его без подтверждения.
    return not any((message.reply_to_message, message.message_thread_id, message.external_reply, message.quote,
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
        channel = current["discussion_channel"]
        if not channel:
            return await handler(event, data)

        bot: Bot = data["bot"]
        if event.is_automatic_forward:
            template = active_template(current)
            if template and sender and sender.id == channel:
                await on_forward(bot, event, template)
            return await handler(event, data)
        delete, issue_warn = current["discussion_delete"], current["discussion_warn"]
        if current["discussion_only"]:
            issue_warn = delete and issue_warn
        if (not (delete or issue_warn) or event.content_type not in USER_CONTENT or not outside_comments(event)
                or not await still_linked(bot, chat_id, channel)):
            return await handler(event, data)

        if (sender and sender.id == chat_id) or (not sender and user and (
                user.is_bot or await is_admin(bot, chat_id, user.id))):
            return await handler(event, data)
        if delete:
            try:
                if not await event.delete():
                    return
            except TelegramAPIError as exc:
                log.warning("Не удалось удалить сообщение вне комментариев в %s: %s", chat_id, exc)
                return
        # Сообщение от имени канала можно удалить, но его автора Telegram не раскрывает.
        if issue_warn and user and not sender:
            kind = WARNED_ALBUM if event.media_group_id else WARNED_MESSAGE
            ref = event.media_group_id or str(event.message_id)
            if await db.seen_add(chat_id, user.id, kind, ref, event.date.timestamp()):
                if current["discussion_only"]:
                    await announce(bot, chat_id, f"⚠️ {user_mention(user)}, "
                                                f"{escape(current['discussion_warn_reason'])}")
                    return
                async with _warn_locks[hash((chat_id, user.id)) % len(_warn_locks)]:
                    await warn(bot, event.chat, user.id, user_mention(user), current["discussion_warn_reason"],
                               public=current["discussion_warn_public"])
        if not delete:
            return await handler(event, data)

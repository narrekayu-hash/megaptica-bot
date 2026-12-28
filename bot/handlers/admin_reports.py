"""Обращения участников в тему админчата."""

import logging
import re
import time
from contextlib import suppress
from html import escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyParameters

from .. import settings
from ..actions import log
from ..utils import ephemeral, mention, thread_of, user_mention

router = Router(name="admin_reports")
logger = logging.getLogger(__name__)
REPORT_PATTERN = re.compile(r"^@admin(?:\s|$)", re.IGNORECASE)
REPORT_MEDIA = {"photo", "video", "animation", "document", "audio", "voice", "video_note", "sticker", "live_photo"}
_cooldown = {}


class ReportAction(CallbackData, prefix="admr"):
    action: str
    chat_id: int
    user_id: int


def report_buttons(url, action=None):
    row = []
    if url:
        row.append(InlineKeyboardButton(text="Перейти", url=url))
    if action:
        label = "Подтвердить бан" if action.action == "confirm" else "Забанить"
        row.append(InlineKeyboardButton(text=label, callback_data=action.pack()))
    return InlineKeyboardMarkup(inline_keyboard=[row]) if row else None


async def notify_reporter(bot: Bot, message: Message, text: str):
    with suppress(TelegramAPIError):
        await bot.send_message(message.chat.id, text, message_thread_id=thread_of(message),
                               ephemeral_message_parameters=ephemeral(message.from_user.id))


@router.message(F.text.regexp(REPORT_PATTERN))
async def report_to_admins(message: Message, bot: Bot):
    if not message.from_user or message.from_user.is_bot or message.sender_chat:
        return
    source = await settings.get(message.chat.id)
    if settings.chat_profile(source) == "admin":
        return
    destination = source["report_chat"]
    if not destination:
        return await notify_reporter(bot, message, "Обращения к админам здесь пока не настроены.")
    now = time.monotonic()
    author_key = (message.chat.id, message.from_user.id)
    if _cooldown.get(author_key, 0) > now:
        return
    for key, expires in list(_cooldown.items()):
        if expires <= now:
            _cooldown.pop(key, None)
    _cooldown[author_key] = now + 60

    original = message.reply_to_message
    target = original if original and not original.forum_topic_created else None
    url = (target or message).get_url()
    reason = REPORT_PATTERN.sub("", message.text, count=1).strip()
    text = f"🚩 <b>Нужен админ</b>\n{escape(message.chat.title or str(message.chat.id))}\n" \
           f"Позвал(а) {user_mention(message.from_user)}."
    if reason:
        text += f"\n\n<b>Обращение</b>\n{escape(reason[:650])}{'…' if len(reason) > 650 else ''}"
    action = None
    if target:
        if target.from_user and not target.sender_chat and not target.from_user.is_bot:
            text += f"\n\n<b>Автор сообщения</b> {user_mention(target.from_user)}"
            action = ReportAction(action="ask", chat_id=message.chat.id, user_id=target.from_user.id)
        if target.text or target.caption:
            body = target.text or target.caption
            excerpt = body[:1000] + ("…" if len(body) > 1000 else "")
            text += f"\n\n<blockquote expandable>{escape(excerpt)}</blockquote>"
    try:
        sent = await bot.send_message(destination["chat_id"], text, message_thread_id=destination["thread_id"],
                                      reply_markup=report_buttons(url, action))
    except TelegramAPIError as exc:
        _cooldown.pop(author_key, None)
        logger.warning("Не удалось отправить обращение из чата %s (%s)", message.chat.id, type(exc).__name__)
        return await notify_reporter(bot, message, "Мегаптица не смогла отправить обращение админам.")
    if target and target.content_type in REPORT_MEDIA:
        try:
            await bot.copy_message(destination["chat_id"], message.chat.id, target.message_id,
                                   message_thread_id=destination["thread_id"], disable_notification=True,
                                   caption="" if target.caption else None,
                                   reply_parameters=ReplyParameters(message_id=sent.message_id))
        except TelegramAPIError:
            logger.info("Вложение к обращению из чата %s недоступно для копирования", message.chat.id)
    await notify_reporter(bot, message, "✅ Админы получили обращение.")


@router.callback_query(ReportAction.filter())
async def on_report_action(cb: CallbackQuery, callback_data: ReportAction, bot: Bot):
    data = callback_data
    if not isinstance(cb.message, Message):
        return await cb.answer()
    destination = (await settings.get(data.chat_id))["report_chat"]
    if (not destination or destination["chat_id"] != cb.message.chat.id
            or (destination["thread_id"] or 1) != (thread_of(cb.message) or 1)):
        return await cb.answer("Тема обращений изменилась.", show_alert=True)
    try:
        admin = await bot.get_chat_member(data.chat_id, cb.from_user.id)
        if admin.status != "creator" and not getattr(admin, "can_restrict_members", False):
            return await cb.answer("Банить могут только админы исходного чата с правом блокировки.", show_alert=True)
        victim = await bot.get_chat_member(data.chat_id, data.user_id)
        if victim.status in {"creator", "administrator"} or victim.user.is_bot:
            return await cb.answer("Этого участника нельзя забанить через обращение.", show_alert=True)
        if victim.status == "kicked":
            return await cb.answer("Этот участник уже забанен.", show_alert=True)
        url = next((button.url for row in cb.message.reply_markup.inline_keyboard for button in row if button.url),
                   None) if cb.message.reply_markup else None
        if data.action == "ask":
            action = data.model_copy(update={"action": "confirm"})
            await cb.message.edit_reply_markup(reply_markup=report_buttons(url, action))
            return await cb.answer("Нажми «Подтвердить бан» для блокировки.")
        if data.action != "confirm":
            return await cb.answer()
        await bot.ban_chat_member(data.chat_id, data.user_id)
    except TelegramAPIError:
        return await cb.answer("Telegram отклонил действие. Проверь права Мегаптицы в исходном чате.", show_alert=True)
    await cb.answer("Участник забанен.")
    summary = f"🔨 {mention(data.user_id, victim.user.full_name)} забанен(а) по обращению. Админ — {user_mention(cb.from_user)}."
    with suppress(TelegramAPIError):
        await cb.message.edit_text(cb.message.html_text + "\n\n" + summary, reply_markup=report_buttons(url))
    with suppress(TelegramAPIError):
        await log(bot, await bot.get_chat(data.chat_id), summary)

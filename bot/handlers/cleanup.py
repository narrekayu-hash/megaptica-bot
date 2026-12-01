"""Личная панель администратора для очистки удалённых аккаунтов."""

import asyncio
from contextlib import suppress
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot, Router
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from .. import cleanup_jobs as jobs
from ..cleanup_mtproto import configured
from ..db import db

router = Router(name="cleanup")
HISTORY_PAGE = 6
TZ = ZoneInfo("Europe/Moscow")


class C(CallbackData, prefix="cleanup"):
    a: str
    c: int
    i: int = 0


def button(label: str, action: str, chat_id: int, value: int = 0):
    return InlineKeyboardButton(text=label, callback_data=C(a=action, c=chat_id, i=value).pack())


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def date(timestamp) -> str:
    return datetime.fromtimestamp(timestamp, TZ).strftime("%d.%m.%Y %H:%M МСК") if timestamp else "ещё нет"


async def overview(bot: Bot, chat_id: int):
    plan = await jobs.prefs(chat_id)
    last = await db.one("SELECT * FROM cleanup_runs WHERE chat_id=? AND scanned_at IS NOT NULL "
                        "ORDER BY scanned_at DESC, id DESC LIMIT 1", chat_id)
    last_cleaned = await db.one("SELECT cleaned_at FROM cleanup_runs WHERE chat_id=? AND cleaned_at IS NOT NULL "
                               "AND dry_run=0 ORDER BY cleaned_at DESC LIMIT 1", chat_id)
    active = await jobs.active(chat_id)
    count = None
    with suppress(TelegramAPIError, TimeoutError):
        async with asyncio.timeout(8):
            count = await bot.get_chat_member_count(chat_id)
    shown = active if active else last
    lines = ["<b>🧹 Очистка чата</b>", f"Всего участников: {jobs.number(count)}",
             f"Проверено: {jobs.number(shown['checked'] if shown else 0)}",
             f"Обнаружено удалённых: {jobs.number(shown['found'] if shown else 0)}",
             f"Последнее сканирование: {date(last['scanned_at'] if last else None)}",
             f"Последняя очистка: {date(last_cleaned['cleaned_at'] if last_cleaned else None)}",
             f"Автоматическая очистка: {jobs.PERIODS.get(plan['period'], 'выключена')}",
             "Режим: " + ("тестовый" if plan["dry_run"] else "удаление")]
    if plan["period"]:
        lines.append(f"Следующий запуск: {date(plan['next_at'])}")
    if last and not last["complete"]:
        lines.append("Последнее сканирование было частичным.")
    if not configured():
        lines.append("Для сканирования укажи на хостинге CLEANUP_API_ID и CLEANUP_API_HASH.")
    rows = [[button("🔍 Сканировать участников", "scan", chat_id)],
            [button("🧹 Удалить удалённые аккаунты", "remove", chat_id)],
            [button("⏱ Автоматическая очистка", "plan", chat_id)],
            [button("📋 История очисток", "history", chat_id)],
            [button("🧪 Тестовый режим", "mode", chat_id)],
            [button("⏹ Отменить операцию", "cancel", chat_id, active["id"] if active else 0)],
            [InlineKeyboardButton(text="« Назад", callback_data=f"p:chat:{chat_id}:")]]
    return "\n".join(lines), keyboard(rows)


def progress_view(row):
    text = jobs.summary(row)
    c, run_id = row["chat_id"], row["id"]
    rows = []
    if row["status"] == "confirm":
        label = "Проверить без удаления" if row["dry_run"] else f"Подтвердить удаление · до {row['found']}"
        rows.append([button(label, "approve", c, run_id)])
        if not row["dry_run"]:
            text += "\n\nПеред удалением каждый аккаунт будет проверен повторно."
    if row["status"] in jobs.LIVE:
        rows.append([button("⏹ Отменить операцию", "cancel", c, run_id)])
        rows.append([button("Обновить статус", "status", c, run_id)])
    if row["status"] not in ("scan", "clean"):
        rows.append([button("« Назад", "home", c)])
    return text, keyboard(rows)


async def edit_progress(bot: Bot, row):
    text, markup = progress_view(row)
    try:
        await bot.edit_message_text(text, chat_id=row["progress_chat"], message_id=row["progress_message"],
                                    reply_markup=markup)
    except TelegramRetryAfter as exc:
        # Промежуточный кадр можно пропустить. Финал или подтверждение обновляем после паузы.
        if row["status"] not in ("scan", "clean") and exc.retry_after <= 60:
            await asyncio.sleep(exc.retry_after + 1)
            latest = await jobs.current(row["id"])
            if latest and latest["status"] == row["status"]:
                with suppress(TelegramAPIError):
                    await bot.edit_message_text(text, chat_id=row["progress_chat"], message_id=row["progress_message"],
                                                reply_markup=markup)
    except TelegramAPIError:
        pass


async def history(chat_id: int, before_id: int):
    rows = await db.all(
        "SELECT * FROM cleanup_runs WHERE chat_id=? AND (?=0 OR id<?) ORDER BY id DESC LIMIT ?",
        chat_id, before_id, before_id, HISTORY_PAGE + 1)
    lines = ["<b>📋 История очисток</b>"]
    for row in rows[:HISTORY_PAGE]:
        mode = "авто" if row["automatic"] else "вручную"
        lines.append(f"\n{date(row['started'])} · {mode}\n{jobs.summary(row)}")
    if not rows:
        lines.append("Операций пока нет.")
    buttons = []
    if len(rows) > HISTORY_PAGE:
        buttons.append([button("Более ранние", "history", chat_id, rows[HISTORY_PAGE - 1]["id"])])
    buttons.append([button("« Назад", "home", chat_id)])
    return "\n".join(lines), keyboard(buttons)


async def plan_view(chat_id: int):
    plan = await jobs.prefs(chat_id)
    text = "<b>⏱ Автоматическая очистка</b>\n" + (
        "Сейчас выключена." if not plan["period"] else
        f"Сейчас: {jobs.PERIODS[plan['period']]}. Следующий запуск: {date(plan['next_at'])}.")
    text += ("\nТестовый режим: бот проверяет кандидатов и присылает отчёт."
             if plan["dry_run"] else
             "\nПосле сканирования бот удаляет только повторно проверенные аккаунты и присылает отчёт.")
    rows = [[button(label.capitalize(), period, chat_id)] for period, label in jobs.PERIODS.items()]
    rows += [[button("Выключить", "off", chat_id)], [button("« Назад", "home", chat_id)]]
    return text, keyboard(rows)


@router.callback_query(C.filter())
async def on_cleanup(cb: CallbackQuery, callback_data: C, bot: Bot, cleanup_service: jobs.Cleanup):
    if not cb.message or cb.message.chat.type != "private":
        return await cb.answer()
    a, c, i = callback_data.a, callback_data.c, callback_data.i
    try:
        async with asyncio.timeout(8):
            permitted = await jobs.permitted(bot, c, cb.from_user.id)
    except (TimeoutError, TelegramAPIError):
        permitted = False
    if not permitted:
        return await cb.answer("Нужны доступ к панели и право блокировать участников.", show_alert=True)
    if a == "scan":
        if not configured():
            return await cb.answer("Сначала укажи CLEANUP_API_ID и CLEANUP_API_HASH на хостинге.", show_alert=True)
        plan = await jobs.prefs(c)
        run_id = await cleanup_service.create(c, cb.from_user.id, bool(plan["dry_run"]),
                                              target=(cb.message.chat.id, cb.message.message_id))
        if run_id is None:
            return await cb.answer("В этой группе уже есть незавершённая операция.", show_alert=True)
        view = progress_view(await jobs.current(run_id))
        cleanup_service.launch(run_id)
    elif a in {"status", "remove", "cancel", "approve"}:
        row = await jobs.current(i) if i else await jobs.active(c)
        if not row or row["chat_id"] != c:
            return await cb.answer("Сначала запусти сканирование.", show_alert=True)
        if a == "cancel":
            await cb.answer("Останавливаю операцию.")
            await cleanup_service.cancel(c, row["id"])
            view = progress_view(await jobs.current(row["id"]))
        elif a == "approve":
            if not await cleanup_service.approve(c, row["id"], cb.from_user.id):
                return await cb.answer("Это подтверждение уже устарело.", show_alert=True)
            view = progress_view(await jobs.current(row["id"]))
        else:
            view = progress_view(row)
    elif a == "history":
        view = await history(c, i)
    elif a == "plan":
        view = await plan_view(c)
    elif a in jobs.PERIODS or a == "off":
        plan = await jobs.prefs(c)
        if a != "off" and not configured():
            return await cb.answer("Сначала укажи CLEANUP_API_ID и CLEANUP_API_HASH на хостинге.", show_alert=True)
        if a != "off" and not plan["dry_run"] and i == 0:
            view = (f"Включить автоматическое удаление <b>{jobs.PERIODS[a]}</b>?",
                    keyboard([[button("Подтвердить", a, c, 1)], [button("« Назад", "plan", c)]]))
        else:
            await jobs.save_prefs(c, cb.from_user.id, None if a == "off" else a, bool(plan["dry_run"]))
            if a == "off" and (row := await jobs.active(c)) and row["automatic"]:
                await cleanup_service.cancel(c, row["id"])
            view = await plan_view(c)
    elif a == "mode":
        plan = await jobs.prefs(c)
        view = ("<b>🧪 Тестовый режим</b>\nВ тестовом режиме бот проверяет каждый найденный аккаунт и считает, "
                "сколько можно удалить.", keyboard([
                    [button("Включить тестовый режим", "dry", c)]
                    if not plan["dry_run"] else [button("Перейти к удалению", "live", c)],
                    [button("« Назад", "home", c)]]))
    elif a == "live":
        view = ("Разрешить реальное удаление? Если расписание включено, оно перейдёт в этот режим.",
                keyboard([[button("Разрешить удаление", "enable", c)],
                          [button("« Назад", "mode", c)]]))
    elif a in {"dry", "enable"}:
        plan = await jobs.prefs(c)
        await jobs.save_prefs(c, cb.from_user.id, plan["period"], a == "dry")
        if a == "dry" and (row := await jobs.active(c)) and not row["dry_run"]:
            await cleanup_service.cancel(c, row["id"])
        view = await overview(bot, c)
    elif a == "home":
        view = await overview(bot, c)
    else:
        return await cb.answer()
    if a != "cancel":
        await cb.answer()
    with suppress(TelegramAPIError):
        await cb.message.edit_text(view[0], reply_markup=view[1])

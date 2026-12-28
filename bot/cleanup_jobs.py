"""Фоновые операции очистки и их восстановление из SQLite."""

import asyncio
import calendar
import logging
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError,
                                TelegramRetryAfter, TelegramServerError)
from aiogram.types import Chat
from telethon import errors as mt_errors

from . import settings
from .actions import log
from .cleanup_mtproto import TelegramParticipants, Unavailable
from .db import db
from .utils import can_manage

PERIODS = {"day": "ежедневно", "week": "раз в неделю", "month": "раз в месяц"}
LIVE = ("scan", "confirm", "clean")
PAGE_SIZE = 200
POLL_SECONDS = 20
PROGRESS_SECONDS = 5
REMOVE_INTERVAL = 0.75
LEASE_SECONDS = 120
TEMPORARY = (OSError, TimeoutError, TelegramNetworkError, TelegramServerError, mt_errors.ServerError)
RIGHTS_ERRORS = (mt_errors.ChatAdminRequiredError, mt_errors.ChannelPrivateError, TelegramForbiddenError)
logger = logging.getLogger(__name__)


def now() -> int:
    return int(time.time())


def next_run(period: str, start: int) -> int:
    date = datetime.fromtimestamp(start, timezone.utc)
    if period == "month":
        year, month = (date.year + 1, 1) if date.month == 12 else (date.year, date.month + 1)
        date = date.replace(year=year, month=month, day=min(date.day, calendar.monthrange(year, month)[1]))
    else:
        date += timedelta(days={"day": 1, "week": 7}[period])
    return int(date.timestamp())


async def prefs(chat_id: int) -> dict:
    row = await db.one("SELECT * FROM cleanup_settings WHERE chat_id=?", chat_id)
    return dict(row) if row else {"period": None, "next_at": None, "dry_run": 1}


async def save_prefs(chat_id: int, actor: int, period, dry_run: bool):
    due = next_run(period, now()) if period else None
    await db.execute(
        "INSERT INTO cleanup_settings VALUES(?, ?, ?, ?, ?) ON CONFLICT(chat_id) DO UPDATE SET "
        "actor_id=excluded.actor_id, period=excluded.period, next_at=excluded.next_at, dry_run=excluded.dry_run",
        chat_id, actor, period, due, int(dry_run))


async def active(chat_id: int):
    return await db.one("SELECT * FROM cleanup_runs WHERE chat_id=? AND status IN ('scan','confirm','clean')", chat_id)


async def current(run_id: int):
    return await db.one("SELECT * FROM cleanup_runs WHERE id=?", run_id)


async def permitted(bot, chat_id: int, actor: int) -> bool:
    if settings.chat_profile(await settings.get(chat_id)) != "group" or not await can_manage(bot, actor, chat_id):
        return False
    try:
        member = await bot.get_chat_member(chat_id, actor)
    except (TelegramBadRequest, TelegramForbiddenError):
        return False
    return member.status == "creator" or (
        member.status == "administrator" and bool(getattr(member, "can_restrict_members", False)))


async def verified_action(transport, channel, user_id: int, access_hash, dry_run: bool, guard=None) -> str:
    if access_hash is None or await transport.confirmed_deleted(channel, user_id, access_hash) is not True:
        return "skipped"
    if dry_run:
        return "eligible"
    if guard:
        await guard()
    await transport.remove(channel, user_id, access_hash)
    return "removed"


class RetryLater(Exception):
    pass


class LeaseLost(Exception):
    pass


class Cleanup:
    def __init__(self, bot, progress):
        self.bot = bot
        self.progress = progress
        self.transport = TelegramParticipants()
        self.workers: dict[int, asyncio.Task] = {}
        self.connection_lock = asyncio.Lock()
        self.worker_id = uuid4().hex
        self.stopping = False

    async def create(self, chat: int, actor: int, dry_run: bool, *, automatic=False, target=None):
        progress_chat, progress_message = target or (None, None)
        row = await db.one(
            "INSERT OR IGNORE INTO cleanup_runs(chat_id,actor_id,automatic,dry_run,status,started,"
            "progress_chat,progress_message) VALUES(?,?,?,?,'scan',?,?,?) RETURNING id",
            chat, actor, int(automatic), int(dry_run), now(), progress_chat, progress_message)
        await db.conn.commit()
        return row["id"] if row else None

    def launch(self, run_id: int):
        if run_id not in self.workers and not self.stopping:
            task = asyncio.create_task(self.run(run_id))
            self.workers[run_id] = task
            task.add_done_callback(lambda _: self.workers.pop(run_id, None))

    async def approve(self, chat_id: int, run_id: int, actor: int) -> bool:
        row = await db.one(
            "UPDATE cleanup_runs SET status='clean',actor_id=? WHERE id=? AND chat_id=? AND status='confirm' "
            "AND found>0 RETURNING id", actor, run_id, chat_id)
        await db.conn.commit()
        if row:
            self.launch(run_id)
        return bool(row)

    async def cancel(self, chat_id: int, run_id: int):
        row = await current(run_id)
        if not row or row["chat_id"] != chat_id or row["status"] not in LIVE:
            return
        await db.execute("UPDATE cleanup_runs SET status='cancelled',finished=?,retry_at=0 "
                         "WHERE id=? AND status IN ('scan','confirm','clean')", now(), run_id)
        # Реальный запрос, уже отправленный Telegram, может успеть выполниться до отмены.
        task = self.workers.get(run_id)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self.report_progress(run_id)

    async def close(self):
        self.stopping = True
        tasks = list(self.workers.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.transport.close()

    async def retry(self, run_id: int, call):
        attempt = 0
        while True:
            try:
                await self.claim(run_id)
                return await call()
            except (mt_errors.FloodWaitError, TelegramRetryAfter) as exc:
                seconds = exc.seconds if isinstance(exc, mt_errors.FloodWaitError) else exc.retry_after
                await db.execute("UPDATE cleanup_runs SET retry_at=?,problem='flood' WHERE id=?",
                                 now() + seconds + 1, run_id)
                await self.report_progress(run_id)
                await asyncio.sleep(seconds + 1)
                await self.claim(run_id)
                await db.execute("UPDATE cleanup_runs SET retry_at=0,problem=NULL WHERE id=?", run_id)
            except TEMPORARY as exc:
                attempt += 1
                if attempt >= 4:
                    await db.execute("UPDATE cleanup_runs SET retry_at=?,problem='temporary' WHERE id=?",
                                     now() + 60, run_id)
                    raise RetryLater from exc
                await asyncio.sleep(2 ** attempt)

    async def claim(self, run_id: int):
        timestamp = now()
        row = await db.one(
            "UPDATE cleanup_runs SET lease_owner=?,lease_until=? WHERE id=? AND status IN ('scan','clean') "
            "AND (lease_owner=? OR lease_until<=?) RETURNING id",
            self.worker_id, timestamp + LEASE_SECONDS, run_id, self.worker_id, timestamp)
        await db.conn.commit()
        if not row:
            raise LeaseLost

    async def report_progress(self, run_id: int):
        row = await current(run_id)
        if row and row["progress_message"]:
            await self.progress(self.bot, row)

    async def finish(self, run_id: int, status: str, problem=None):
        await db.execute(
            "UPDATE cleanup_runs SET status=?,finished=?,retry_at=0,"
            "problem=COALESCE(?,CASE WHEN problem IN ('temporary','flood') THEN NULL ELSE problem END) "
            "WHERE id=? AND status IN ('scan','confirm','clean')", status, now(), problem, run_id)
        await self.report_progress(run_id)

    async def run(self, run_id: int):
        async with self.connection_lock:
            row = await current(run_id)
            if not row or row["status"] not in ("scan", "clean"):
                return
            try:
                await self.claim(run_id)
                if row["retry_at"] > now():
                    await asyncio.sleep(row["retry_at"] - now())
                # Состояние восстанавливается после рестарта без использования старых прав.
                await db.execute(
                    "UPDATE cleanup_runs SET retry_at=0,"
                    "problem=CASE WHEN problem IN ('temporary','flood') THEN NULL ELSE problem END WHERE id=?", run_id)
                chat_id, actor = row["chat_id"], row["actor_id"]
                if not await self.retry(run_id, lambda: permitted(self.bot, chat_id, actor)):
                    await self.finish(run_id, "failed", "rights")
                    return
                chat = await self.retry(run_id, lambda: self.bot.get_chat(chat_id))
                if chat.type != "supergroup":
                    raise Unavailable("group")
                channel = await self.retry(run_id, lambda: self.transport.channel(chat_id, chat.username))
                if row["status"] == "scan":
                    await self.scan(row, channel)
                    row = await current(run_id)
                if row["status"] == "clean":
                    await self.clean(row, channel)
            except RetryLater:
                await self.report_progress(run_id)
            except LeaseLost:
                return
            except Unavailable as exc:
                await self.finish(run_id, "failed", exc.args[0])
            except RIGHTS_ERRORS:
                await self.finish(run_id, "failed", "rights")
            except Exception as exc:
                # Не выводим текст исключения, аргументы запросов, идентификаторы участников и сессию.
                logger.error("Ошибка операции очистки #%s (%s)", run_id, type(exc).__name__)
                await self.finish(run_id, "failed", "internal")
            finally:
                released = await db.one(
                    "UPDATE cleanup_runs SET lease_owner=NULL,lease_until=0 WHERE id=? AND lease_owner=? RETURNING id",
                    run_id, self.worker_id)
                await db.conn.commit()
                latest = await current(run_id)
                if released and latest and latest["automatic"] and latest["status"] in {"done", "failed"}:
                    ended = Chat(id=latest["chat_id"], type="supergroup")
                    await log(self.bot, ended, summary(latest), fallback_to_owners=True)

    async def scan(self, row, channel):
        run_id, chat_id = row["id"], row["chat_id"]
        await db.execute("DELETE FROM cleanup_candidates WHERE run_id=?", run_id)
        await db.execute(
            "UPDATE cleanup_runs SET total=NULL,checked=0,found=0,complete=0,problem=NULL WHERE id=?", run_id)
        before = await self.retry(run_id, lambda: self.bot.get_chat_member_count(chat_id))
        total, offset, found, complete = before, 0, 0, True
        problem = None
        seen: set[int] = set()
        returned: set[int] = set()
        pages = set()
        last_edit = 0.0
        await db.execute("UPDATE cleanup_runs SET total=? WHERE id=?", before, run_id)
        try:
            while True:
                page = await self.retry(run_id, lambda: self.transport.page(channel, offset, PAGE_SIZE))
                size = len(page.member_ids)
                if not size:
                    break
                signature = tuple(sorted(uid for uid in page.member_ids if uid is not None))
                repeated = bool(signature) and signature in pages
                checked_before = len(seen)
                pages.add(signature)
                returned.update(signature)
                entries = []
                for user in page.users:
                    if user.id in seen:
                        continue
                    seen.add(user.id)
                    if user.deleted is True:
                        entries.append((run_id, user.id, self.transport.candidate_hash(user)))
                if entries:
                    await db.conn.executemany(
                        "INSERT OR IGNORE INTO cleanup_candidates(run_id,user_id,access_hash) VALUES(?,?,?)",
                        entries)
                    found += len(entries)
                await db.execute("UPDATE cleanup_runs SET checked=?,found=? WHERE id=?", len(seen), found, run_id)
                if time.monotonic() - last_edit >= PROGRESS_SECONDS:
                    await self.report_progress(run_id)
                    last_edit = time.monotonic()
                offset += size
                if repeated and len(seen) == checked_before:
                    problem = "repeated"
                    break
                if not signature and offset >= before + PAGE_SIZE:
                    problem = "profiles"
                    break
                await asyncio.sleep(0.25)
        except (Unavailable, mt_errors.RPCError):
            problem = "list"
        try:
            total = await self.retry(run_id, lambda: self.bot.get_chat_member_count(chat_id))
        except (TelegramBadRequest, TelegramForbiddenError):
            complete = False
            problem = problem or "count"
        complete = complete and problem is None and len(seen) == before == total
        status = "done" if not found else "clean" if row["automatic"] else "confirm"
        timestamp = now()
        if not complete and problem is None:
            if total != before:
                problem = "changed"
            elif returned - seen:
                problem = "profiles"
            else:
                problem = "partial"
        await db.execute(
            "UPDATE cleanup_runs SET status=?,total=?,checked=?,found=?,complete=?,scanned_at=?,"
            "finished=?,problem=? WHERE id=? AND status='scan'", status, total, len(seen), found, int(complete), timestamp,
            timestamp if status == "done" else None, problem, run_id)
        await self.report_progress(run_id)

    async def clean(self, row, channel):
        run_id, chat_id = row["id"], row["chat_id"]
        if row["automatic"]:
            plan = await prefs(chat_id)
            if not plan["period"] or (not row["dry_run"] and plan["dry_run"]):
                return await self.finish(run_id, "cancelled")
        # При автозапуске между сканированием и очисткой права могли измениться.
        if not await self.retry(run_id, lambda: permitted(self.bot, chat_id, row["actor_id"])):
            return await self.finish(run_id, "failed", "rights")
        if not row["dry_run"] and not await self.retry(run_id, lambda: self.transport.can_remove(channel)):
            return await self.finish(run_id, "failed", "rights")
        last_edit = time.monotonic()
        last_rights_check = last_edit
        while True:
            batch = await db.all(
                "SELECT user_id,access_hash FROM cleanup_candidates WHERE run_id=? AND state='pending' "
                "ORDER BY user_id LIMIT 100", run_id)
            if not batch:
                break
            for candidate in batch:
                if time.monotonic() - last_rights_check >= 30:
                    if not await self.retry(run_id, lambda: permitted(self.bot, chat_id, row["actor_id"])):
                        return await self.finish(run_id, "failed", "rights")
                    last_rights_check = time.monotonic()
                uid, access_hash = candidate["user_id"], candidate["access_hash"]
                try:
                    # Повторный запуск запроса после FloodWait заново запрашивает признак deleted.
                    state = await self.retry(run_id, lambda: verified_action(
                        self.transport, channel, uid, access_hash, bool(row["dry_run"]), lambda: self.claim(run_id)))
                except (mt_errors.UserNotParticipantError, mt_errors.UserIdInvalidError, mt_errors.PeerIdInvalidError):
                    state = "skipped"
                except RIGHTS_ERRORS:
                    raise
                except mt_errors.RPCError as exc:
                    if exc.code >= 500 or exc.code < 0:
                        raise
                    state = "error"
                await db.execute(
                    "UPDATE cleanup_candidates SET state=?,access_hash=NULL WHERE run_id=? AND user_id=? "
                    "AND state='pending'", state, run_id, uid)
                if time.monotonic() - last_edit >= PROGRESS_SECONDS:
                    await self.report_progress(run_id)
                    last_edit = time.monotonic()
                await asyncio.sleep(REMOVE_INTERVAL)
        await db.execute("UPDATE cleanup_runs SET cleaned_at=? WHERE id=? AND status='clean'", now(), run_id)
        await self.finish(run_id, "done")

    async def scheduler(self):
        while True:
            try:
                for row in await db.all(
                        "SELECT id FROM cleanup_runs WHERE status IN ('scan','clean') AND retry_at<=? "
                        "AND lease_until<=? ORDER BY id", now(), now()):
                    self.launch(row["id"])
                for plan in await db.all(
                        "SELECT s.* FROM cleanup_settings s JOIN chats c USING(chat_id) "
                        "WHERE c.active=1 AND period IS NOT NULL AND next_at<=? ORDER BY next_at", now()):
                    run_id = await self.create(plan["chat_id"], plan["actor_id"], bool(plan["dry_run"]), automatic=True)
                    if run_id is not None:
                        await db.execute("UPDATE cleanup_settings SET next_at=? WHERE chat_id=? AND next_at=?",
                                         next_run(plan["period"], now()), plan["chat_id"], plan["next_at"])
                        self.launch(run_id)
            except Exception as exc:
                logger.error("Ошибка планировщика очистки (%s)", type(exc).__name__)
            await asyncio.sleep(POLL_SECONDS)


def number(value):
    return "неизвестно" if value is None else f"{value:,}".replace(",", " ")


def summary(row) -> str:
    status = row["status"]
    title = {"scan": "🔍 Сканирование участников…", "confirm": "🔍 Сканирование завершено",
             "clean": "🧹 Проверка удалённых аккаунтов…",
             "done": "🧹 Очистка завершена" if row["cleaned_at"] else "🔍 Сканирование завершено",
             "cancelled": "⏹ Операция отменена", "failed": "⚠️ Операция остановлена"}[status]
    lines = [f"<b>{title}</b>", f"Проверено участников: {number(row['checked'])} / {number(row['total'])}",
             f"Обнаружено удалённых аккаунтов: {number(row['found'])}"]
    if status == "scan" and row["total"]:
        percent = f"{min(100, row['checked'] * 100 / row['total']):.1f}".replace(".", ",")
        lines.append(f"Прогресс: {percent}%")
    if row["scanned_at"]:
        lines.append("Охват: полный по счётчику Telegram." if row["complete"] else "Охват: частичное сканирование.")
        if not row["complete"] and row["total"] is not None and row["checked"] < row["total"]:
            lines.append(f"Осталось без проверки по счётчику Telegram: {number(row['total'] - row['checked'])}.")
    if row["dry_run"]:
        lines.append("Тестовый режим. Удалений не будет.")
    if status in ("clean", "done", "cancelled", "failed") and (row["found"] or row["automatic"]):
        lines.extend([f"Успешно удалено: {number(row['removed'])}", f"Пропущено: {number(row['skipped'])}",
                      f"Ошибок: {number(row['errors'])}"])
        if row["dry_run"]:
            lines.append(f"Подтверждено для удаления: {number(row['eligible'])}")
    problem = {"session": "Проверь параметры MTProto на хостинге.",
               "group": "Telegram не дал MTProto-доступ к этой супергруппе. Можно настроить пользовательскую сессию.",
               "list": "Telegram не отдал весь список. Проверь права бота или попробуй пользовательскую сессию.",
               "partial": "Telegram закончил выдачу раньше, чем были проверены все участники.",
               "profiles": "Для части участников Telegram не вернул полные данные аккаунта.",
               "repeated": "Telegram повторил страницу списка. Проверка остановлена на доступных данных.",
               "changed": "Число участников изменилось во время сканирования.",
               "count": "Не удалось повторно сверить число участников с Telegram.",
               "rights": "Проверь право блокировать участников у администратора и аккаунта, подключённого через MTProto.",
               "temporary": "Временная ошибка. Бот продолжит автоматически.",
               "flood": "Telegram ограничил частоту запросов. Бот ждёт указанный сервером срок.",
               "internal": "Telegram или приложение остановили операцию."}.get(row["problem"])
    if problem:
        lines.append(problem)
    return "\n".join(lines)

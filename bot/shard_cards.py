"""Подключение пакета карточек осколков из хранилища бота."""

import asyncio
import hashlib
import logging
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from aiogram import Bot
from aiogram.types import BufferedInputFile

from . import settings, sky
from .ban_sync import SOURCE
from .config import config

log = logging.getLogger(__name__)
ARCHIVE_NAME = "sky-shard-cards.zip"
IMPORT_SETTING = "sky_shard_cards_import"
MAX_PHOTO_BYTES = 10 * 1024 * 1024


def archive_path() -> Path:
    return Path(config.db_path).parent / ARCHIVE_NAME


def read_manifest(path: Path):
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        stream.seek(0)
        with ZipFile(stream) as archive:
            allowed = {f"{key}.jpg": key for place in sky.MAP_NAMES for key in sky.shard_media_keys(place).values()}
            cards = {allowed[entry.filename]: {"kind": "photo", "archive_photo": entry.filename}
                     for entry in archive.infolist()
                     if entry.filename in allowed and 0 < entry.file_size <= MAX_PHOTO_BYTES}
    return digest, cards


async def import_archive(bot: Bot):
    path = archive_path()
    if not path.is_file():
        return
    digest, cards = await asyncio.to_thread(read_manifest, path)
    if not cards:
        log.warning("В архиве карточек осколков нет знакомых локаций и расписаний")
        return
    chat = await bot.get_chat(f"@{SOURCE}")
    if chat.type != "supergroup" or (chat.username or "").lower() != SOURCE:
        return
    current = await settings.get(chat.id)
    if current.get(IMPORT_SETTING) == digest:
        return
    await settings.put(chat.id, "sky_reminder_media", {**current["sky_reminder_media"], **cards})
    await settings.put(chat.id, IMPORT_SETTING, digest)
    log.info("Загружено карточек осколков: %s", len(cards))


def load_photo(member: str) -> BufferedInputFile:
    try:
        with ZipFile(archive_path()) as archive:
            entry = archive.getinfo(member)
            if not 0 < entry.file_size <= MAX_PHOTO_BYTES:
                raise ValueError("Недопустимый размер карточки осколка")
            return BufferedInputFile(archive.read(entry), filename=Path(member).name)
    except (BadZipFile, KeyError) as exc:
        raise ValueError("Карточка осколка недоступна в архиве") from exc

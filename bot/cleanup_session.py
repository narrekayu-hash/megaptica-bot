"""Интерактивная авторизация MTProto. Строка сессии записывается только в частный файл."""

import argparse
import asyncio
import os
from getpass import getpass
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession


async def authorize() -> str:
    client = TelegramClient(StringSession(), int(os.environ["CLEANUP_API_ID"]), os.environ["CLEANUP_API_HASH"],
                            receive_updates=False)
    await client.connect()
    try:
        phone = getpass("Телефон аккаунта Telegram (с кодом страны): ").strip()
        sent = await client.send_code_request(phone)
        try:
            await client.sign_in(phone=phone, code=getpass("Код Telegram: ").strip(),
                                 phone_code_hash=sent.phone_code_hash)
        except SessionPasswordNeededError:
            await client.sign_in(password=getpass("Пароль двухэтапной проверки Telegram: "))
        return client.session.save()
    finally:
        await client.disconnect()


def main():
    parser = argparse.ArgumentParser(description="Сохранить пользовательскую сессию для Мегаптицы")
    parser.add_argument("output", type=Path, help="имя нового файла в закрытой папке вне репозитория")
    args = parser.parse_args()
    output = args.output.resolve()
    if output.is_relative_to(Path(__file__).resolve().parents[1]) or output.exists():
        parser.error("Нужен новый файл вне репозитория.")
    load_dotenv()
    try:
        session = asyncio.run(authorize())
        fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(session)
    except Exception as exc:
        # Ошибки авторизации могут содержать параметры запросов.
        parser.exit(1, f"Сессия не сохранена ({type(exc).__name__}).\n")
    print("Сессия сохранена в закрытый файл.")


if __name__ == "__main__":
    main()

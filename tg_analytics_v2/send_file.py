"""
send_file.py — отправляет файл себе в «Избранное» Telegram.

    python send_file.py smartbotpro_отчёт_2025-2026.xlsx

Запускать из папки проекта (рядом с config.py). Использует копию сессии
smartbot_report.session (её создаёт smartbot_yearly_report.py); если копии нет,
делает её из основной сессии. main.py останавливать не нужно.
"""
import asyncio
import shutil
import sys
from pathlib import Path


async def main(path: str):
    from config import API_ID, API_HASH, SESSION_NAME
    from telethon import TelegramClient

    f = Path(path)
    if not f.exists():
        raise SystemExit(f"Файл не найден: {f}")
    if not Path("smartbot_report.session").exists():
        src = Path(f"{SESSION_NAME}.session")
        if not src.exists():
            raise SystemExit(f"Не найден файл сессии {src}. Запускайте из папки проекта.")
        shutil.copy(src, "smartbot_report.session")

    client = TelegramClient("smartbot_report", API_ID, API_HASH)
    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("Сессия не авторизована.")
    await client.send_file("me", str(f), caption=f.name)
    await client.disconnect()
    print(f"Отправлено в «Избранное»: {f.name}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("Использование: python send_file.py <файл>")
    asyncio.run(main(sys.argv[1]))

"""Запуск бота для проверки без Render и без публичного адреса.

Бот сам опрашивает Telegram (polling), вебхук не нужен. Используйте отдельного
тестового бота из @BotFather: его токен задаётся в API_TOKEN (переменная
окружения или файл .env).

    python run_local.py
"""
import asyncio
import os
import ssl

from aiohttp import ClientSession, TCPConnector

from DailyDoc import bot, dp, logger


async def main():
    if os.getenv("HTTPS_PROXY"):
        # aiogram сам не читает настройки прокси из окружения
        bot.session._session = ClientSession(
            connector=TCPConnector(ssl=ssl.create_default_context()), trust_env=True
        )
        bot.session._should_reset_connector = False

    try:
        webhook = await bot.get_webhook_info()
        if webhook.url:
            # При опросе Telegram требует снять вебхук, а это отключило бы рабочего бота
            raise SystemExit(
                "У этого бота включён вебхук, похоже, это рабочий бот. "
                "Создайте отдельного тестового в @BotFather."
            )
        me = await bot.get_me()
        logger.info(f"Тестовый запуск: откройте https://t.me/{me.username}")
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

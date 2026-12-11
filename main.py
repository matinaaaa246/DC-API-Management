import argparse
import asyncio
import logging
import sys

import uvicorn

from app.bot.telegram_bot import TelegramController
from app.config import settings
from app.runtime import AppRuntime


def setup_logging() -> None:
    # Ensure Windows consoles handle Persian/emoji logs without UnicodeEncodeError
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    logging.basicConfig(
        level=getattr(logging, settings.LOG_LEVEL, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.INFO)


async def run_all(enable_bot: bool = True) -> None:
    logger = logging.getLogger("dc-api-manager")
    runtime = AppRuntime()
    bot: TelegramController | None = None

    try:
        await runtime.startup(start_dedicated_servers=True)

        c1_count = len(await runtime.db.list_cookies("claude"))
        c2_count = len(await runtime.db.list_cookies("deepseek"))
        c3_count = len(await runtime.db.list_cookies("gemini"))
        api_count = len(await runtime.db.list_apis())
        logger.info(
            "DC API Management initialized | APIs=%d | COOKIES1(Claude)=%d | COOKIES2(DeepSeek)=%d | COOKIES3(Gemini)=%d",
            api_count,
            c1_count,
            c2_count,
            c3_count,
        )

        if enable_bot:
            if not settings.TELEGRAM_BOT_TOKEN:
                logger.warning("TELEGRAM_BOT_TOKEN is empty — Telegram bot will NOT start.")
            else:
                bot = TelegramController(runtime, settings.TELEGRAM_BOT_TOKEN)
                await bot.start()
                logger.info("Telegram Bot is online and listening for commands.")

        uv_config = uvicorn.Config(
            runtime.main_app,
            host=settings.API_HOST,
            port=settings.API_PORT,
            log_level="info",
            backlog=128,
            limit_concurrency=max(100, settings.MAX_CONCURRENT_REQUESTS * 2),
            timeout_keep_alive=30,
        )
        server = uvicorn.Server(uv_config)

        logger.info(
            "Main FastAPI Gateway listening on http://%s:%d",
            settings.API_HOST,
            settings.API_PORT,
        )

        await server.serve()
    finally:
        logger.info("Shutting down DC API Management...")
        if bot is not None:
            await bot.stop()
        await runtime.shutdown()
        logger.info("Shutdown complete.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="DC API Management (Claude + DeepSeek + Gemini + Telegram Bot)"
    )
    parser.add_argument("--no-bot", action="store_true", help="Run FastAPI Gateway without starting the Telegram bot")
    args = parser.parse_args()

    setup_logging()
    try:
        asyncio.run(run_all(enable_bot=not args.no_bot))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

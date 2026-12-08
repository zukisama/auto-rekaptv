"""Unified entry point: runs FastAPI Web Dashboard + optional Telegram Bot."""

from __future__ import annotations

import asyncio
import logging
import socket
import sys

import uvicorn

from app.config import load_config
from app.google_client import GoogleDriveClient
from app.job_manager import JobManager
from app.telegram_bot import RekapTelegramBot
from app.web_server import create_web_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("main")


async def serve() -> None:
    cfg = load_config()
    drive = GoogleDriveClient(cfg)
    job_manager = JobManager(drive)

    tg_bot: RekapTelegramBot | None = None
    telegram_active = False

    if cfg.telegram_bot_token:
        tg_bot = RekapTelegramBot(cfg, drive, job_manager)
        try:
            await tg_bot.start_async()
            telegram_active = True
        except Exception as exc:
            logger.error("Gagal menyalakan Telegram Bot: %s", exc)
            tg_bot = None
    else:
        logger.warning(
            "TELEGRAM_BOT_TOKEN masih kosong di .env — hanya Web Dashboard yang aktif."
        )

    web_app = create_web_app(drive, job_manager, telegram_active=telegram_active)
    uvi_config = uvicorn.Config(
        web_app,
        host=cfg.host,
        port=cfg.port,
        log_level="info",
    )
    server = uvicorn.Server(uvi_config)

    def _get_lan_ip() -> str | None:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                return s.getsockname()[0]
        except Exception:
            return None

    logger.info("====================================================")
    if cfg.host in ("0.0.0.0", "::"):
        logger.info("Web Dashboard (Lokal) : http://127.0.0.1:%s", cfg.port)
        lan_ip = _get_lan_ip()
        if lan_ip:
            logger.info("Web Dashboard (LAN)   : http://%s:%s", lan_ip, cfg.port)
    else:
        logger.info("Web Dashboard : http://%s:%s", cfg.host, cfg.port)
    logger.info("Telegram Bot  : %s", "AKTIF" if telegram_active else "NONAKTIF (isi TELEGRAM_BOT_TOKEN di .env)")
    logger.info("Google Auth   : %s", "SUDAH LOGIN" if drive.is_authenticated() else "BELUM LOGIN (klik Login Google di dashboard)")
    logger.info("====================================================")

    try:
        await server.serve()
    finally:
        if tg_bot is not None:
            await tg_bot.stop_async()


if __name__ == "__main__":
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        sys.exit(0)

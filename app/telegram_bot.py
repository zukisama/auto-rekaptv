from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from app.config import AppConfig, load_config
from app.excel_parser import (
    format_date_indonesian,
    list_excel_sheets,
    parse_user_date,
)
from app.google_client import GoogleDriveClient
from app.job_manager import JobManager, JobRecord

logger = logging.getLogger("telegram_bot")


@dataclass
class DraftSession:
    token: str
    chat_id: int
    date_iso: str
    report_name: str
    all_tvs: List[str]
    selected_tvs: List[str]
    sheet_name: str = "AUTO"
    available_sheets: List[str] = field(default_factory=list)


class RekapTelegramBot:
    def __init__(
        self,
        config: AppConfig,
        drive: GoogleDriveClient,
        job_manager: JobManager,
    ) -> None:
        self.config = config
        self.drive = drive
        self.job_manager = job_manager
        self._drafts: Dict[str, DraftSession] = {}
        self._app: Optional[Application] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def _is_allowed(self, update: Update) -> bool:
        cfg = load_config()
        allowed = cfg.telegram_allowed_user_ids
        if not allowed:
            return True
        user = update.effective_user
        return bool(user and user.id in allowed)

    async def _reject_if_unauthorized(self, update: Update) -> bool:
        if self._is_allowed(update):
            return False
        user_id = update.effective_user.id if update.effective_user else "?"
        msg = f"Maaf, akun Anda (ID: {user_id}) tidak memiliki akses ke bot ini."
        if update.message:
            await update.message.reply_text(msg)
        elif update.callback_query:
            await update.callback_query.answer(msg, show_alert=True)
        return True

    def _build_draft_keyboard(self, draft: DraftSession) -> InlineKeyboardMarkup:
        rows: List[List[InlineKeyboardButton]] = []

        # TV checkboxes (2 per row)
        selected_set = set(draft.selected_tvs)
        row_buf: List[InlineKeyboardButton] = []
        for idx, tv in enumerate(draft.all_tvs):
            mark = "✅" if tv in selected_set else "⬜"
            row_buf.append(
                InlineKeyboardButton(
                    f"{mark} {tv}",
                    callback_data=f"tv:{draft.token}:{idx}",
                )
            )
            if len(row_buf) == 2:
                rows.append(row_buf)
                row_buf = []
        if row_buf:
            rows.append(row_buf)

        # Select all / clear all
        rows.append(
            [
                InlineKeyboardButton("☑️ Pilih Semua TV", callback_data=f"all:{draft.token}"),
                InlineKeyboardButton("⬜ Kosongkan", callback_data=f"none:{draft.token}"),
            ]
        )

        # Sheet selector
        sheet_label = "Auto-detect" if draft.sheet_name == "AUTO" else draft.sheet_name
        rows.append(
            [
                InlineKeyboardButton(
                    f"📑 Sheet Excel: {sheet_label} (Klik Ganti)",
                    callback_data=f"sheetmenu:{draft.token}",
                )
            ]
        )

        # Run / Cancel
        rows.append(
            [
                InlineKeyboardButton(
                    f"🚀 Mulai Proses ({len(draft.selected_tvs)} TV)",
                    callback_data=f"run:{draft.token}",
                ),
                InlineKeyboardButton("❌ Batal", callback_data=f"cancel:{draft.token}"),
            ]
        )
        return InlineKeyboardMarkup(rows)

    def _build_draft_text(self, draft: DraftSession) -> str:
        sheet_label = "Auto-detect" if draft.sheet_name == "AUTO" else draft.sheet_name
        tv_list = ", ".join(draft.selected_tvs) if draft.selected_tvs else "(belum ada yang dipilih)"
        return (
            f"📅 <b>Konfirmasi Proses Rekap</b>\n"
            f"• Tanggal: <b>{draft.report_name}</b>\n"
            f"• Sheet sumber: <b>{sheet_label}</b>\n"
            f"• TV dipilih ({len(draft.selected_tvs)}): {tv_list}\n\n"
            f"Silakan centang/hapus TV di bawah, lalu klik <b>Mulai Proses</b>."
        )

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        user_id = update.effective_user.id if update.effective_user else "-"
        text = (
            "👋 <b>Auto Rekap Scoring TV Bot</b>\n\n"
            "Perintah yang tersedia:\n"
            "• <code>/proses 03-11-2026</code> — Pilih TV (checkbox) & sheet sebelum proses\n"
            "• <code>/cepat 03-11-2026</code> — Langsung proses semua TV (Auto-detect)\n"
            "• <code>/status</code> — Cek antrean & riwayat proses terakhir\n"
            "• Atau cukup kirim tanggal langsung, contoh: <code>03-11-2026</code>\n\n"
            f"🆔 User ID Telegram Anda: <code>{user_id}</code>"
        )
        await update.message.reply_text(text, parse_mode="HTML")

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        stats = self.job_manager.stats()
        recent = self.job_manager.list_jobs(limit=5)
        lines = [
            "📊 <b>Status Antrean Background</b>",
            f"Berjalan: {stats['running']} | Antre: {stats['queued']} | Selesai: {stats['completed']} | Gagal: {stats['failed']}",
            "",
        ]
        if not recent:
            lines.append("Belum ada riwayat proses.")
        else:
            icon_map = {
                "queued": "🕒",
                "running": "⏳",
                "completed": "✅",
                "failed": "❌",
            }
            for j in recent:
                ic = icon_map.get(j["status"], "•")
                extra = f" ({j['total_rows']:,} baris)" if j.get("total_rows") else f" ({j['progress']}%)"
                lines.append(f"{ic} <b>{j['report_name']}</b>{extra}")
                if j.get("google_sheet_url"):
                    lines.append(f"   🔗 {j['google_sheet_url']}")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)

    async def _open_draft(self, update: Update, raw_date: str) -> None:
        if not self.drive.is_authenticated():
            await update.message.reply_text(
                "⚠️ Google OAuth belum login. Jalankan login dulu di Web Dashboard "
                "(http://127.0.0.1:8000) atau jalankan <code>python auth_setup.py</code>.",
                parse_mode="HTML",
            )
            return

        try:
            parsed = parse_user_date(raw_date)
        except ValueError as exc:
            await update.message.reply_text(f"❌ {exc}")
            return

        cfg = load_config()
        token = uuid.uuid4().hex[:8]
        draft = DraftSession(
            token=token,
            chat_id=update.effective_chat.id,
            date_iso=parsed.isoformat(),
            report_name=format_date_indonesian(parsed),
            all_tvs=list(cfg.default_tv_channels),
            selected_tvs=list(cfg.default_tv_channels),
        )
        self._drafts[token] = draft
        await update.message.reply_text(
            self._build_draft_text(draft),
            parse_mode="HTML",
            reply_markup=self._build_draft_keyboard(draft),
        )

    async def cmd_proses(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        if not context.args:
            await update.message.reply_text(
                "Gunakan format: <code>/proses 03-11-2026</code>",
                parse_mode="HTML",
            )
            return
        await self._open_draft(update, " ".join(context.args))

    async def cmd_cepat(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        if not context.args:
            await update.message.reply_text(
                "Gunakan format: <code>/cepat 03-11-2026</code>",
                parse_mode="HTML",
            )
            return
        if not self.drive.is_authenticated():
            await update.message.reply_text(
                "⚠️ Google OAuth belum login. Login dulu lewat Web Dashboard atau <code>python auth_setup.py</code>.",
                parse_mode="HTML",
            )
            return
        try:
            parsed = parse_user_date(" ".join(context.args))
        except ValueError as exc:
            await update.message.reply_text(f"❌ {exc}")
            return

        cfg = load_config()
        status_msg = await update.message.reply_text(
            f"⏳ Memasukkan <b>{format_date_indonesian(parsed)}</b> ({len(cfg.default_tv_channels)} TV) ke antrean background...",
            parse_mode="HTML",
        )
        self._enqueue_with_telegram_updates(
            chat_id=update.effective_chat.id,
            status_message_id=status_msg.message_id,
            date_str=parsed.isoformat(),
            selected_tvs=list(cfg.default_tv_channels),
            sheet_name="AUTO",
        )

    async def on_plain_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        if not update.message or not update.message.text:
            return
        text = update.message.text.strip()
        try:
            parse_user_date(text)
        except ValueError:
            await update.message.reply_text(
                "Kirim tanggal seperti <code>03-11-2026</code> atau ketik <code>/proses 03-11-2026</code>.",
                parse_mode="HTML",
            )
            return
        await self._open_draft(update, text)

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        query = update.callback_query
        if not query or not query.data:
            return
        await query.answer()

        parts = query.data.split(":")
        action = parts[0]
        token = parts[1] if len(parts) > 1 else ""
        draft = self._drafts.get(token)
        if not draft:
            await query.edit_message_text("⚠️ Sesi tombol sudah kedaluwarsa. Kirim ulang tanggalnya.")
            return

        if action == "tv":
            idx = int(parts[2])
            tv = draft.all_tvs[idx]
            if tv in draft.selected_tvs:
                draft.selected_tvs = [x for x in draft.selected_tvs if x != tv]
            else:
                # Preserve canonical ordering
                new_set = set(draft.selected_tvs) | {tv}
                draft.selected_tvs = [x for x in draft.all_tvs if x in new_set]
            await query.edit_message_text(
                self._build_draft_text(draft),
                parse_mode="HTML",
                reply_markup=self._build_draft_keyboard(draft),
            )
            return

        if action == "all":
            draft.selected_tvs = list(draft.all_tvs)
            await query.edit_message_text(
                self._build_draft_text(draft),
                parse_mode="HTML",
                reply_markup=self._build_draft_keyboard(draft),
            )
            return

        if action == "none":
            draft.selected_tvs = []
            await query.edit_message_text(
                self._build_draft_text(draft),
                parse_mode="HTML",
                reply_markup=self._build_draft_keyboard(draft),
            )
            return

        if action == "sheetmenu":
            await query.edit_message_text("⏳ Mengambil daftar sheet dari Excel sumber...")
            try:
                cfg = load_config()
                cached = cfg.cache_dir_path / "source_titles.xlsx"
                await asyncio.to_thread(
                    self.drive.download_source_excel, cfg.source_excel_file_id, cached
                )
                sheets = await asyncio.to_thread(list_excel_sheets, cached, False)
                draft.available_sheets = [
                    s["name"] for s in sheets if not s["is_keyword_sheet"]
                ]
            except Exception as exc:
                await query.edit_message_text(
                    f"⚠️ Gagal membaca sheet: {exc}\n\n" + self._build_draft_text(draft),
                    parse_mode="HTML",
                    reply_markup=self._build_draft_keyboard(draft),
                )
                return

            kb_rows: List[List[InlineKeyboardButton]] = [
                [
                    InlineKeyboardButton(
                        f"{'✅ ' if draft.sheet_name == 'AUTO' else ''}Auto-detect (Rekomendasi)",
                        callback_data=f"setsheet:{draft.token}:AUTO",
                    )
                ]
            ]
            for idx, sname in enumerate(draft.available_sheets):
                mark = "✅ " if draft.sheet_name == sname else ""
                kb_rows.append(
                    [
                        InlineKeyboardButton(
                            f"{mark}{sname}",
                            callback_data=f"setsheet:{draft.token}:{idx}",
                        )
                    ]
                )
            kb_rows.append(
                [InlineKeyboardButton("⬅️ Kembali", callback_data=f"back:{draft.token}")]
            )
            await query.edit_message_text(
                f"📑 Pilih sheet bulan sumber untuk <b>{draft.report_name}</b>:",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(kb_rows),
            )
            return

        if action == "setsheet":
            sel = parts[2]
            if sel == "AUTO":
                draft.sheet_name = "AUTO"
            else:
                idx = int(sel)
                if 0 <= idx < len(draft.available_sheets):
                    draft.sheet_name = draft.available_sheets[idx]
            await query.edit_message_text(
                self._build_draft_text(draft),
                parse_mode="HTML",
                reply_markup=self._build_draft_keyboard(draft),
            )
            return

        if action == "back":
            await query.edit_message_text(
                self._build_draft_text(draft),
                parse_mode="HTML",
                reply_markup=self._build_draft_keyboard(draft),
            )
            return

        if action == "cancel":
            self._drafts.pop(token, None)
            await query.edit_message_text("❌ Proses dibatalkan.")
            return

        if action == "run":
            if not draft.selected_tvs:
                await query.answer("Pilih minimal 1 stasiun TV!", show_alert=True)
                return
            self._drafts.pop(token, None)
            await query.edit_message_text(
                f"🚀 <b>{draft.report_name}</b> masuk antrean background ({len(draft.selected_tvs)} TV)...",
                parse_mode="HTML",
            )
            self._enqueue_with_telegram_updates(
                chat_id=draft.chat_id,
                status_message_id=query.message.message_id,
                date_str=draft.date_iso,
                selected_tvs=draft.selected_tvs,
                sheet_name=draft.sheet_name,
            )

    def _enqueue_with_telegram_updates(
        self,
        chat_id: int,
        status_message_id: int,
        date_str: str,
        selected_tvs: List[str],
        sheet_name: str,
    ) -> None:
        last_edit_ts = [0.0]

        def on_update(job: JobRecord) -> None:
            if not self._loop or not self._app:
                return
            now = time.monotonic()
            is_terminal = job.status in ("completed", "failed")
            if not is_terminal and (now - last_edit_ts[0]) < 2.2:
                return
            last_edit_ts[0] = now
            asyncio.run_coroutine_threadsafe(
                self._push_job_update(chat_id, status_message_id, job),
                self._loop,
            )

        self.job_manager.enqueue(
            date_str=date_str,
            selected_tvs=selected_tvs,
            sheet_name=sheet_name,
            upload_to_drive=True,
            source="telegram",
            on_update=on_update,
        )

    async def _push_job_update(
        self,
        chat_id: int,
        status_message_id: int,
        job: JobRecord,
    ) -> None:
        if not self._app:
            return
        bot = self._app.bot

        if job.status in ("queued", "running"):
            text = (
                f"⏳ <b>Memproses {job.report_name}</b> ({job.progress}%)\n"
                f"{job.message}"
            )
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=status_message_id,
                    text=text,
                    parse_mode="HTML",
                )
            except Exception:
                pass
            return

        if job.status == "failed":
            text = (
                f"❌ <b>Gagal memproses {job.report_name}</b>\n"
                f"Alasan: {job.error or job.message}"
            )
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=status_message_id,
                    text=text,
                    parse_mode="HTML",
                )
            except Exception:
                await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
            return

        # Completed!
        lines = [
            f"✅ <b>Rekap {job.report_name} Selesai!</b>",
            f"📑 Sheet sumber: <b>{job.matched_sheet or job.sheet_name}</b>",
            f"📊 Total baris: <b>{job.total_rows:,}</b>",
            "",
        ]
        for tv, cnt in job.tv_counts.items():
            lines.append(f"• {tv}: <b>{cnt:,}</b> baris")
        if job.warnings:
            lines.append("")
            lines.append("⚠️ Catatan:")
            for w in job.warnings:
                lines.append(f"• {w}")
        if job.google_sheet_url:
            lines.append("")
            lines.append(f"🔗 <b>Google Sheets (Folder Zuki):</b>\n{job.google_sheet_url}")

        final_text = "\n".join(lines)
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=status_message_id,
                text=final_text,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception:
            await bot.send_message(
                chat_id=chat_id,
                text=final_text,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )

        # Send .xlsx file directly to chat
        if job.local_xlsx_path and Path(job.local_xlsx_path).exists():
            try:
                xlsx_path = Path(job.local_xlsx_path)
                with xlsx_path.open("rb") as fh:
                    await bot.send_document(
                        chat_id=chat_id,
                        document=fh,
                        filename=xlsx_path.name,
                        caption=f"📎 File Excel rekap {job.report_name}",
                    )
            except Exception as exc:
                logger.warning("Gagal mengirim file Excel ke Telegram: %s", exc)

    def build_application(self) -> Application:
        app = Application.builder().token(self.config.telegram_bot_token).build()
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("help", self.cmd_start))
        app.add_handler(CommandHandler("proses", self.cmd_proses))
        app.add_handler(CommandHandler("cepat", self.cmd_cepat))
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(CallbackQueryHandler(self.on_callback))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_plain_text))
        self._app = app
        return app

    async def start_async(self) -> None:
        self._loop = asyncio.get_running_loop()
        app = self.build_application()
        await app.initialize()
        await app.start()
        await app.updater.start_polling(drop_pending_updates=True)
        logger.info("Telegram bot polling aktif.")

    async def stop_async(self) -> None:
        if not self._app:
            return
        try:
            if self._app.updater and self._app.updater.running:
                await self._app.updater.stop()
            await self._app.stop()
            await self._app.shutdown()
        except Exception:
            pass

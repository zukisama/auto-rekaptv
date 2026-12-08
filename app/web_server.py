from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from app.config import BASE_DIR, load_config, save_settings_override
from app.excel_parser import list_excel_sheets
from app.google_client import GoogleDriveClient
from app.job_manager import JobManager

STATIC_DIR = BASE_DIR / "static"


class EnqueueJobRequest(BaseModel):
    dates: List[str] = Field(..., min_length=1)
    sheet_name: str = "AUTO"
    tv_channels: List[str] = Field(..., min_length=1)
    upload_to_drive: bool = True
    source: str = "web"


class UpdateSettingsRequest(BaseModel):
    source_excel_file_id: Optional[str] = None
    video_root_folder_id: Optional[str] = None
    output_drive_folder_id: Optional[str] = None
    default_tv_channels: Optional[List[str]] = None


class WhatsAppStatusUpdate(BaseModel):
    state: str  # connecting | qr | connected | disconnected
    number: Optional[str] = None


def create_web_app(
    drive: GoogleDriveClient,
    job_manager: JobManager,
    telegram_active: bool = False,
) -> FastAPI:
    app = FastAPI(title="Auto Rekap Scoring TV", version="1.0.0")
    auth_state = {"in_progress": False, "last_error": None}
    auth_lock = threading.Lock()
    wa_state = {"state": "disconnected", "number": None, "updated_at": 0.0}
    wa_lock = threading.Lock()

    @app.get("/", response_class=HTMLResponse)
    def index():
        html_path = STATIC_DIR / "index.html"
        if not html_path.exists():
            raise HTTPException(status_code=404, detail="index.html tidak ditemukan")
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/api/status")
    def get_status():
        cfg = load_config()
        drive.config = cfg
        account = drive.get_account_info()
        with wa_lock:
            wa_age = time.monotonic() - wa_state["updated_at"]
            wa_alive = wa_state["updated_at"] > 0 and wa_age <= 45.0
            wa_cur_state = wa_state["state"] if wa_alive else "disconnected"
            wa_info = {
                "connected": wa_cur_state == "connected",
                "state": wa_cur_state,
                "number": wa_state["number"] if wa_cur_state == "connected" else None,
            }
        return {
            "google_credentials_present": drive.has_credentials_file(),
            "google_authenticated": account is not None,
            "google_account": account,
            "auth_in_progress": auth_state["in_progress"],
            "auth_last_error": auth_state["last_error"],
            "telegram_active": telegram_active,
            "whatsapp": wa_info,
            "config": cfg.to_public_dict(),
            "stats": job_manager.stats(),
        }

    @app.post("/api/wa/status")
    def update_wa_status(payload: WhatsAppStatusUpdate):
        with wa_lock:
            wa_state["state"] = payload.state
            wa_state["number"] = payload.number
            wa_state["updated_at"] = time.monotonic()
        return {"ok": True}

    @app.post("/api/auth/login")
    def trigger_google_login():
        cfg = load_config()
        drive.config = cfg
        if not drive.has_credentials_file():
            raise HTTPException(
                status_code=400,
                detail="File credentials.json belum ada di folder proyek.",
            )

        with auth_lock:
            if auth_state["in_progress"]:
                return {"status": "already_running", "message": "Proses login sedang berlangsung di browser."}
            auth_state["in_progress"] = True
            auth_state["last_error"] = None

        def _run_auth():
            try:
                drive.authenticate_interactive()
            except Exception as exc:
                auth_state["last_error"] = str(exc)
            finally:
                with auth_lock:
                    auth_state["in_progress"] = False

        threading.Thread(target=_run_auth, daemon=True).start()
        return {
            "status": "started",
            "message": "Jendela login Google akan terbuka di browser. Silakan selesaikan persetujuan OAuth.",
        }

    @app.post("/api/auth/logout")
    def trigger_google_logout():
        cfg = load_config()
        drive.config = cfg
        drive.logout()
        with auth_lock:
            auth_state["last_error"] = None
        return {
            "status": "logged_out",
            "message": "Berhasil logout dari akun Google. Klik 'Login Google OAuth' untuk login dengan akun lain.",
        }

    @app.get("/api/sheets")
    def get_source_sheets(
        refresh: bool = Query(default=False),
        include_hidden: bool = Query(default=False),
    ):
        cfg = load_config()
        drive.config = cfg
        cached = cfg.cache_dir_path / "source_titles.xlsx"
        if refresh or not cached.exists():
            try:
                drive.download_source_excel(cfg.source_excel_file_id, cached)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Gagal mengunduh file Excel sumber: {exc}")

        try:
            sheets = list_excel_sheets(cached, include_hidden=include_hidden)
            return {"sheets": sheets}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Gagal membaca daftar sheet: {exc}")

    @app.get("/api/jobs")
    def list_jobs(limit: int = Query(default=50, ge=1, le=200)):
        return {
            "jobs": job_manager.list_jobs(limit=limit),
            "stats": job_manager.stats(),
        }

    @app.get("/api/jobs/{job_id}")
    def get_job_detail(job_id: str):
        job = job_manager.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job tidak ditemukan.")
        return job.to_dict()

    @app.post("/api/jobs")
    def enqueue_jobs(req: EnqueueJobRequest):
        cfg = load_config()
        drive.config = cfg
        if not drive.is_authenticated():
            raise HTTPException(
                status_code=401,
                detail="Belum login Google OAuth. Klik tombol 'Login Google' di kanan atas terlebih dahulu.",
            )

        created = []
        errors = []
        for raw_date in req.dates:
            try:
                job = job_manager.enqueue(
                    date_str=raw_date,
                    selected_tvs=req.tv_channels,
                    sheet_name=req.sheet_name,
                    upload_to_drive=req.upload_to_drive,
                    source=req.source or "web",
                )
                created.append(job.to_dict())
            except Exception as exc:
                errors.append({"date": raw_date, "error": str(exc)})

        if not created and errors:
            raise HTTPException(status_code=400, detail=errors[0]["error"])

        return {"created": created, "errors": errors}

    @app.delete("/api/jobs/{job_id}")
    def delete_job(job_id: str):
        try:
            ok = job_manager.delete_job(job_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not ok:
            raise HTTPException(status_code=404, detail="Job tidak ditemukan.")
        return {"deleted": True}

    @app.get("/api/jobs/{job_id}/download")
    def download_job_xlsx(job_id: str):
        job = job_manager.get_job(job_id)
        if not job or not job.local_xlsx_path:
            raise HTTPException(status_code=404, detail="File Excel tidak ditemukan.")
        path = Path(job.local_xlsx_path)
        if not path.exists():
            raise HTTPException(status_code=404, detail="File Excel lokal sudah tidak ada di disk.")
        return FileResponse(
            path=str(path),
            filename=path.name,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.post("/api/settings")
    def update_settings(req: UpdateSettingsRequest):
        updated = save_settings_override(req.model_dump(exclude_none=True))
        drive.config = updated
        return {"config": updated.to_public_dict()}

    return app

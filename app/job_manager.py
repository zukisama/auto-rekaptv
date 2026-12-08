from __future__ import annotations

import datetime
import json
import queue
import threading
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

from app.config import AppConfig, DATA_DIR, load_config
from app.excel_parser import format_date_indonesian, parse_user_date
from app.generator import run_report_generation
from app.google_client import GoogleDriveClient

JOBS_FILE = DATA_DIR / "jobs.json"

JobEventCallback = Callable[["JobRecord"], None]


@dataclass
class JobRecord:
    id: str
    target_date: str  # ISO YYYY-MM-DD
    report_name: str  # e.g. 03 November 2026
    sheet_name: str  # AUTO or specific sheet name
    selected_tvs: List[str]
    upload_to_drive: bool = True
    source: str = "web"  # "web" or "telegram"
    status: str = "queued"  # queued | running | completed | failed
    progress: int = 0
    message: str = "Menunggu antrean..."
    matched_sheet: Optional[str] = None
    tv_counts: Dict[str, int] = field(default_factory=dict)
    total_rows: int = 0
    local_xlsx_path: Optional[str] = None
    google_sheet_id: Optional[str] = None
    google_sheet_url: Optional[str] = None
    warnings: List[str] = field(default_factory=list)
    error: Optional[str] = None
    created_at: str = ""
    started_at: Optional[str] = None
    finished_at: Optional[str] = None

    def to_dict(self) -> dict:
        data = asdict(self)
        data["has_local_file"] = bool(
            self.local_xlsx_path and Path(self.local_xlsx_path).exists()
        )
        return data


class JobManager:
    """Thread-safe FIFO background job runner with JSON persistence and event hooks."""

    def __init__(self, drive: GoogleDriveClient) -> None:
        self.drive = drive
        self._lock = threading.Lock()
        self._jobs: Dict[str, JobRecord] = {}
        self._order: List[str] = []
        self._queue: queue.Queue[str] = queue.Queue()
        self._callbacks: Dict[str, List[JobEventCallback]] = {}
        self._load_history()

        self._worker = threading.Thread(
            target=self._worker_loop,
            name="rekap-bg-worker",
            daemon=True,
        )
        self._worker.start()

    def _load_history(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if not JOBS_FILE.exists():
            return
        try:
            raw_list = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
            for item in raw_list:
                item.pop("has_local_file", None)
                rec = JobRecord(**item)
                # Mark interrupted jobs from previous run as failed
                if rec.status in ("queued", "running"):
                    rec.status = "failed"
                    rec.error = "Proses terhenti saat aplikasi dimatikan."
                    rec.message = "Terhenti saat aplikasi restart."
                self._jobs[rec.id] = rec
                self._order.append(rec.id)
        except Exception:
            pass

    def _save_history(self) -> None:
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            # Keep last 100 jobs
            recent_ids = self._order[-100:]
            payload = [self._jobs[jid].to_dict() for jid in recent_ids if jid in self._jobs]
            JOBS_FILE.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _notify(self, job: JobRecord) -> None:
        with self._lock:
            cbs = list(self._callbacks.get(job.id, []))
        for cb in cbs:
            try:
                cb(job)
            except Exception:
                pass

    def enqueue(
        self,
        date_str: str,
        selected_tvs: List[str],
        sheet_name: str = "AUTO",
        upload_to_drive: bool = True,
        source: str = "web",
        on_update: Optional[JobEventCallback] = None,
    ) -> JobRecord:
        parsed_date = parse_user_date(date_str)
        if not selected_tvs:
            raise ValueError("Minimal pilih 1 stasiun TV.")

        job_id = uuid.uuid4().hex[:10]
        now_iso = datetime.datetime.now().isoformat(timespec="seconds")
        rec = JobRecord(
            id=job_id,
            target_date=parsed_date.isoformat(),
            report_name=format_date_indonesian(parsed_date),
            sheet_name=(sheet_name or "AUTO").strip() or "AUTO",
            selected_tvs=list(selected_tvs),
            upload_to_drive=upload_to_drive,
            source=source,
            status="queued",
            progress=0,
            message="Masuk antrean background...",
            created_at=now_iso,
        )

        with self._lock:
            self._jobs[job_id] = rec
            self._order.append(job_id)
            if on_update is not None:
                self._callbacks.setdefault(job_id, []).append(on_update)
            self._save_history()

        self._queue.put(job_id)
        return rec

    def list_jobs(self, limit: int = 50) -> List[dict]:
        with self._lock:
            ids = list(reversed(self._order[-limit:]))
            return [self._jobs[jid].to_dict() for jid in ids if jid in self._jobs]

    def get_job(self, job_id: str) -> Optional[JobRecord]:
        with self._lock:
            return self._jobs.get(job_id)

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return False
            if job.status in ("queued", "running"):
                raise ValueError("Tidak bisa menghapus job yang sedang berjalan.")
            del self._jobs[job_id]
            self._order = [x for x in self._order if x != job_id]
            self._callbacks.pop(job_id, None)
            self._save_history()
            return True

    def stats(self) -> dict:
        with self._lock:
            jobs = list(self._jobs.values())
        return {
            "queued": sum(1 for j in jobs if j.status == "queued"),
            "running": sum(1 for j in jobs if j.status == "running"),
            "completed": sum(1 for j in jobs if j.status == "completed"),
            "failed": sum(1 for j in jobs if j.status == "failed"),
        }

    def _worker_loop(self) -> None:
        while True:
            job_id = self._queue.get()
            try:
                self._execute_job(job_id)
            finally:
                self._queue.task_done()

    def _execute_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job.status = "running"
            job.progress = 2
            job.message = "Memulai proses..."
            job.started_at = datetime.datetime.now().isoformat(timespec="seconds")
            self._save_history()

        self._notify(job)

        def on_progress(pct: int, msg: str) -> None:
            with self._lock:
                job.progress = pct
                job.message = msg
            self._notify(job)

        try:
            cfg: AppConfig = load_config()
            self.drive.config = cfg
            target_date = datetime.date.fromisoformat(job.target_date)
            result = run_report_generation(
                config=cfg,
                drive=self.drive,
                target_date=target_date,
                selected_tvs=job.selected_tvs,
                sheet_name=job.sheet_name,
                upload_to_drive=job.upload_to_drive,
                progress_cb=on_progress,
            )
            with self._lock:
                job.status = "completed"
                job.progress = 100
                job.message = f"Selesai! {result.total_rows:,} baris diekspor."
                job.matched_sheet = result.matched_sheet
                job.tv_counts = result.tv_counts
                job.total_rows = result.total_rows
                job.local_xlsx_path = result.local_xlsx_path
                job.google_sheet_id = result.google_sheet_id
                job.google_sheet_url = result.google_sheet_url
                job.warnings = result.warnings
                job.finished_at = datetime.datetime.now().isoformat(timespec="seconds")
                self._save_history()
        except Exception as exc:
            with self._lock:
                job.status = "failed"
                job.error = str(exc)
                job.message = f"Gagal: {exc}"
                job.finished_at = datetime.datetime.now().isoformat(timespec="seconds")
                self._save_history()

        self._notify(job)
        with self._lock:
            self._callbacks.pop(job_id, None)

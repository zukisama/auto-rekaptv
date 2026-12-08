from __future__ import annotations

import datetime
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import openpyxl
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font

from app.config import AppConfig
from app.excel_parser import extract_titles_for_date, format_date_indonesian
from app.google_client import DriveFileItem, GoogleDriveClient

ProgressCallback = Callable[[int, str], None]

_GROUP_NUM_RE = re.compile(r"([A-Za-z])\s*(\d+)\s*$")


@dataclass
class TVScanResult:
    tv_name: str
    folder_id: Optional[str]
    folder_path: Optional[str]
    rows: List[Tuple[str, str]]  # list of (title, drive_link)
    total_files: int = 0
    unmatched_files: int = 0
    warning: Optional[str] = None


@dataclass
class GenerationResult:
    target_date: str
    report_name: str
    matched_sheet: str
    titles: List[str]
    tv_counts: Dict[str, int]
    total_rows: int
    local_xlsx_path: str
    google_sheet_id: Optional[str] = None
    google_sheet_url: Optional[str] = None
    warnings: List[str] = field(default_factory=list)


def parse_file_group_and_number(filename: str) -> Tuple[Optional[str], int, str]:
    """
    Extract trailing group letter + sequence number from video filename.
    Example: 'BANTEN TV 03 11 2026 A01.mp4' -> ('A', 1, 'BANTEN TV 03 11 2026 A01.mp4')
    """
    stem = Path(filename).stem.strip()
    m = _GROUP_NUM_RE.search(stem)
    if not m:
        return None, 999999, filename
    return m.group(1).upper(), int(m.group(2)), filename


def map_files_to_titles(
    files: List[DriveFileItem],
    titles: List[str],
) -> Tuple[List[Tuple[str, str]], int]:
    """
    Naturally sort Drive files by (group letter A..Z, integer index) and map
    group letter A->titles[0], B->titles[1], ..., F->titles[5].
    Returns (ordered list of (title, drive_link), unmatched_count).
    """
    parsed: List[Tuple[str, int, str, DriveFileItem]] = []
    unmatched = 0

    for item in files:
        letter, num, fname = parse_file_group_and_number(item.name)
        if letter is None:
            unmatched += 1
            continue
        idx = ord(letter) - ord("A")
        if idx < 0 or idx >= len(titles):
            unmatched += 1
            continue
        parsed.append((letter, num, fname, item))

    parsed.sort(key=lambda x: (x[0], x[1], x[2]))

    rows: List[Tuple[str, str]] = []
    for letter, _num, _fname, item in parsed:
        title = titles[ord(letter) - ord("A")]
        rows.append((title, item.web_view_link))

    return rows, unmatched


def _scan_single_tv(
    drive: GoogleDriveClient,
    root_folder_id: str,
    tv_name: str,
    target_date: datetime.date,
    titles: List[str],
) -> TVScanResult:
    folder_id, folder_path = drive.find_tv_date_folder(
        root_folder_id=root_folder_id,
        tv_name=tv_name,
        target_date=target_date,
    )
    if not folder_id:
        return TVScanResult(
            tv_name=tv_name,
            folder_id=None,
            folder_path=None,
            rows=[],
            total_files=0,
            warning=(
                f"Folder tanggal '{target_date.day:02d} {target_date.month:02d} {target_date.year}' "
                f"tidak ditemukan untuk {tv_name}."
            ),
        )

    files = drive.list_files_in_folder(folder_id)
    rows, unmatched = map_files_to_titles(files, titles)
    warn = None
    if not rows:
        warn = f"Folder {tv_name} ({folder_path}) ditemukan, tetapi tidak ada file video yang cocok."
    elif unmatched > 0:
        warn = f"{tv_name}: {unmatched} file dilewati karena format nama tidak sesuai pola A-F."

    return TVScanResult(
        tv_name=tv_name,
        folder_id=folder_id,
        folder_path=folder_path,
        rows=rows,
        total_files=len(files),
        unmatched_files=unmatched,
        warning=warn,
    )


def build_xlsx_workbook(
    output_path: Path,
    target_date: datetime.date,
    ordered_tv_results: List[TVScanResult],
) -> Path:
    """
    Build the exact .xlsx layout:
      - One worksheet per TV station (in requested order)
      - Rows 1..10 left empty
      - Starting Row 11:
          Col M (13): target_date formatted as dd-mmm-yyyy (e.g. 03-Nov-2026)
          Col R (18): Title
          Col S (19): Google Drive file URL
          Col T (20): TV station name
    Uses openpyxl write_only mode for high speed (~1-2s for 23,000 rows).
    """
    wb = openpyxl.Workbook(write_only=True)
    # Remove default sheet if write_only created one (write_only starts empty, but be safe)
    for sheet in list(wb.worksheets):
        wb.remove(sheet)

    default_font = Font(name="Arial", size=10)
    link_font = Font(name="Arial", size=10, color="1155CC", underline="single")

    created_any = False
    for res in ordered_tv_results:
        if not res.rows:
            continue
        ws = wb.create_sheet(title=res.tv_name[:31])
        created_any = True

        # Rows 1-10 intentionally blank
        for _ in range(10):
            ws.append([])

        # Rows 11+: M=col13 (idx 12), R=col18 (idx 17), S=col19 (idx 18), T=col20 (idx 19)
        for title, drive_link in res.rows:
            date_cell = WriteOnlyCell(ws, value=target_date)
            date_cell.number_format = "dd-mmm-yyyy"
            date_cell.font = default_font

            title_cell = WriteOnlyCell(ws, value=title)
            title_cell.font = default_font

            link_cell = WriteOnlyCell(ws, value=drive_link)
            link_cell.hyperlink = drive_link
            link_cell.font = link_font

            tv_cell = WriteOnlyCell(ws, value=res.tv_name)
            tv_cell.font = default_font

            ws.append(
                [
                    None, None, None, None, None, None,
                    None, None, None, None, None, None,
                    date_cell,
                    None, None, None, None,
                    title_cell,
                    link_cell,
                    tv_cell,
                ]
            )

    if not created_any:
        raise ValueError(
            "Tidak ada data video yang ditemukan untuk semua TV yang dipilih pada tanggal tersebut."
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(output_path))
    return output_path


def run_report_generation(
    config: AppConfig,
    drive: GoogleDriveClient,
    target_date: datetime.date,
    selected_tvs: List[str],
    sheet_name: Optional[str] = None,
    upload_to_drive: bool = True,
    progress_cb: Optional[ProgressCallback] = None,
) -> GenerationResult:
    def report_progress(pct: int, msg: str) -> None:
        if progress_cb:
            progress_cb(pct, msg)

    if not selected_tvs:
        raise ValueError("Minimal pilih 1 stasiun TV untuk diproses.")

    report_name = format_date_indonesian(target_date)
    report_progress(5, "Mengunduh file Excel sumber terbaru dari Google Drive...")

    cached_source = config.cache_dir_path / "source_titles.xlsx"
    drive.download_source_excel(config.source_excel_file_id, cached_source)

    report_progress(15, f"Membaca judul untuk tanggal {report_name}...")
    matched_sheet, titles = extract_titles_for_date(
        xlsx_path=cached_source,
        target_date=target_date,
        sheet_name=sheet_name,
    )

    report_progress(
        22,
        f"Ditemukan {len(titles)} judul dari sheet '{matched_sheet}'. "
        f"Memindai folder Drive untuk {len(selected_tvs)} TV secara paralel...",
    )

    results_by_tv: Dict[str, TVScanResult] = {}
    max_workers = max(1, min(5, len(selected_tvs)))
    completed_count = 0

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {
            executor.submit(
                _scan_single_tv,
                drive,
                config.video_root_folder_id,
                tv,
                target_date,
                titles,
            ): tv
            for tv in selected_tvs
        }

        for future in as_completed(future_map):
            tv = future_map[future]
            res = future.result()
            results_by_tv[tv] = res
            completed_count += 1
            pct = 22 + int((completed_count / len(selected_tvs)) * 53)  # 22..75%
            report_progress(
                pct,
                f"Selesai scan {tv} ({len(res.rows):,} file) [{completed_count}/{len(selected_tvs)}]",
            )

    ordered_results = [results_by_tv[tv] for tv in selected_tvs]
    warnings = [r.warning for r in ordered_results if r.warning]
    tv_counts = {r.tv_name: len(r.rows) for r in ordered_results}
    total_rows = sum(tv_counts.values())

    report_progress(80, f"Membuat file Excel lokal ({total_rows:,} baris)...")
    local_path = config.output_dir_path / f"{report_name}.xlsx"
    try:
        build_xlsx_workbook(local_path, target_date, ordered_results)
    except PermissionError:
        ts = datetime.datetime.now().strftime("%H%M%S")
        local_path = config.output_dir_path / f"{report_name}_{ts}.xlsx"
        build_xlsx_workbook(local_path, target_date, ordered_results)

    gsheet_id: Optional[str] = None
    gsheet_url: Optional[str] = None
    if upload_to_drive:
        report_progress(90, "Mengunggah & mengonversi ke Google Sheets di folder tujuan...")
        uploaded = drive.upload_xlsx_as_google_sheet(
            local_xlsx_path=local_path,
            sheet_title=report_name,
            output_folder_id=config.output_drive_folder_id,
        )
        gsheet_id = uploaded["id"]
        gsheet_url = uploaded["url"]

    report_progress(100, f"Selesai! Total {total_rows:,} baris berhasil dibuat.")
    return GenerationResult(
        target_date=target_date.isoformat(),
        report_name=report_name,
        matched_sheet=matched_sheet,
        titles=titles,
        tv_counts=tv_counts,
        total_rows=total_rows,
        local_xlsx_path=str(local_path),
        google_sheet_id=gsheet_id,
        google_sheet_url=gsheet_url,
        warnings=warnings,
    )

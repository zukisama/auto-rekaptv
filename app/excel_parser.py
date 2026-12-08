from __future__ import annotations

import datetime
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import openpyxl

from app.config import MONTHS_ID

_MONTH_NAME_TO_NUM: Dict[str, int] = {
    "jan": 1,
    "januari": 1,
    "january": 1,
    "feb": 2,
    "februari": 2,
    "february": 2,
    "mar": 3,
    "maret": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "mei": 5,
    "may": 5,
    "jun": 6,
    "juni": 6,
    "june": 6,
    "jul": 7,
    "juli": 7,
    "july": 7,
    "agu": 8,
    "agt": 8,
    "agustus": 8,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "okt": 10,
    "oktober": 10,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "des": 12,
    "desember": 12,
    "dec": 12,
    "december": 12,
}


def format_date_indonesian(d: datetime.date) -> str:
    """e.g., 03 November 2026"""
    return f"{d.day:02d} {MONTHS_ID[d.month]} {d.year}"


def parse_user_date(raw: str) -> datetime.date:
    """
    Parse user-entered dates in common Indonesian/ISO formats:
      - 03-11-2026 / 03/11/2026 / 03 11 2026 / 3-11-2026
      - 2026-11-03
      - 03 November 2026 / 3 Nov 2026 / 03-Nov-2026
    """
    text = raw.strip()
    if not text:
        raise ValueError("Tanggal tidak boleh kosong.")

    # ISO YYYY-MM-DD
    m_iso = re.fullmatch(r"(\d{4})[-/\s.](\d{1,2})[-/\s.](\d{1,2})", text)
    if m_iso:
        return datetime.date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))

    # DD-MM-YYYY or DD/MM/YYYY or DD MM YYYY
    m_dmy = re.fullmatch(r"(\d{1,2})[-/\s.](\d{1,2})[-/\s.](\d{4})", text)
    if m_dmy:
        return datetime.date(int(m_dmy.group(3)), int(m_dmy.group(2)), int(m_dmy.group(1)))

    # DD Month YYYY (e.g., 03 November 2026, 03-Nov-2026)
    m_txt = re.fullmatch(r"(\d{1,2})[-\s]+([A-Za-z]+)[-\s]+(\d{4})", text)
    if m_txt:
        mon_key = m_txt.group(2).lower()
        if mon_key in _MONTH_NAME_TO_NUM:
            return datetime.date(
                int(m_txt.group(3)),
                _MONTH_NAME_TO_NUM[mon_key],
                int(m_txt.group(1)),
            )

    raise ValueError(
        f"Format tanggal tidak dikenali: '{raw}'. "
        "Gunakan format DD-MM-YYYY (contoh: 03-11-2026) atau YYYY-MM-DD."
    )


def _cell_to_date(val) -> Optional[datetime.date]:
    if val is None:
        return None
    if isinstance(val, datetime.datetime):
        return val.date()
    if isinstance(val, datetime.date):
        return val
    if isinstance(val, (int, float)):
        # Excel date serial number (reasonable range: year 2000..2100)
        if 36526 <= val <= 73050:
            return datetime.date(1899, 12, 30) + datetime.timedelta(days=int(val))
        return None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return parse_user_date(s)
        except ValueError:
            return None
    return None


def list_excel_sheets(xlsx_path: Path, include_hidden: bool = False) -> List[dict]:
    """Return sheet names and visibility from the source Excel workbook."""
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        sheets: List[dict] = []
        for name in wb.sheetnames:
            ws = wb[name]
            is_visible = getattr(ws, "sheet_state", "visible") == "visible"
            if include_hidden or is_visible:
                sheets.append(
                    {
                        "name": name,
                        "visible": is_visible,
                        "is_keyword_sheet": name.strip().upper() == "KEYWORD",
                    }
                )
        return sheets
    finally:
        wb.close()


def _find_titles_in_worksheet(
    ws,
    target_date: datetime.date,
) -> Optional[List[str]]:
    """
    Scan columns B (index 1) and C (index 2) of a worksheet for target_date.
    When col B matches target_date, collect col C titles across that row
    and subsequent continuation rows (where col B is empty and col C is non-empty).
    """
    collecting = False
    titles: List[str] = []

    for row in ws.iter_rows(min_col=1, max_col=4, values_only=True):
        col_b = row[1] if len(row) > 1 else None
        col_c = row[2] if len(row) > 2 else None
        row_date = _cell_to_date(col_b)
        title_str = str(col_c).strip() if col_c is not None else ""

        if not collecting:
            if row_date == target_date:
                collecting = True
                if title_str and title_str.upper() != "JUDUL":
                    titles.append(title_str)
        else:
            # Stop once the next date block starts or col B has a new value
            if row_date is not None or (col_b is not None and str(col_b).strip() != ""):
                break
            if not title_str or title_str.upper() == "JUDUL":
                break
            titles.append(title_str)

    return titles if titles else None


def extract_titles_for_date(
    xlsx_path: Path,
    target_date: datetime.date,
    sheet_name: Optional[str] = None,
) -> Tuple[str, List[str]]:
    """
    Extract ordered list of titles (normally 6 titles for groups A-F) for target_date.
    If sheet_name is None or 'AUTO', automatically searches visible sheets (newest first),
    then hidden sheets (newest first).
    Returns (matched_sheet_name, titles).
    """
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        requested = (sheet_name or "").strip()
        is_auto = not requested or requested.upper() == "AUTO"

        visible_sheets = [
            name
            for name in wb.sheetnames
            if getattr(wb[name], "sheet_state", "visible") == "visible"
            and name.strip().upper() != "KEYWORD"
        ]
        hidden_sheets = [
            name
            for name in wb.sheetnames
            if getattr(wb[name], "sheet_state", "visible") != "visible"
            and name.strip().upper() != "KEYWORD"
        ]

        if not is_auto:
            if requested not in wb.sheetnames:
                raise ValueError(
                    f"Sheet '{requested}' tidak ditemukan di file Excel sumber. "
                    f"Sheet yang tersedia: {', '.join(visible_sheets)}"
                )
            found = _find_titles_in_worksheet(wb[requested], target_date)
            if found:
                return requested, found

            # Helpful hint: check if the date exists in another visible sheet
            for alt in reversed(visible_sheets):
                if alt == requested:
                    continue
                if _find_titles_in_worksheet(wb[alt], target_date):
                    raise ValueError(
                        f"Tanggal {format_date_indonesian(target_date)} tidak ditemukan "
                        f"di sheet '{requested}', tetapi ditemukan di sheet '{alt}'. "
                        "Silakan pilih sheet tersebut atau gunakan mode Auto-detect."
                    )
            raise ValueError(
                f"Tanggal {format_date_indonesian(target_date)} tidak ditemukan di sheet '{requested}'."
            )

        # AUTO mode: check visible sheets from newest to oldest first
        for candidate in reversed(visible_sheets):
            found = _find_titles_in_worksheet(wb[candidate], target_date)
            if found:
                return candidate, found

        # Fallback: check hidden sheets from newest to oldest
        for candidate in reversed(hidden_sheets):
            found = _find_titles_in_worksheet(wb[candidate], target_date)
            if found:
                return candidate, found

        raise ValueError(
            f"Tanggal {format_date_indonesian(target_date)} tidak ditemukan di sheet mana pun "
            f"pada file Excel sumber (dicek: {', '.join(visible_sheets)})."
        )
    finally:
        wb.close()

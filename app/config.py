from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BASE_DIR / ".env"
DATA_DIR = BASE_DIR / "data"
SETTINGS_OVERRIDE_PATH = DATA_DIR / "settings.json"

load_dotenv(ENV_PATH)

MONTHS_ID = {
    1: "Januari",
    2: "Februari",
    3: "Maret",
    4: "April",
    5: "Mei",
    6: "Juni",
    7: "Juli",
    8: "Agustus",
    9: "September",
    10: "Oktober",
    11: "November",
    12: "Desember",
}

MONTH_FOLDER_ALIASES = {
    1: ["JANUARI", "JAN", "JANUARY"],
    2: ["FEBRUARI", "FEB", "FEBRUARY"],
    3: ["MARET", "MAR", "MARCH"],
    4: ["APRIL", "APR"],
    5: ["MEI", "MAY"],
    6: ["JUNI", "JUN", "JUNE"],
    7: ["JULI", "JUL", "JULY"],
    8: ["AGUSTUS", "AGU", "AGT", "AUGUST", "AUG"],
    9: ["SEPTEMBER", "SEP", "SEPT"],
    10: ["OKTOBER", "OKT", "OCTOBER", "OCT"],
    11: ["NOVEMBER", "NOV"],
    12: ["DESEMBER", "DES", "DECEMBER", "DEC"],
}


@dataclass
class AppConfig:
    source_excel_file_id: str = "1FBMUotHXNAGeqpToqebYXsfa57OXsYg7"
    video_root_folder_id: str = "1xc50tCaN88cCnF8MSiX7Uvd1MULwpWZ3"
    output_drive_folder_id: str = "1fWsJRV1Pym-lm-SuSQV22VLeaQxcqhil"
    default_tv_channels: List[str] = field(
        default_factory=lambda: [
            "BANTEN TV",
            "MGS TV",
            "TV MU",
            "CAHAYA TV",
            "JAWAPOS TV",
        ]
    )
    google_credentials_file: str = "credentials.json"
    google_token_file: str = "token.json"
    local_output_dir: str = "outputs"
    host: str = "127.0.0.1"
    port: int = 8000
    telegram_bot_token: str = ""
    telegram_allowed_user_ids: List[int] = field(default_factory=list)

    @property
    def credentials_path(self) -> Path:
        p = Path(self.google_credentials_file)
        return p if p.is_absolute() else BASE_DIR / p

    @property
    def token_path(self) -> Path:
        p = Path(self.google_token_file)
        return p if p.is_absolute() else BASE_DIR / p

    @property
    def output_dir_path(self) -> Path:
        p = Path(self.local_output_dir)
        path = p if p.is_absolute() else BASE_DIR / p
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def cache_dir_path(self) -> Path:
        path = DATA_DIR / "cache"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def to_public_dict(self) -> dict:
        return {
            "source_excel_file_id": self.source_excel_file_id,
            "video_root_folder_id": self.video_root_folder_id,
            "output_drive_folder_id": self.output_drive_folder_id,
            "default_tv_channels": self.default_tv_channels,
            "local_output_dir": str(self.output_dir_path),
            "telegram_configured": bool(self.telegram_bot_token.strip()),
            "telegram_allowed_user_ids": self.telegram_allowed_user_ids,
        }


def _parse_int_list(raw: str) -> List[int]:
    result: List[int] = []
    for part in raw.split(","):
        s = part.strip()
        if s.isdigit():
            result.append(int(s))
    return result


def extract_drive_id(value: str) -> str:
    """Accept either a raw Drive/Sheets ID or a full Google Drive/Sheets URL."""
    s = value.strip()
    if not s:
        return s
    for marker in ("/folders/", "/d/"):
        if marker in s:
            tail = s.split(marker, 1)[1]
            return tail.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].strip()
    return s


def load_config() -> AppConfig:
    load_dotenv(ENV_PATH, override=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    channels_raw = os.getenv(
        "DEFAULT_TV_CHANNELS",
        "BANTEN TV,MGS TV,TV MU,CAHAYA TV,JAWAPOS TV",
    )
    channels = [c.strip() for c in channels_raw.split(",") if c.strip()]

    cfg = AppConfig(
        source_excel_file_id=extract_drive_id(
            os.getenv("SOURCE_EXCEL_FILE_ID", "1FBMUotHXNAGeqpToqebYXsfa57OXsYg7")
        ),
        video_root_folder_id=extract_drive_id(
            os.getenv("VIDEO_ROOT_FOLDER_ID", "1xc50tCaN88cCnF8MSiX7Uvd1MULwpWZ3")
        ),
        output_drive_folder_id=extract_drive_id(
            os.getenv("OUTPUT_DRIVE_FOLDER_ID", "1fWsJRV1Pym-lm-SuSQV22VLeaQxcqhil")
        ),
        default_tv_channels=channels,
        google_credentials_file=os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json"),
        google_token_file=os.getenv("GOOGLE_TOKEN_FILE", "token.json"),
        local_output_dir=os.getenv("LOCAL_OUTPUT_DIR", "outputs"),
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_allowed_user_ids=_parse_int_list(
            os.getenv("TELEGRAM_ALLOWED_USER_IDS", "")
        ),
    )

    if SETTINGS_OVERRIDE_PATH.exists():
        try:
            overrides = json.loads(SETTINGS_OVERRIDE_PATH.read_text(encoding="utf-8"))
            if overrides.get("source_excel_file_id"):
                cfg.source_excel_file_id = extract_drive_id(
                    overrides["source_excel_file_id"]
                )
            if overrides.get("video_root_folder_id"):
                cfg.video_root_folder_id = extract_drive_id(
                    overrides["video_root_folder_id"]
                )
            if overrides.get("output_drive_folder_id"):
                cfg.output_drive_folder_id = extract_drive_id(
                    overrides["output_drive_folder_id"]
                )
            if overrides.get("default_tv_channels"):
                cfg.default_tv_channels = [
                    str(x).strip()
                    for x in overrides["default_tv_channels"]
                    if str(x).strip()
                ]
        except Exception:
            pass

    return cfg


def save_settings_override(updates: dict) -> AppConfig:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    current: dict = {}
    if SETTINGS_OVERRIDE_PATH.exists():
        try:
            current = json.loads(SETTINGS_OVERRIDE_PATH.read_text(encoding="utf-8"))
        except Exception:
            current = {}

    for key in (
        "source_excel_file_id",
        "video_root_folder_id",
        "output_drive_folder_id",
    ):
        if key in updates and updates[key] is not None:
            current[key] = extract_drive_id(str(updates[key]))

    if "default_tv_channels" in updates and updates["default_tv_channels"]:
        current["default_tv_channels"] = [
            str(x).strip() for x in updates["default_tv_channels"] if str(x).strip()
        ]

    SETTINGS_OVERRIDE_PATH.write_text(
        json.dumps(current, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return load_config()

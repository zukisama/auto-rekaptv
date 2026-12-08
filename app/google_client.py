from __future__ import annotations

import datetime
import io
import re
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

from app.config import AppConfig, MONTH_FOLDER_ALIASES

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
]

FOLDER_MIME = "application/vnd.google-apps.folder"
GSHEET_MIME = "application/vnd.google-apps.spreadsheet"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@dataclass
class DriveFileItem:
    id: str
    name: str
    web_view_link: str


class GoogleDriveClient:
    """Thread-safe wrapper around Google Drive API v3."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._creds_lock = threading.Lock()
        self._local = threading.local()

    def has_credentials_file(self) -> bool:
        return self.config.credentials_path.exists()

    def is_authenticated(self) -> bool:
        if not self.config.token_path.exists():
            return False
        try:
            creds = Credentials.from_authorized_user_file(
                str(self.config.token_path), SCOPES
            )
            return bool(creds and (creds.valid or creds.refresh_token))
        except Exception:
            return False

    def get_credentials(
        self,
        allow_interactive: bool = False,
        force_reauth: bool = False,
    ) -> Credentials:
        with self._creds_lock:
            creds: Optional[Credentials] = None
            token_path = self.config.token_path
            if not force_reauth and token_path.exists():
                try:
                    creds = Credentials.from_authorized_user_file(
                        str(token_path), SCOPES
                    )
                except Exception:
                    creds = None

            if creds and creds.valid:
                return creds

            if creds and creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                    token_path.write_text(creds.to_json(), encoding="utf-8")
                    return creds
                except Exception:
                    # Refresh token kedaluwarsa / dicabut (mis. batas 7 hari mode Testing)
                    creds = None
                    try:
                        token_path.unlink(missing_ok=True)
                    except Exception:
                        pass

            if not allow_interactive:
                raise RuntimeError(
                    "Sesi Google OAuth belum aktif atau sudah kedaluwarsa. "
                    "Klik tombol 'Login Google OAuth' di Web Dashboard atau jalankan: python auth_setup.py"
                )

            if not self.config.credentials_path.exists():
                raise FileNotFoundError(
                    f"File credentials.json tidak ditemukan di: {self.config.credentials_path}"
                )

            flow = InstalledAppFlow.from_client_secrets_file(
                str(self.config.credentials_path), SCOPES
            )
            creds = flow.run_local_server(port=0, prompt="consent", open_browser=True)
            token_path.write_text(creds.to_json(), encoding="utf-8")
            return creds

    def authenticate_interactive(self) -> dict:
        """Always open a fresh browser OAuth consent flow and store token.json."""
        creds = self.get_credentials(allow_interactive=True, force_reauth=True)
        # Reset thread-local service so subsequent calls use fresh creds
        self._local = threading.local()
        service = build("drive", "v3", credentials=creds, cache_discovery=False)
        about = service.about().get(fields="user(displayName,emailAddress)").execute()
        return about.get("user", {})

    def logout(self) -> None:
        """Remove saved token.json and reset cached Drive service."""
        with self._creds_lock:
            try:
                self.config.token_path.unlink(missing_ok=True)
            except Exception:
                pass
            self._local = threading.local()

    def get_account_info(self) -> Optional[dict]:
        if not self.is_authenticated():
            return None
        try:
            service = self._get_service()
            about = service.about().get(fields="user(displayName,emailAddress)").execute()
            return about.get("user", {})
        except Exception:
            return None

    def _get_service(self):
        service = getattr(self._local, "drive_service", None)
        if service is None:
            creds = self.get_credentials(allow_interactive=False)
            service = build("drive", "v3", credentials=creds, cache_discovery=False)
            self._local.drive_service = service
        return service

    def download_source_excel(self, file_id: str, dest_path: Path) -> Path:
        """Download source Excel file (or export if converted to native Google Sheet)."""
        service = self._get_service()
        meta = service.files().get(
            fileId=file_id,
            fields="id,name,mimeType,modifiedTime",
            supportsAllDrives=True,
        ).execute()

        mime = meta.get("mimeType", "")
        if mime == GSHEET_MIME:
            request = service.files().export_media(fileId=file_id, mimeType=XLSX_MIME)
        else:
            request = service.files().get_media(fileId=file_id, supportsAllDrives=True)

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.with_suffix(".tmp.xlsx")
        with io.FileIO(str(tmp_path), "wb") as fh:
            downloader = MediaIoBaseDownload(fh, request, chunksize=4 * 1024 * 1024)
            done = False
            while not done:
                _, done = downloader.next_chunk()

        tmp_path.replace(dest_path)
        return dest_path

    def list_subfolders(self, parent_id: str) -> List[Dict[str, str]]:
        service = self._get_service()
        folders: List[Dict[str, str]] = []
        page_token: Optional[str] = None
        query = (
            f"'{parent_id}' in parents and mimeType = '{FOLDER_MIME}' "
            f"and trashed = false"
        )
        while True:
            resp = service.files().list(
                q=query,
                pageSize=1000,
                fields="nextPageToken, files(id, name)",
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ).execute()
            folders.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return folders

    def list_files_in_folder(self, folder_id: str) -> List[DriveFileItem]:
        """Fast paginated listing of all non-folder files in a Drive folder."""
        service = self._get_service()
        items: List[DriveFileItem] = []
        page_token: Optional[str] = None
        query = (
            f"'{folder_id}' in parents and mimeType != '{FOLDER_MIME}' "
            f"and trashed = false"
        )
        while True:
            resp = service.files().list(
                q=query,
                pageSize=1000,
                fields="nextPageToken, files(id, name, webViewLink)",
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ).execute()
            for f in resp.get("files", []):
                fid = f["id"]
                link = f.get("webViewLink") or (
                    f"https://drive.google.com/file/d/{fid}/view?usp=drivesdk"
                )
                items.append(DriveFileItem(id=fid, name=f["name"], web_view_link=link))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return items

    @staticmethod
    def _normalize_name(name: str) -> str:
        return re.sub(r"\s+", " ", name.strip()).upper()

    @staticmethod
    def _matches_date_folder(folder_name: str, target_date: datetime.date) -> bool:
        cleaned = re.sub(r"[-_./\s]+", " ", folder_name.strip())
        d = f"{target_date.day:02d}"
        m = f"{target_date.month:02d}"
        y = f"{target_date.year}"
        d_unpadded = str(target_date.day)
        m_unpadded = str(target_date.month)
        candidates = {
            f"{d} {m} {y}",
            f"{d_unpadded} {m} {y}",
            f"{d} {m_unpadded} {y}",
            f"{d_unpadded} {m_unpadded} {y}",
            f"{y} {m} {d}",
        }
        return cleaned in candidates

    def find_tv_date_folder(
        self,
        root_folder_id: str,
        tv_name: str,
        target_date: datetime.date,
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Locate the DD MM YYYY folder for a specific TV channel under root_folder_id.
        Expected hierarchy:
          Root / <TV_NAME> / <YEAR> / <MONTH> / [PART X /] <DD MM YYYY>
        Falls back to bounded BFS if folder structure varies slightly.
        Returns (folder_id, resolved_path_str).
        """
        tv_folders = self.list_subfolders(root_folder_id)
        norm_tv = self._normalize_name(tv_name)
        tv_folder = next(
            (f for f in tv_folders if self._normalize_name(f["name"]) == norm_tv),
            None,
        )
        if not tv_folder:
            return None, None

        # Fast path: Year -> Month -> (Direct or PART *) -> DD MM YYYY
        year_str = str(target_date.year)
        month_aliases = set(MONTH_FOLDER_ALIASES.get(target_date.month, []))

        year_folders = self.list_subfolders(tv_folder["id"])
        year_folder = next(
            (f for f in year_folders if self._normalize_name(f["name"]) == year_str),
            None,
        )

        search_roots: List[Tuple[str, str]] = []
        if year_folder:
            month_folders = self.list_subfolders(year_folder["id"])
            matched_months = [
                f
                for f in month_folders
                if self._normalize_name(f["name"]) in month_aliases
                or any(
                    self._normalize_name(f["name"]).startswith(alias)
                    for alias in month_aliases
                )
            ]
            for mf in matched_months:
                search_roots.append(
                    (mf["id"], f"{tv_folder['name']}/{year_folder['name']}/{mf['name']}")
                )

            # Check adjacent month too (e.g., edge dates around month boundary)
            for mf in month_folders:
                if mf not in matched_months:
                    search_roots.append(
                        (
                            mf["id"],
                            f"{tv_folder['name']}/{year_folder['name']}/{mf['name']}",
                        )
                    )
        else:
            search_roots.append((tv_folder["id"], tv_folder["name"]))

        # BFS search within matched month(s) first (depth <= 3 covers PART 1 / DD MM YYYY)
        for start_id, start_path in search_roots:
            found = self._bfs_find_date_folder(
                start_id, start_path, target_date, max_depth=3
            )
            if found[0]:
                return found

        return None, None

    def _bfs_find_date_folder(
        self,
        start_folder_id: str,
        start_path: str,
        target_date: datetime.date,
        max_depth: int = 3,
    ) -> Tuple[Optional[str], Optional[str]]:
        queue = deque([(start_folder_id, start_path, 0)])
        while queue:
            folder_id, path_str, depth = queue.popleft()
            if depth >= max_depth:
                continue
            children = self.list_subfolders(folder_id)
            for child in children:
                child_path = f"{path_str}/{child['name']}"
                if self._matches_date_folder(child["name"], target_date):
                    return child["id"], child_path
            for child in children:
                queue.append((child["id"], f"{path_str}/{child['name']}", depth + 1))
        return None, None

    def upload_xlsx_as_google_sheet(
        self,
        local_xlsx_path: Path,
        sheet_title: str,
        output_folder_id: str,
    ) -> dict:
        """
        Upload a local .xlsx file to Google Drive and convert it to a native
        Google Spreadsheet inside output_folder_id in a single API request.
        """
        service = self._get_service()
        metadata = {
            "name": sheet_title,
            "mimeType": GSHEET_MIME,
            "parents": [output_folder_id],
        }
        media = MediaFileUpload(
            str(local_xlsx_path),
            mimetype=XLSX_MIME,
            resumable=True,
        )
        created = (
            service.files()
            .create(
                body=metadata,
                media_body=media,
                fields="id, name, webViewLink",
                supportsAllDrives=True,
            )
            .execute()
        )
        file_id = created["id"]
        link = created.get("webViewLink") or (
            f"https://docs.google.com/spreadsheets/d/{file_id}/edit"
        )
        return {
            "id": file_id,
            "name": created.get("name", sheet_title),
            "url": link,
        }

"""Built-in direct Google Drive OAuth uploader with verification and safe local cleanup."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from .cleanup import (
    CLIP_DATE_RE,
    DATE_DIR_RE,
    SAVED_CLIPS_DIR_NAME,
    is_protected_clip,
    list_video_files,
    prune_empty_date_dirs,
)
from .config import BASE_DIR, AppConfig, load_state, save_state

TOKEN_PATH = BASE_DIR / "gdrive_token.json"
SCOPES = ["https://www.googleapis.com/auth/drive.file"]
MAX_TRACKED_KEYS = 4000


@dataclass
class DriveStatus:
    connected: bool
    account_email: str
    folder_name: str
    uploading_file: Optional[str]
    queue_count: int
    uploaded_count: int
    uploaded_bytes: int
    last_upload_ts: Optional[float]
    last_error: str


def is_gdrive_desktop_path(path: Path) -> bool:
    """Detect whether a local folder appears to live inside Google Drive for Desktop."""
    parts = [p.lower() for p in path.parts]
    return any(p in ("my drive", "google drive", "shared drives") for p in parts)


def is_gdrive_connected() -> bool:
    return TOKEN_PATH.is_file()


def disconnect_google_drive() -> None:
    if TOKEN_PATH.is_file():
        TOKEN_PATH.unlink()
    state = load_state()
    state.pop("gdrive_email", None)
    save_state(state)


def _load_google_libs():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    return Request, Credentials, InstalledAppFlow, build, MediaFileUpload


def connect_google_drive(client_secrets_path: str) -> tuple[bool, str]:
    """Run browser OAuth flow using a user-supplied Desktop client_secret.json."""
    secrets = Path(client_secrets_path)
    if not secrets.is_file():
        return False, "Please select a valid Google OAuth client_secret.json file first."
    try:
        _, _, InstalledAppFlow, build, _ = _load_google_libs()
        flow = InstalledAppFlow.from_client_secrets_file(str(secrets), SCOPES)
        creds = flow.run_local_server(port=0, open_browser=True)
        TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")

        service = build("drive", "v3", credentials=creds, cache_discovery=False)
        about = service.about().get(fields="user(emailAddress)").execute()
        email = about.get("user", {}).get("emailAddress", "Connected")
        state = load_state()
        state["gdrive_email"] = email
        save_state(state)
        return True, f"Connected as {email}"
    except Exception as exc:
        return False, f"Google Drive connection failed: {exc}"


class GoogleDriveUploader:
    """Background worker that uploads finalized clips to Google Drive and verifies them."""

    def __init__(
        self,
        config_getter: Callable[[], AppConfig],
        is_recording_getter: Callable[[], bool],
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self._get_config = config_getter
        self._is_recording = is_recording_getter
        self._logger = logger or logging.getLogger("lapcam")
        self._lock = threading.Lock()
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._uploading_file: Optional[str] = None
        self._queue_count: int = 0
        self._last_error: str = ""
        self._folder_cache: dict[tuple[str, str], str] = {}

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="LapCamDriveUploader",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=4)

    def trigger_sync(self) -> None:
        self._wake_event.set()

    def status(self) -> DriveStatus:
        cfg = self._get_config()
        state = load_state()
        with self._lock:
            return DriveStatus(
                connected=is_gdrive_connected(),
                account_email=str(state.get("gdrive_email") or ("Connected" if is_gdrive_connected() else "Not connected")),
                folder_name=cfg.gdrive_folder_name,
                uploading_file=self._uploading_file,
                queue_count=self._queue_count,
                uploaded_count=int(state.get("gdrive_uploaded_count", 0)),
                uploaded_bytes=int(state.get("gdrive_uploaded_bytes", 0)),
                last_upload_ts=state.get("gdrive_last_upload_ts"),
                last_error=self._last_error,
            )

    def _build_service(self):
        Request, Credentials, _, build, _ = _load_google_libs()
        if not TOKEN_PATH.is_file():
            return None
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
        if not creds.valid:
            if creds.expired and creds.refresh_token:
                creds.refresh(Request())
                TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")
            else:
                return None
        return build("drive", "v3", credentials=creds, cache_discovery=False)

    def _ensure_folder(self, service, name: str, parent_id: str = "root") -> str:
        key = (parent_id, name)
        if key in self._folder_cache:
            return self._folder_cache[key]

        escaped = name.replace("'", "\\'")
        query = (
            f"name = '{escaped}' and '{parent_id}' in parents "
            "and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        )
        resp = service.files().list(q=query, spaces="drive", fields="files(id, name)", pageSize=5).execute()
        files = resp.get("files", [])
        if files:
            folder_id = files[0]["id"]
        else:
            meta = {
                "name": name,
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_id],
            }
            created = service.files().create(body=meta, fields="id").execute()
            folder_id = created["id"]
        self._folder_cache[key] = folder_id
        return folder_id

    @staticmethod
    def _clip_key(path: Path) -> str:
        st = path.stat()
        return f"{path.name}|{st.st_size}"

    def _pending_clips(self, cfg: AppConfig) -> list[Path]:
        out_dir = Path(cfg.output_dir)
        if not out_dir.is_dir():
            return []
        is_rec = self._is_recording()
        now = time.time()
        all_files = list_video_files(out_dir, include_saved=True)
        newest = None
        non_saved = [p for p in all_files if p.parent.name != SAVED_CLIPS_DIR_NAME]
        if non_saved:
            newest = non_saved[-1]

        state = load_state()
        uploaded = set(state.get("gdrive_uploaded_keys", []))

        pending: list[Path] = []
        for p in all_files:
            if p.parent.name != SAVED_CLIPS_DIR_NAME and is_protected_clip(p, newest, is_rec, now):
                continue
            try:
                if self._clip_key(p) not in uploaded:
                    pending.append(p)
            except OSError:
                continue
        return pending

    def _upload_one(self, service, cfg: AppConfig, clip: Path) -> bool:
        _, _, _, _, MediaFileUpload = _load_google_libs()
        root_folder_id = self._ensure_folder(service, cfg.gdrive_folder_name)

        if clip.parent.name == SAVED_CLIPS_DIR_NAME:
            target_parent_id = self._ensure_folder(service, SAVED_CLIPS_DIR_NAME, root_folder_id)
        elif DATE_DIR_RE.match(clip.parent.name):
            target_parent_id = self._ensure_folder(service, clip.parent.name, root_folder_id)
        else:
            m = CLIP_DATE_RE.search(clip.name)
            day = m.group(1) if m else datetime.fromtimestamp(clip.stat().st_mtime).strftime("%Y-%m-%d")
            target_parent_id = self._ensure_folder(service, day, root_folder_id)

        local_size = clip.stat().st_size
        mime = "video/x-matroska" if clip.suffix.lower() == ".mkv" else "video/mp4"
        media = MediaFileUpload(str(clip), mimetype=mime, chunksize=2 * 1024 * 1024, resumable=True)
        req = service.files().create(
            body={"name": clip.name, "parents": [target_parent_id]},
            media_body=media,
            fields="id, size",
        )

        response = None
        while response is None:
            if self._stop_event.is_set():
                return False
            _, response = req.next_chunk()

        remote_size = int(response.get("size", 0))
        if remote_size != local_size:
            raise RuntimeError(f"Upload size mismatch for {clip.name}: local={local_size}, remote={remote_size}")

        state = load_state()
        keys = list(state.get("gdrive_uploaded_keys", []))
        keys.append(self._clip_key(clip))
        if len(keys) > MAX_TRACKED_KEYS:
            keys = keys[-MAX_TRACKED_KEYS:]
        state["gdrive_uploaded_keys"] = keys
        state["gdrive_uploaded_count"] = int(state.get("gdrive_uploaded_count", 0)) + 1
        state["gdrive_uploaded_bytes"] = int(state.get("gdrive_uploaded_bytes", 0)) + local_size
        state["gdrive_last_upload_ts"] = time.time()
        save_state(state)

        self._logger.info("Uploaded %s (%.1f MB) to Google Drive.", clip.name, local_size / (1024 * 1024))

        if cfg.gdrive_delete_mode == "immediately" and clip.parent.name != SAVED_CLIPS_DIR_NAME:
            try:
                clip.unlink()
                prune_empty_date_dirs(Path(cfg.output_dir))
                self._logger.info("Deleted local copy after verified Drive upload: %s", clip.name)
            except OSError as exc:
                self._logger.warning("Uploaded %s but could not delete local file: %s", clip.name, exc)
        return True

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            cfg = self._get_config()
            if cfg.gdrive_enabled and is_gdrive_connected():
                try:
                    pending = self._pending_clips(cfg)
                    with self._lock:
                        self._queue_count = len(pending)
                    if pending:
                        service = self._build_service()
                        if service is None:
                            with self._lock:
                                self._last_error = "Google Drive token expired. Reconnect in Cloud Backup."
                        else:
                            for idx, clip in enumerate(pending):
                                if self._stop_event.is_set():
                                    break
                                if not self._get_config().gdrive_enabled:
                                    break
                                with self._lock:
                                    self._uploading_file = clip.name
                                    self._queue_count = len(pending) - idx
                                    self._last_error = ""
                                self._upload_one(service, self._get_config(), clip)
                            with self._lock:
                                self._uploading_file = None
                                self._queue_count = len(self._pending_clips(self._get_config()))
                except Exception as exc:
                    with self._lock:
                        self._uploading_file = None
                        self._last_error = str(exc)[:220]
                    self._logger.error("Google Drive upload error: %s", exc)
            else:
                with self._lock:
                    self._uploading_file = None
                    self._queue_count = 0

            self._wake_event.wait(timeout=60.0)
            self._wake_event.clear()

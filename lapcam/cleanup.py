"""Automatic retention cleanup, daily subfolder organization, and storage stats."""

from __future__ import annotations

import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from .config import AppConfig, load_state, save_state

VIDEO_EXTENSIONS = {".mp4", ".mkv"}
ACTIVE_GRACE_SECONDS = 90.0
SAVED_CLIPS_DIR_NAME = "Saved_Clips"
DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CLIP_DATE_RE = re.compile(r"lapcam_(\d{4}-\d{2}-\d{2})_")


@dataclass
class StorageStats:
    file_count: int
    total_bytes: int
    oldest_mtime: Optional[float]
    newest_mtime: Optional[float]


@dataclass
class CleanupReport:
    deleted_count: int
    deleted_bytes: int
    mode: str
    skipped_reason: Optional[str] = None


def list_video_files(output_dir: Path, *, include_saved: bool = False) -> list[Path]:
    """Return recorded clips (root + YYYY-MM-DD subfolders) sorted oldest-first."""
    if not output_dir.is_dir():
        return []
    files: list[Path] = []
    for entry in output_dir.iterdir():
        if entry.is_file() and entry.suffix.lower() in VIDEO_EXTENSIONS:
            files.append(entry)
        elif entry.is_dir():
            if entry.name == SAVED_CLIPS_DIR_NAME and not include_saved:
                continue
            if DATE_DIR_RE.match(entry.name) or (include_saved and entry.name == SAVED_CLIPS_DIR_NAME):
                for sub in entry.iterdir():
                    if sub.is_file() and sub.suffix.lower() in VIDEO_EXTENSIONS:
                        files.append(sub)
    files.sort(key=lambda p: p.stat().st_mtime)
    return files


def list_saved_clips(output_dir: Path) -> list[Path]:
    """Return starred/saved clips kept outside auto-cleanup."""
    saved_dir = output_dir / SAVED_CLIPS_DIR_NAME
    if not saved_dir.is_dir():
        return []
    files = [p for p in saved_dir.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def save_clip_forever(clip_path: Path, output_dir: Path) -> Path:
    """Move a clip into Saved_Clips so automatic cleanup never deletes it."""
    saved_dir = output_dir / SAVED_CLIPS_DIR_NAME
    saved_dir.mkdir(parents=True, exist_ok=True)
    dest = saved_dir / clip_path.name
    if dest == clip_path:
        return dest
    if dest.exists():
        dest = saved_dir / f"{clip_path.stem}_{int(time.time())}{clip_path.suffix}"
    shutil.move(str(clip_path), str(dest))
    return dest


def organize_completed_clips(
    cfg: AppConfig,
    *,
    is_recording: bool = False,
    logger: Optional[Callable[[str], None]] = None,
) -> int:
    """Move finalized top-level clips into YYYY-MM-DD subfolders when enabled."""
    if not cfg.daily_subfolders:
        return 0
    out_dir = Path(cfg.output_dir)
    if not out_dir.is_dir():
        return 0

    top_files = [
        p for p in out_dir.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
    ]
    if not top_files:
        return 0
    top_files.sort(key=lambda p: p.stat().st_mtime)

    newest = top_files[-1]
    now = time.time()
    moved = 0

    for p in top_files:
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if is_recording and (p == newest or (now - mtime) < 15.0):
            continue

        m = CLIP_DATE_RE.search(p.name)
        date_folder = m.group(1) if m else datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
        dest_dir = out_dir / date_folder
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / p.name
        if dest.exists():
            continue
        try:
            shutil.move(str(p), str(dest))
            moved += 1
        except OSError as exc:
            if logger:
                logger(f"Could not organize {p.name}: {exc}")

    return moved


def prune_empty_date_dirs(output_dir: Path) -> None:
    if not output_dir.is_dir():
        return
    for entry in output_dir.iterdir():
        if entry.is_dir() and DATE_DIR_RE.match(entry.name):
            try:
                if not any(entry.iterdir()):
                    entry.rmdir()
            except OSError:
                pass


def get_storage_stats(output_dir: Path) -> StorageStats:
    """Compute clip count, total size, and oldest/newest timestamps."""
    files = list_video_files(output_dir)
    if not files:
        return StorageStats(0, 0, None, None)
    total = 0
    mtimes: list[float] = []
    for p in files:
        try:
            st = p.stat()
            total += st.st_size
            mtimes.append(st.st_mtime)
        except OSError:
            continue
    if not mtimes:
        return StorageStats(0, 0, None, None)
    return StorageStats(len(mtimes), total, min(mtimes), max(mtimes))


def is_protected_clip(
    path: Path,
    newest_path: Optional[Path],
    is_recording: bool,
    now: float,
) -> bool:
    """Never delete the file FFmpeg is currently writing or files in Saved_Clips."""
    if path.parent.name == SAVED_CLIPS_DIR_NAME:
        return True
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return True
    if is_recording and newest_path is not None and path == newest_path:
        return True
    if is_recording and (now - mtime) < ACTIVE_GRACE_SECONDS:
        return True
    return False


def run_cleanup(
    cfg: AppConfig,
    *,
    is_recording: bool = False,
    force_purge: bool = False,
    ignore_enabled_flag: bool = False,
    logger: Optional[Callable[[str], None]] = None,
) -> CleanupReport:
    """Apply configured retention and disk-cap cleanup to completed recordings."""
    out_dir = Path(cfg.output_dir)
    if not out_dir.is_dir():
        return CleanupReport(0, 0, cfg.cleanup_mode, "Output folder does not exist yet.")

    organize_completed_clips(cfg, is_recording=is_recording, logger=logger)

    if not cfg.cleanup_enabled and not force_purge and not ignore_enabled_flag:
        return CleanupReport(0, 0, cfg.cleanup_mode, "Auto-cleanup is disabled.")

    now = time.time()
    files = list_video_files(out_dir)
    if not files:
        return CleanupReport(0, 0, cfg.cleanup_mode, "No video files to clean.")

    newest = files[-1]
    deleted_count = 0
    deleted_bytes = 0

    def _delete_file(p: Path) -> None:
        nonlocal deleted_count, deleted_bytes
        try:
            size = p.stat().st_size
            p.unlink()
            deleted_count += 1
            deleted_bytes += size
        except OSError as exc:
            if logger:
                logger(f"Cleanup could not delete {p.name}: {exc}")

    retention_secs = cfg.retention_days * 86400.0
    state = load_state()

    if force_purge:
        for p in list(files):
            if not is_protected_clip(p, newest, is_recording, now):
                _delete_file(p)
        state["last_purge_ts"] = now
        save_state(state)
    elif cfg.cleanup_mode == "periodic_purge":
        last_purge = state.get("last_purge_ts")
        if last_purge is None:
            oldest_mtime = files[0].stat().st_mtime
            state["last_purge_ts"] = min(now, oldest_mtime)
            save_state(state)
        elif (now - float(last_purge)) >= retention_secs:
            for p in list(files):
                if not is_protected_clip(p, newest, is_recording, now):
                    _delete_file(p)
            state["last_purge_ts"] = now
            save_state(state)
    else:
        cutoff = now - retention_secs
        for p in list(files):
            if is_protected_clip(p, newest, is_recording, now):
                continue
            try:
                if p.stat().st_mtime < cutoff:
                    _delete_file(p)
            except OSError:
                continue

    if cfg.max_folder_gb > 0:
        cap_bytes = int(cfg.max_folder_gb * (1024 ** 3))
        remaining = list_video_files(out_dir)
        sizes: list[tuple[Path, int]] = []
        total_size = 0
        for p in remaining:
            try:
                sz = p.stat().st_size
                sizes.append((p, sz))
                total_size += sz
            except OSError:
                continue
        for p, sz in sizes:
            if total_size <= cap_bytes:
                break
            if is_protected_clip(p, newest, is_recording, now):
                continue
            try:
                p.unlink()
                deleted_count += 1
                deleted_bytes += sz
                total_size -= sz
            except OSError as exc:
                if logger:
                    logger(f"Cap cleanup could not delete {p.name}: {exc}")

    prune_empty_date_dirs(out_dir)

    if deleted_count > 0:
        state["last_cleanup_ts"] = now
        state["last_deleted_count"] = deleted_count
        state["last_deleted_bytes"] = deleted_bytes
        save_state(state)
        if logger:
            mb = deleted_bytes / (1024 * 1024)
            logger(f"Cleanup removed {deleted_count} clip(s) ({mb:.1f} MB).")

    return CleanupReport(deleted_count, deleted_bytes, cfg.cleanup_mode)


def next_purge_timestamp(cfg: AppConfig) -> Optional[float]:
    """Estimate next scheduled purge time when in periodic_purge mode."""
    if not cfg.cleanup_enabled or cfg.cleanup_mode != "periodic_purge":
        return None
    state = load_state()
    last_purge = state.get("last_purge_ts")
    if last_purge is None:
        return None
    return float(last_purge) + (cfg.retention_days * 86400.0)

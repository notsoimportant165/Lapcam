"""Configuration, quality presets, storage estimation, and persistent state."""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
LOGS_DIR = BASE_DIR / "logs"

QUALITY_PRESETS: dict[str, dict[str, Any]] = {
    "ultra_saver": {
        "label": "Ultra-Saver 24/7 (Smallest Files)",
        "resolution": "640x360",
        "fps": 2,
        "crf": 34,
        "preset": "veryfast",
        "skip_still_frames": True,
        "est_mb_per_hour": 14.0,
    },
    "balanced": {
        "label": "Balanced Security (Recommended)",
        "resolution": "640x480",
        "fps": 5,
        "crf": 30,
        "preset": "veryfast",
        "skip_still_frames": True,
        "est_mb_per_hour": 32.0,
    },
    "high_detail": {
        "label": "High Detail (720p Clearer View)",
        "resolution": "1280x720",
        "fps": 10,
        "crf": 28,
        "preset": "veryfast",
        "skip_still_frames": True,
        "est_mb_per_hour": 95.0,
    },
}


@dataclass
class AppConfig:
    """User-configurable settings for recording, compression, cleanup, and cloud sync."""

    output_dir: str = str(Path.home() / "Videos" / "LapCam")
    camera_name: str = ""
    audio_enabled: bool = False
    audio_device: str = ""
    quality_preset: str = "balanced"  # ultra_saver | balanced | high_detail | custom
    resolution: str = "640x480"
    fps: int = 5
    crf: int = 30
    encoder: str = "auto"  # auto | libx264 | h264_qsv
    preset: str = "veryfast"
    skip_still_frames: bool = True
    segment_minutes: int = 15
    container: str = "mp4"  # mp4 | mkv
    timestamp_overlay: bool = True
    daily_subfolders: bool = True
    auto_record_on_start: bool = True
    prevent_sleep: bool = True
    min_free_disk_gb: float = 2.0
    cleanup_enabled: bool = True
    cleanup_mode: str = "rolling_days"  # rolling_days | periodic_purge
    retention_days: float = 3.0
    max_folder_gb: float = 15.0
    ffmpeg_path: str = ""
    wizard_completed: bool = False

    # Direct Google Drive upload (Phase 5)
    gdrive_enabled: bool = False
    gdrive_folder_name: str = "LapCam Footage"
    gdrive_client_secrets_path: str = ""
    gdrive_delete_mode: str = "after_retention"  # after_retention | immediately

    def apply_preset(self, preset_key: str) -> "AppConfig":
        if preset_key in QUALITY_PRESETS:
            spec = QUALITY_PRESETS[preset_key]
            self.quality_preset = preset_key
            self.resolution = spec["resolution"]
            self.fps = int(spec["fps"])
            self.crf = int(spec["crf"])
            self.preset = spec["preset"]
            self.skip_still_frames = bool(spec["skip_still_frames"])
        else:
            self.quality_preset = "custom"
        return self.normalized()

    def normalized(self) -> "AppConfig":
        """Clamp numeric fields and normalize string choices to safe values."""
        self.fps = max(1, min(30, int(self.fps)))
        self.crf = max(18, min(40, int(self.crf)))
        self.segment_minutes = max(1, min(240, int(self.segment_minutes)))
        self.retention_days = max(0.25, min(365.0, float(self.retention_days)))
        self.max_folder_gb = max(0.0, float(self.max_folder_gb))
        self.min_free_disk_gb = max(0.5, min(100.0, float(self.min_free_disk_gb)))
        if self.quality_preset not in (*QUALITY_PRESETS.keys(), "custom"):
            self.quality_preset = "custom"
        if self.encoder not in ("auto", "libx264", "h264_qsv"):
            self.encoder = "auto"
        if self.container not in ("mp4", "mkv"):
            self.container = "mp4"
        if self.cleanup_mode not in ("rolling_days", "periodic_purge"):
            self.cleanup_mode = "rolling_days"
        if self.gdrive_delete_mode not in ("after_retention", "immediately"):
            self.gdrive_delete_mode = "after_retention"
        if self.preset not in ("ultrafast", "superfast", "veryfast", "faster", "fast"):
            self.preset = "veryfast"
        if "x" not in self.resolution:
            self.resolution = "640x480"
        if not self.gdrive_folder_name.strip():
            self.gdrive_folder_name = "LapCam Footage"
        return self


def estimate_storage_mb_per_hour(cfg: AppConfig) -> float:
    """Rough real-world bitrate estimate (MB/hr) for user planning."""
    try:
        w, h = (int(x) for x in cfg.resolution.lower().split("x", 1))
    except Exception:
        w, h = 640, 480
    pixel_factor = (w * h) / (640 * 480)
    fps_factor = (cfg.fps / 5.0) ** 0.7
    # Each +6 CRF roughly halves bitrate
    crf_factor = 0.5 ** ((cfg.crf - 30) / 6.0)
    motion_factor = 0.45 if cfg.skip_still_frames else 1.0
    audio_mb_hr = 21.0 if cfg.audio_enabled else 0.0
    base_video_mb_hr = 72.0 * pixel_factor * fps_factor * crf_factor * motion_factor
    return max(4.0, base_video_mb_hr + audio_mb_hr)


_LOCK = threading.Lock()


def config_exists() -> bool:
    return CONFIG_PATH.is_file()


def load_config() -> AppConfig:
    """Load config from config.json, creating defaults if missing."""
    with _LOCK:
        if not CONFIG_PATH.exists():
            cfg = AppConfig().normalized()
            _write_json(CONFIG_PATH, asdict(cfg))
            return cfg
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        defaults = asdict(AppConfig())
        merged = {k: raw.get(k, v) for k, v in defaults.items()}
        return AppConfig(**merged).normalized()


def save_config(cfg: AppConfig) -> AppConfig:
    """Validate and persist config to config.json."""
    cfg.normalized()
    with _LOCK:
        _write_json(CONFIG_PATH, asdict(cfg))
    return cfg


def load_state() -> dict[str, Any]:
    """Load runtime cleanup/scheduler/sync state from state.json."""
    with _LOCK:
        if not STATE_PATH.exists():
            return {}
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def save_state(state: dict[str, Any]) -> None:
    """Persist runtime state to state.json."""
    with _LOCK:
        _write_json(STATE_PATH, state)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)

"""FFmpeg discovery, DirectShow camera enumeration, and hardware encoder probing."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

_QSV_CACHE: dict[str, bool] = {}


def _subprocess_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": CREATE_NO_WINDOW}
    return {}


def find_ffmpeg(configured_path: str = "") -> Optional[str]:
    """Locate ffmpeg.exe from config, PATH, or common Windows install paths."""
    if configured_path:
        p = Path(configured_path)
        if p.is_file():
            return str(p)

    on_path = shutil.which("ffmpeg")
    if on_path:
        return on_path

    candidates = [
        Path.home() / "AppData/Local/Microsoft/WinGet/Links/ffmpeg.exe",
        Path("C:/ffmpeg/bin/ffmpeg.exe"),
        Path("C:/Program Files/ffmpeg/bin/ffmpeg.exe"),
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)

    winget_pkgs = Path.home() / "AppData/Local/Microsoft/WinGet/Packages"
    if winget_pkgs.is_dir():
        for match in winget_pkgs.glob("*FFmpeg*/**/ffmpeg.exe"):
            if match.is_file():
                return str(match)

    return None


def list_dshow_devices(ffmpeg_bin: str) -> tuple[list[str], list[str]]:
    """Return (video_devices, audio_devices) exposed via Windows DirectShow."""
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            **_subprocess_kwargs(),
        )
        output = (proc.stderr or "") + "\n" + (proc.stdout or "")
    except Exception:
        return [], []

    video_devices: list[str] = []
    audio_devices: list[str] = []
    current_section: Optional[str] = None

    quote_re = re.compile(r'"([^"]+)"\s*(?:\((video|audio|none)\))?')

    for line in output.splitlines():
        lower = line.lower()
        if "alternative name" in lower:
            continue
        if "directshow video devices" in lower:
            current_section = "video"
            continue
        if "directshow audio devices" in lower:
            current_section = "audio"
            continue

        m = quote_re.search(line)
        if not m:
            continue
        name = m.group(1).strip()
        kind = (m.group(2) or current_section or "").lower()
        if kind == "video" and name not in video_devices:
            video_devices.append(name)
        elif kind == "audio" and name not in audio_devices:
            audio_devices.append(name)

    return video_devices, audio_devices


def probe_qsv_support(ffmpeg_bin: str) -> bool:
    """Test whether Intel QuickSync h264_qsv can actually encode on this laptop."""
    if ffmpeg_bin in _QSV_CACHE:
        return _QSV_CACHE[ffmpeg_bin]

    supported = False
    try:
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=320x240:r=5:d=0.4",
                "-c:v",
                "h264_qsv",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=8,
            **_subprocess_kwargs(),
        )
        supported = proc.returncode == 0
    except Exception:
        supported = False

    _QSV_CACHE[ffmpeg_bin] = supported
    return supported


def resolve_encoder(ffmpeg_bin: str, preference: str) -> str:
    """Resolve 'auto' to h264_qsv when supported, otherwise libx264."""
    if preference == "h264_qsv":
        return "h264_qsv" if probe_qsv_support(ffmpeg_bin) else "libx264"
    if preference == "libx264":
        return "libx264"
    return "h264_qsv" if probe_qsv_support(ffmpeg_bin) else "libx264"


def capture_snapshot(
    ffmpeg_bin: str,
    video_device: str,
    out_path: Path,
    resolution: str = "640x480",
) -> tuple[bool, str]:
    """Capture a single JPEG frame directly from the webcam."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "dshow",
        "-video_size",
        resolution,
        "-i",
        f"video={video_device}",
        "-frames:v",
        "1",
        "-y",
        str(out_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=12,
            **_subprocess_kwargs(),
        )
        if proc.returncode == 0 and out_path.is_file():
            return True, "Snapshot captured."
        return False, (proc.stderr or "Failed to capture snapshot.").strip()
    except Exception as exc:
        return False, str(exc)


def extract_frame_from_video(ffmpeg_bin: str, video_path: Path, out_path: Path) -> bool:
    """Extract a recent frame from an existing video file without touching the webcam."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    for seek_args in (["-sseof", "-2"], ["-ss", "0"]):
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            *seek_args,
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-y",
            str(out_path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=10,
                **_subprocess_kwargs(),
            )
            if proc.returncode == 0 and out_path.is_file():
                return True
        except Exception:
            pass
    return False

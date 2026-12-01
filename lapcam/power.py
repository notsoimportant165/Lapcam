"""Windows power, display, battery, disk, and shortcut helpers."""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import psutil
from PIL import Image, ImageDraw

from .config import BASE_DIR

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
HWND_BROADCAST = 0xFFFF
WM_SYSCOMMAND = 0x0112
SC_MONITORPOWER = 0xF170
MONITOR_OFF = 2


@dataclass
class PowerStatus:
    on_ac: Optional[bool]
    percent: Optional[int]
    secs_left: Optional[int]


def set_prevent_sleep(prevent: bool) -> bool:
    """Ask Windows not to sleep while recording is active."""
    if os.name != "nt":
        return False
    try:
        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED if prevent else ES_CONTINUOUS
        res = ctypes.windll.kernel32.SetThreadExecutionState(flags)
        return res != 0
    except Exception:
        return False


def turn_off_display() -> bool:
    """Power off the laptop display without suspending Windows or recording."""
    if os.name != "nt":
        return False
    try:
        ctypes.windll.user32.PostMessageW(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, MONITOR_OFF)
        return True
    except Exception:
        return False


def get_power_status() -> PowerStatus:
    """Return AC power and battery percentage if available."""
    try:
        batt = psutil.sensors_battery()
        if batt is None:
            return PowerStatus(on_ac=None, percent=None, secs_left=None)
        secs = batt.secsleft if batt.secsleft not in (-1, -2) else None
        return PowerStatus(
            on_ac=bool(batt.power_plugged),
            percent=int(round(batt.percent)),
            secs_left=secs,
        )
    except Exception:
        return PowerStatus(on_ac=None, percent=None, secs_left=None)


def get_disk_free_gb(path: Path) -> float:
    """Return free disk space in GB for the volume hosting path."""
    target = path
    while not target.exists() and target.parent != target:
        target = target.parent
    try:
        usage = shutil.disk_usage(str(target))
        return usage.free / (1024 ** 3)
    except Exception:
        return 999.0


def ensure_app_icon() -> Path:
    """Generate a crisp multi-size .ico file for shortcuts and window icon."""
    ico_path = BASE_DIR / "lapcam.ico"
    if ico_path.is_file():
        return ico_path

    img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        (16, 48, 240, 216),
        radius=42,
        fill=(15, 23, 42, 255),
        outline=(56, 189, 248, 255),
        width=8,
    )
    draw.ellipse((78, 82, 178, 182), fill=(34, 197, 94, 255), outline=(255, 255, 255, 240), width=8)
    draw.ellipse((110, 114, 146, 150), fill=(15, 23, 42, 255))
    draw.ellipse((188, 66, 212, 90), fill=(239, 68, 68, 255))
    img.save(str(ico_path), format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    return ico_path


def create_desktop_shortcut() -> tuple[bool, str]:
    """Create a LapCam Security.lnk shortcut on the user's Desktop."""
    if os.name != "nt":
        return False, "Desktop shortcuts are only supported on Windows."

    desktop = Path.home() / "Desktop"
    if not desktop.is_dir():
        return False, f"Desktop folder not found at {desktop}"

    ico_path = ensure_app_icon()
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    if not pythonw.is_file():
        pythonw = exe
    main_py = BASE_DIR / "main.py"
    shortcut_path = desktop / "LapCam Security.lnk"

    ps_script = (
        '$ws = New-Object -ComObject WScript.Shell; '
        f'$sc = $ws.CreateShortcut("{shortcut_path}"); '
        f'$sc.TargetPath = "{pythonw}"; '
        f'$sc.Arguments = """{main_py}"""; '
        f'$sc.WorkingDirectory = "{BASE_DIR}"; '
        f'$sc.IconLocation = "{ico_path}"; '
        '$sc.Description = "LapCam Security 24/7 Webcam Recorder"; '
        '$sc.Save()'
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
        if proc.returncode == 0 and shortcut_path.is_file():
            return True, f"Desktop shortcut created: {shortcut_path}"
        return False, (proc.stderr or "Failed to create shortcut.").strip()
    except Exception as exc:
        return False, str(exc)

"""Windows Startup integration using a silent VBScript launcher in the user's Startup folder."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .config import BASE_DIR

STARTUP_VBS_NAME = "LapCamSecurity.vbs"


def get_startup_dir() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData/Roaming")
    return Path(appdata) / "Microsoft/Windows/Start Menu/Programs/Startup"


def get_startup_vbs_path() -> Path:
    return get_startup_dir() / STARTUP_VBS_NAME


def get_pythonw_executable() -> Path:
    """Prefer pythonw.exe in the active venv/interpreter so no console window pops up."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        return exe
    candidate = exe.with_name("pythonw.exe")
    if candidate.is_file():
        return candidate
    return exe


def is_autostart_enabled() -> bool:
    return get_startup_vbs_path().is_file()


def set_autostart(enabled: bool) -> tuple[bool, str]:
    """Create or remove the silent Startup launcher."""
    vbs_path = get_startup_vbs_path()
    if not enabled:
        try:
            if vbs_path.exists():
                vbs_path.unlink()
            return True, "Removed from Windows Startup."
        except OSError as exc:
            return False, f"Could not remove startup entry: {exc}"

    pythonw = get_pythonw_executable()
    main_py = BASE_DIR / "main.py"
    cmd = f'"{pythonw}" "{main_py}" --minimized'
    vbs_content = (
        'Set WshShell = CreateObject("WScript.Shell")\n'
        f'WshShell.CurrentDirectory = "{BASE_DIR}"\n'
        f'WshShell.Run "{cmd.replace(chr(34), chr(34) * 2)}", 0, False\n'
    )
    try:
        vbs_path.parent.mkdir(parents=True, exist_ok=True)
        vbs_path.write_text(vbs_content, encoding="utf-8")
        return True, f"Added to Windows Startup: {vbs_path}"
    except OSError as exc:
        return False, f"Could not enable startup entry: {exc}"

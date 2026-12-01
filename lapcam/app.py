"""System tray and redesigned Security Console UI for LapCam Security."""

from __future__ import annotations

import os
import re
import socket
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Optional

import pystray
from PIL import Image, ImageDraw, ImageTk

from .autostart import is_autostart_enabled, set_autostart
from .camera import (
    capture_snapshot,
    extract_frame_from_video,
    find_ffmpeg,
    list_dshow_devices,
)
from .cleanup import (
    SAVED_CLIPS_DIR_NAME,
    get_storage_stats,
    list_saved_clips,
    list_video_files,
    next_purge_timestamp,
    run_cleanup,
    save_clip_forever,
)
from .config import (
    BASE_DIR,
    LOGS_DIR,
    QUALITY_PRESETS,
    AppConfig,
    estimate_storage_mb_per_hour,
    load_config,
    save_config,
)
from .gdrive import (
    GoogleDriveUploader,
    connect_google_drive,
    disconnect_google_drive,
    is_gdrive_connected,
    is_gdrive_desktop_path,
)
from .power import (
    create_desktop_shortcut,
    ensure_app_icon,
    get_disk_free_gb,
    get_power_status,
    turn_off_display,
)
from .recorder import SecurityRecorder
from .wizard import SetupWizard

SINGLE_INSTANCE_PORT = 47621
CLIP_TIME_RE = re.compile(r"lapcam_(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})")

PRESET_LABELS = {
    "ultra_saver": "Ultra-Saver 24/7 (Smallest Files)",
    "balanced": "Balanced Security (Recommended)",
    "high_detail": "High Detail (720p)",
    "custom": "Custom",
}
LABEL_TO_PRESET = {v: k for k, v in PRESET_LABELS.items()}

ENCODER_LABELS = {
    "auto": "Auto (Intel QuickSync if available)",
    "h264_qsv": "Intel Hardware (QuickSync)",
    "libx264": "CPU Software (libx264)",
}
LABEL_TO_ENCODER = {v: k for k, v in ENCODER_LABELS.items()}

CLEANUP_MODE_LABELS = {
    "rolling_days": "Delete clips older than N days (Recommended)",
    "periodic_purge": "Wipe all completed clips every N days",
}
LABEL_TO_CLEANUP_MODE = {v: k for k, v in CLEANUP_MODE_LABELS.items()}

DRIVE_DELETE_LABELS = {
    "after_retention": "Keep locally until retention days expire",
    "immediately": "Delete local clip immediately after verified upload",
}
LABEL_TO_DRIVE_DELETE = {v: k for k, v in DRIVE_DELETE_LABELS.items()}


def _make_tray_icon(color: str) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((4, 12, 60, 54), radius=12, fill=(15, 23, 42, 255), outline=(148, 163, 184, 255), width=2)
    draw.ellipse((20, 20, 44, 44), fill=color, outline=(255, 255, 255, 230), width=2)
    draw.ellipse((28, 28, 36, 36), fill=(15, 23, 42, 255))
    return img


def _format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 ** 2:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 ** 3:
        return f"{num_bytes / (1024 ** 2):.1f} MB"
    return f"{num_bytes / (1024 ** 3):.2f} GB"


def _format_duration(seconds: float) -> str:
    secs = max(0, int(seconds))
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours:02d}h {mins:02d}m"
    return f"{hours:02d}:{mins:02d}:{secs:02d}"


def _format_ts(ts: Optional[float]) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _clip_date_time(path: Path) -> tuple[str, str]:
    m = CLIP_TIME_RE.search(path.name)
    if m:
        return m.group(1), m.group(2).replace("-", ":")
    dt = datetime.fromtimestamp(path.stat().st_mtime)
    return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M:%S")


class LapCamApp:
    """Main desktop application coordinating tray icon, UI console, recorder, and Drive uploader."""

    def __init__(self, start_minimized: bool = False) -> None:
        self._cfg: AppConfig = load_config()
        self._cfg_lock = threading.Lock()
        self._recorder = SecurityRecorder(self.get_config)
        self._uploader = GoogleDriveUploader(
            self.get_config,
            self._recorder.is_active,
            self._recorder._logger,
        )
        self._start_minimized = start_minimized
        self._quitting = False
        self._last_tray_color = ""
        self._preview_photo: Optional[ImageTk.PhotoImage] = None
        self._timeline_photo: Optional[ImageTk.PhotoImage] = None
        self._timeline_items: dict[str, Path] = {}
        self._syncing_preset_ui = False

        self.root = tk.Tk()
        self.root.title("LapCam Security — 24/7 Laptop Camera")
        self.root.geometry("860x640")
        self.root.minsize(760, 560)
        self.root.protocol("WM_DELETE_WINDOW", self.hide_window)
        try:
            ico = ensure_app_icon()
            self.root.iconbitmap(str(ico))
        except Exception:
            pass

        self._apply_style()
        self._build_ui()
        self._load_settings_into_form()

        self._tray_icon = pystray.Icon(
            "LapCamSecurity",
            _make_tray_icon("#94a3b8"),
            "LapCam Security",
            menu=pystray.Menu(
                pystray.MenuItem("Open Console", self._on_tray_open, default=True),
                pystray.MenuItem(
                    lambda item: "Pause Recording" if self._recorder.is_active() else "Start Recording",
                    self._on_tray_toggle,
                ),
                pystray.MenuItem("Turn Off Screen (Keep Recording)", self._on_tray_screen_off),
                pystray.MenuItem("Open Recordings Folder", self._on_tray_folder),
                pystray.MenuItem("Sync Google Drive Now", self._on_tray_sync),
                pystray.MenuItem("Run Cleanup Now", self._on_tray_cleanup),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Quit LapCam", self._on_tray_quit),
            ),
        )

        self._start_instance_server()
        self._uploader.start()

        if self._cfg.wizard_completed:
            if self._cfg.auto_record_on_start:
                self._recorder.start()
        elif not self._start_minimized:
            self.root.after(200, self.open_setup_wizard)
        elif self._cfg.auto_record_on_start:
            self._recorder.start()

        if self._start_minimized:
            self.root.withdraw()

    def get_config(self) -> AppConfig:
        with self._cfg_lock:
            return AppConfig(**self._cfg.__dict__)

    def _apply_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("vista")
        except Exception:
            pass
        style.configure("Muted.TLabel", foreground="#475569")
        style.configure("Section.TLabelframe.Label", font=("Segoe UI", 10, "bold"))

    def _build_ui(self) -> None:
        # Dark slate top bar
        header = tk.Frame(self.root, bg="#0f172a", padx=14, pady=10)
        header.pack(fill=tk.X)

        left_hdr = tk.Frame(header, bg="#0f172a")
        left_hdr.pack(side=tk.LEFT)
        tk.Label(
            left_hdr,
            text="LapCam Security",
            bg="#0f172a",
            fg="#f8fafc",
            font=("Segoe UI", 14, "bold"),
        ).pack(anchor="w")
        tk.Label(
            left_hdr,
            text="24/7 Webcam Recorder · Hardware Compressed · Cloud Ready",
            bg="#0f172a",
            fg="#94a3b8",
            font=("Segoe UI", 9),
        ).pack(anchor="w")

        right_hdr = tk.Frame(header, bg="#0f172a")
        right_hdr.pack(side=tk.RIGHT)

        self.lbl_header_badge = tk.Label(
            right_hdr,
            text="● PAUSED",
            bg="#1e293b",
            fg="#cbd5e1",
            font=("Segoe UI", 10, "bold"),
            padx=10,
            pady=4,
        )
        self.lbl_header_badge.pack(side=tk.TOP, anchor="e")

        self.lbl_power_badge = tk.Label(
            right_hdr,
            text="Checking power...",
            bg="#0f172a",
            fg="#94a3b8",
            font=("Segoe UI", 8),
        )
        self.lbl_power_badge.pack(side=tk.TOP, anchor="e", pady=(3, 0))

        body = ttk.Frame(self.root, padding=10)
        body.pack(fill=tk.BOTH, expand=True)

        self.notebook = ttk.Notebook(body)
        self.notebook.pack(fill=tk.BOTH, expand=True)

        self.tab_monitor = ttk.Frame(self.notebook, padding=10)
        self.tab_timeline = ttk.Frame(self.notebook, padding=10)
        self.tab_settings = ttk.Frame(self.notebook, padding=10)
        self.tab_cloud = ttk.Frame(self.notebook, padding=10)
        self.tab_logs = ttk.Frame(self.notebook, padding=10)

        self.notebook.add(self.tab_monitor, text="Live Monitor")
        self.notebook.add(self.tab_timeline, text="Clips & Timeline")
        self.notebook.add(self.tab_settings, text="Recording & Compression")
        self.notebook.add(self.tab_cloud, text="Cloud Backup & Retention")
        self.notebook.add(self.tab_logs, text="Activity Log")

        self._build_monitor_tab()
        self._build_timeline_tab()
        self._build_settings_tab()
        self._build_cloud_tab()
        self._build_logs_tab()

        footer = ttk.Frame(body)
        footer.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(footer, text="Minimize to Tray", command=self.hide_window).pack(side=tk.LEFT)
        ttk.Button(footer, text="Turn Off Screen (Keep Recording)", command=self.screen_off).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(footer, text="Quit LapCam", command=self.quit_app).pack(side=tk.RIGHT)

    def _build_monitor_tab(self) -> None:
        top = ttk.Frame(self.tab_monitor)
        top.pack(fill=tk.X)

        status_box = ttk.LabelFrame(top, text="Live Status", padding=10, style="Section.TLabelframe")
        status_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8))

        self.var_status = tk.StringVar(value="Stopped")
        self.var_camera = tk.StringVar(value="—")
        self.var_encoder = tk.StringVar(value="—")
        self.var_uptime = tk.StringVar(value="00:00:00")
        self.var_perf = tk.StringVar(value="0.0% CPU / 0 MB RAM")
        self.var_file = tk.StringVar(value="—")
        self.var_disk_free = tk.StringVar(value="—")
        self.var_err = tk.StringVar(value="")

        rows = [
            ("State:", self.var_status),
            ("Camera:", self.var_camera),
            ("Encoder:", self.var_encoder),
            ("Uptime:", self.var_uptime),
            ("System Load:", self.var_perf),
            ("Active Clip:", self.var_file),
            ("Free Disk:", self.var_disk_free),
        ]
        for idx, (label, var) in enumerate(rows):
            ttk.Label(status_box, text=label, style="Muted.TLabel").grid(row=idx, column=0, sticky="w", pady=2)
            ttk.Label(status_box, textvariable=var).grid(row=idx, column=1, sticky="w", padx=(10, 0), pady=2)

        ttk.Label(status_box, textvariable=self.var_err, foreground="#b91c1c", wraplength=380).grid(
            row=len(rows), column=0, columnspan=2, sticky="w", pady=(4, 0)
        )

        btn_row = ttk.Frame(status_box)
        btn_row.grid(row=len(rows) + 1, column=0, columnspan=2, sticky="w", pady=(10, 0))
        self.btn_toggle = ttk.Button(btn_row, text="Start Recording", command=self.toggle_recording)
        self.btn_toggle.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btn_row, text="Restart", command=self._recorder.restart).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btn_row, text="Open Folder", command=self.open_output_folder).pack(side=tk.LEFT)

        preview_box = ttk.LabelFrame(top, text="Camera / Clip Preview", padding=8, style="Section.TLabelframe")
        preview_box.pack(side=tk.RIGHT, fill=tk.Y)
        self.lbl_preview = ttk.Label(
            preview_box,
            text="Click 'Refresh Preview'\nto inspect camera view",
            anchor="center",
            justify="center",
            width=36,
        )
        self.lbl_preview.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        ttk.Button(preview_box, text="Refresh Preview", command=self.refresh_preview_async).pack(fill=tk.X)

        storage_box = ttk.LabelFrame(self.tab_monitor, text="Storage & Cloud Summary", padding=10, style="Section.TLabelframe")
        storage_box.pack(fill=tk.X, pady=(10, 8))

        self.var_storage = tk.StringVar(value="Scanning...")
        self.var_next_cleanup = tk.StringVar(value="")
        self.var_drive_summary = tk.StringVar(value="")
        ttk.Label(storage_box, textvariable=self.var_storage).pack(anchor="w")
        ttk.Label(storage_box, textvariable=self.var_next_cleanup, style="Muted.TLabel").pack(anchor="w", pady=(2, 2))
        ttk.Label(storage_box, textvariable=self.var_drive_summary, foreground="#0369a1").pack(anchor="w", pady=(0, 6))

        s_btns = ttk.Frame(storage_box)
        s_btns.pack(anchor="w")
        ttk.Button(s_btns, text="Clean Up Now", command=self.run_cleanup_now).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(s_btns, text="Sync Google Drive Now", command=self._uploader.trigger_sync).pack(side=tk.LEFT)

        self.drive_desktop_warn = tk.Frame(self.tab_monitor, bg="#fef3c7", bd=1, relief="solid", padx=10, pady=8)
        self.lbl_drive_desktop_warn = tk.Label(
            self.drive_desktop_warn,
            text=(
                "Heads up: Your Recordings Folder appears to be inside Google Drive for Desktop. "
                "Deleting files locally inside a Drive-synced folder also moves them to Drive Trash. "
                "For automatic safe cloud archival + local deletion, use a normal local folder (e.g. C:\\Users\\...\\Videos\\LapCam) "
                "and enable Direct Google Drive Upload in the 'Cloud Backup & Retention' tab."
            ),
            bg="#fef3c7",
            fg="#78350f",
            justify="left",
            wraplength=780,
            font=("Segoe UI", 9),
        )
        self.lbl_drive_desktop_warn.pack(anchor="w")

    def _build_timeline_tab(self) -> None:
        topbar = ttk.Frame(self.tab_timeline)
        topbar.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(topbar, text="Filter Date:").pack(side=tk.LEFT)
        self.var_timeline_filter = tk.StringVar(value="All Clips")
        self.cmb_timeline_filter = ttk.Combobox(
            topbar,
            textvariable=self.var_timeline_filter,
            values=["All Clips", SAVED_CLIPS_DIR_NAME],
            width=22,
            state="readonly",
        )
        self.cmb_timeline_filter.pack(side=tk.LEFT, padx=8)
        self.cmb_timeline_filter.bind("<<ComboboxSelected>>", lambda _e: self.refresh_timeline())
        ttk.Button(topbar, text="Refresh List", command=self.refresh_timeline).pack(side=tk.LEFT)
        ttk.Label(topbar, text="Double-click any clip to play", style="Muted.TLabel").pack(side=tk.RIGHT)

        mid = ttk.Frame(self.tab_timeline)
        mid.pack(fill=tk.BOTH, expand=True)

        cols = ("date", "time", "size", "status")
        self.tree_clips = ttk.Treeview(mid, columns=cols, show="headings", selectmode="browse")
        self.tree_clips.heading("date", text="Date")
        self.tree_clips.heading("time", text="Start Time")
        self.tree_clips.heading("size", text="Size")
        self.tree_clips.heading("status", text="Status")
        self.tree_clips.column("date", width=110, anchor="w")
        self.tree_clips.column("time", width=95, anchor="w")
        self.tree_clips.column("size", width=90, anchor="e")
        self.tree_clips.column("status", width=120, anchor="w")

        vsb = ttk.Scrollbar(mid, orient="vertical", command=self.tree_clips.yview)
        self.tree_clips.configure(yscrollcommand=vsb.set)
        self.tree_clips.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.LEFT, fill=tk.Y)
        self.tree_clips.bind("<<TreeviewSelect>>", self._on_clip_select)
        self.tree_clips.bind("<Double-1>", lambda _e: self.play_selected_clip())

        right = ttk.LabelFrame(mid, text="Selected Clip", padding=8, style="Section.TLabelframe")
        right.pack(side=tk.RIGHT, fill=tk.Y, padx=(10, 0))
        self.lbl_clip_thumb = ttk.Label(
            right,
            text="Select a clip\nto preview frame",
            anchor="center",
            justify="center",
            width=32,
        )
        self.lbl_clip_thumb.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        self.var_clip_info = tk.StringVar(value="")
        ttk.Label(right, textvariable=self.var_clip_info, style="Muted.TLabel", wraplength=240).pack(anchor="w")

        actions = ttk.Frame(self.tab_timeline)
        actions.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(actions, text="Play Clip", command=self.play_selected_clip).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(actions, text="Keep Forever (Star)", command=self.star_selected_clip).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(actions, text="Delete Clip", command=self.delete_selected_clip).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(actions, text="Open Folder", command=self.open_output_folder).pack(side=tk.RIGHT)

    def _build_settings_tab(self) -> None:
        form = ttk.Frame(self.tab_settings)
        form.pack(fill=tk.BOTH, expand=True)

        self.var_output_dir = tk.StringVar()
        self.var_camera_name = tk.StringVar()
        self.var_preset_label = tk.StringVar()
        self.var_resolution = tk.StringVar()
        self.var_fps = tk.StringVar()
        self.var_crf = tk.StringVar()
        self.var_encoder_label = tk.StringVar()
        self.var_segment_min = tk.StringVar()
        self.var_container = tk.StringVar()
        self.var_skip_still = tk.BooleanVar()
        self.var_daily_folders = tk.BooleanVar()
        self.var_timestamp = tk.BooleanVar()
        self.var_audio = tk.BooleanVar()
        self.var_audio_dev = tk.StringVar()
        self.var_auto_record = tk.BooleanVar()
        self.var_prevent_sleep = tk.BooleanVar()
        self.var_autostart = tk.BooleanVar()
        self.var_storage_est = tk.StringVar()

        r = 0
        ttk.Label(form, text="Recordings Folder:").grid(row=r, column=0, sticky="w", pady=3)
        dir_row = ttk.Frame(form)
        dir_row.grid(row=r, column=1, columnspan=2, sticky="ew", pady=3)
        ttk.Entry(dir_row, textvariable=self.var_output_dir, width=52).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(dir_row, text="Browse...", command=self._browse_folder).pack(side=tk.LEFT, padx=(6, 0))

        r += 1
        ttk.Label(form, text="Webcam Device:").grid(row=r, column=0, sticky="w", pady=3)
        self.cmb_camera = ttk.Combobox(form, textvariable=self.var_camera_name, width=42, state="readonly")
        self.cmb_camera.grid(row=r, column=1, sticky="w", pady=3)
        ttk.Button(form, text="Refresh", command=self._refresh_devices).grid(row=r, column=2, sticky="w", padx=(6, 0))

        r += 1
        ttk.Label(form, text="Quality Preset:").grid(row=r, column=0, sticky="w", pady=3)
        cmb_preset = ttk.Combobox(
            form,
            textvariable=self.var_preset_label,
            values=list(PRESET_LABELS.values()),
            width=34,
            state="readonly",
        )
        cmb_preset.grid(row=r, column=1, sticky="w", pady=3)
        cmb_preset.bind("<<ComboboxSelected>>", self._on_preset_selected)
        ttk.Label(form, textvariable=self.var_storage_est, foreground="#0369a1").grid(row=r, column=2, sticky="w", padx=(6, 0))

        r += 1
        ttk.Label(form, text="Resolution / FPS / CRF:").grid(row=r, column=0, sticky="w", pady=3)
        tune_row = ttk.Frame(form)
        tune_row.grid(row=r, column=1, columnspan=2, sticky="w", pady=3)
        cmb_res = ttk.Combobox(
            tune_row,
            textvariable=self.var_resolution,
            values=["320x240", "640x360", "640x480", "1280x720"],
            width=11,
            state="readonly",
        )
        cmb_res.pack(side=tk.LEFT, padx=(0, 6))
        cmb_fps = ttk.Combobox(
            tune_row,
            textvariable=self.var_fps,
            values=["2", "5", "10", "15", "24", "30"],
            width=6,
            state="readonly",
        )
        cmb_fps.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Label(tune_row, text="fps   Quality (CRF):").pack(side=tk.LEFT)
        cmb_crf = ttk.Combobox(
            tune_row,
            textvariable=self.var_crf,
            values=["24", "26", "28", "30", "32", "34", "36"],
            width=5,
            state="readonly",
        )
        cmb_crf.pack(side=tk.LEFT, padx=(4, 0))
        for cmb in (cmb_res, cmb_fps, cmb_crf):
            cmb.bind("<<ComboboxSelected>>", self._on_custom_tune)

        r += 1
        ttk.Label(form, text="Hardware / Encoder:").grid(row=r, column=0, sticky="w", pady=3)
        ttk.Combobox(
            form,
            textvariable=self.var_encoder_label,
            values=list(ENCODER_LABELS.values()),
            width=34,
            state="readonly",
        ).grid(row=r, column=1, sticky="w", pady=3)

        r += 1
        ttk.Label(form, text="Clip Length / Format:").grid(row=r, column=0, sticky="w", pady=3)
        seg_row = ttk.Frame(form)
        seg_row.grid(row=r, column=1, sticky="w", pady=3)
        ttk.Combobox(
            seg_row,
            textvariable=self.var_segment_min,
            values=["5", "10", "15", "30", "60"],
            width=6,
            state="readonly",
        ).pack(side=tk.LEFT)
        ttk.Label(seg_row, text="min   Format:").pack(side=tk.LEFT, padx=(6, 4))
        ttk.Combobox(
            seg_row,
            textvariable=self.var_container,
            values=["mp4", "mkv"],
            width=6,
            state="readonly",
        ).pack(side=tk.LEFT)

        r += 1
        ttk.Label(form, text="Microphone (optional):").grid(row=r, column=0, sticky="w", pady=3)
        self.cmb_audio = ttk.Combobox(form, textvariable=self.var_audio_dev, width=42, state="readonly")
        self.cmb_audio.grid(row=r, column=1, sticky="w", pady=3)

        r += 1
        checks = ttk.Frame(form)
        checks.grid(row=r, column=0, columnspan=3, sticky="w", pady=(6, 4))
        cb_still = ttk.Checkbutton(
            checks,
            text="Skip identical still frames (shrinks overnight file sizes dramatically)",
            variable=self.var_skip_still,
            command=self._update_storage_estimate,
        )
        cb_still.grid(row=0, column=0, sticky="w", padx=(0, 16))
        ttk.Checkbutton(checks, text="Organize into daily YYYY-MM-DD folders", variable=self.var_daily_folders).grid(
            row=0, column=1, sticky="w"
        )
        ttk.Checkbutton(checks, text="Burn date/time stamp on video", variable=self.var_timestamp).grid(row=1, column=0, sticky="w")
        ttk.Checkbutton(
            checks,
            text="Record audio (uses extra space)",
            variable=self.var_audio,
            command=self._update_storage_estimate,
        ).grid(row=1, column=1, sticky="w")
        ttk.Checkbutton(checks, text="Prevent laptop sleep while recording", variable=self.var_prevent_sleep).grid(
            row=2, column=0, sticky="w"
        )
        ttk.Checkbutton(checks, text="Auto-start recording on launch", variable=self.var_auto_record).grid(
            row=2, column=1, sticky="w"
        )
        ttk.Checkbutton(checks, text="Start silently when Windows logs in", variable=self.var_autostart).grid(
            row=3, column=0, sticky="w"
        )

        r += 1
        btn_bar = ttk.Frame(form)
        btn_bar.grid(row=r, column=0, columnspan=3, sticky="w", pady=(10, 0))
        ttk.Button(btn_bar, text="Save & Apply Settings", command=self.save_and_apply).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btn_bar, text="Create Desktop Shortcut", command=self._create_shortcut).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btn_bar, text="Run Setup Wizard", command=self.open_setup_wizard).pack(side=tk.LEFT)

    def _build_cloud_tab(self) -> None:
        drive_box = ttk.LabelFrame(
            self.tab_cloud,
            text="Direct Google Drive Backup (Safe Local Cleanup Without Drive Trash)",
            padding=10,
            style="Section.TLabelframe",
        )
        drive_box.pack(fill=tk.X, pady=(0, 10))

        self.var_gdrive_enabled = tk.BooleanVar()
        self.var_gdrive_secrets = tk.StringVar()
        self.var_gdrive_folder = tk.StringVar()
        self.var_gdrive_delete_label = tk.StringVar()
        self.var_gdrive_status = tk.StringVar(value="Not connected")

        ttk.Checkbutton(
            drive_box,
            text="Enable automatic direct upload of finished clips to Google Drive",
            variable=self.var_gdrive_enabled,
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))

        ttk.Label(drive_box, text="OAuth client_secret.json:").grid(row=1, column=0, sticky="w", pady=3)
        sec_row = ttk.Frame(drive_box)
        sec_row.grid(row=1, column=1, columnspan=2, sticky="ew", pady=3)
        ttk.Entry(sec_row, textvariable=self.var_gdrive_secrets, width=46).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(sec_row, text="Browse...", command=self._browse_secrets).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(sec_row, text="Setup Guide?", command=self._show_gdrive_help).pack(side=tk.LEFT, padx=(6, 0))

        ttk.Label(drive_box, text="Drive Folder Name:").grid(row=2, column=0, sticky="w", pady=3)
        ttk.Entry(drive_box, textvariable=self.var_gdrive_folder, width=32).grid(row=2, column=1, sticky="w", pady=3)

        ttk.Label(drive_box, text="After Verified Upload:").grid(row=3, column=0, sticky="w", pady=3)
        ttk.Combobox(
            drive_box,
            textvariable=self.var_gdrive_delete_label,
            values=list(DRIVE_DELETE_LABELS.values()),
            width=46,
            state="readonly",
        ).grid(row=3, column=1, columnspan=2, sticky="w", pady=3)

        ttk.Label(drive_box, text="Account / Sync Status:").grid(row=4, column=0, sticky="w", pady=4)
        ttk.Label(drive_box, textvariable=self.var_gdrive_status, foreground="#0369a1").grid(
            row=4, column=1, columnspan=2, sticky="w", pady=4
        )

        db_btns = ttk.Frame(drive_box)
        db_btns.grid(row=5, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Button(db_btns, text="Connect Google Drive", command=self._connect_drive).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(db_btns, text="Disconnect", command=self._disconnect_drive).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(db_btns, text="Sync Now", command=self._uploader.trigger_sync).pack(side=tk.LEFT)

        ret_box = ttk.LabelFrame(
            self.tab_cloud,
            text="Local Retention & Disk Safety",
            padding=10,
            style="Section.TLabelframe",
        )
        ret_box.pack(fill=tk.X)

        self.var_cleanup_enabled = tk.BooleanVar()
        self.var_cleanup_mode_label = tk.StringVar()
        self.var_retention_days = tk.StringVar()
        self.var_max_gb = tk.StringVar()
        self.var_min_free_gb = tk.StringVar()

        ttk.Checkbutton(
            ret_box,
            text="Enable automatic local footage deletion (never deletes active recording or Kept Forever clips)",
            variable=self.var_cleanup_enabled,
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))

        ttk.Label(ret_box, text="Cleanup Policy:").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Combobox(
            ret_box,
            textvariable=self.var_cleanup_mode_label,
            values=list(CLEANUP_MODE_LABELS.values()),
            width=44,
            state="readonly",
        ).grid(row=1, column=1, columnspan=2, sticky="w", pady=3)

        ttk.Label(ret_box, text="Retention Period (Days):").grid(row=2, column=0, sticky="w", pady=3)
        ttk.Entry(ret_box, textvariable=self.var_retention_days, width=10).grid(row=2, column=1, sticky="w", pady=3)

        ttk.Label(ret_box, text="Max Folder Cap (GB, 0=off):").grid(row=3, column=0, sticky="w", pady=3)
        ttk.Entry(ret_box, textvariable=self.var_max_gb, width=10).grid(row=3, column=1, sticky="w", pady=3)

        ttk.Label(ret_box, text="Minimum Free Disk Guard (GB):").grid(row=4, column=0, sticky="w", pady=3)
        ttk.Entry(ret_box, textvariable=self.var_min_free_gb, width=10).grid(row=4, column=1, sticky="w", pady=3)

        r_btns = ttk.Frame(ret_box)
        r_btns.grid(row=5, column=0, columnspan=3, sticky="w", pady=(8, 0))
        ttk.Button(r_btns, text="Save & Apply All Settings", command=self.save_and_apply).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(r_btns, text="Purge Completed Clips Now", command=self.purge_completed_now).pack(side=tk.LEFT)

    def _build_logs_tab(self) -> None:
        self.txt_log = tk.Text(self.tab_logs, wrap="word", font=("Consolas", 9), state="disabled")
        self.txt_log.pack(fill=tk.BOTH, expand=True)
        bar = ttk.Frame(self.tab_logs)
        bar.pack(fill=tk.X, pady=(6, 0))
        ttk.Button(bar, text="Refresh Log", command=self._refresh_log_view).pack(side=tk.LEFT)
        ttk.Button(bar, text="Open Log File", command=self._open_log_file).pack(side=tk.LEFT, padx=(6, 0))

    def _load_settings_into_form(self) -> None:
        cfg = self.get_config()
        self._syncing_preset_ui = True
        self.var_output_dir.set(cfg.output_dir)
        self.var_preset_label.set(PRESET_LABELS.get(cfg.quality_preset, "Custom"))
        self.var_resolution.set(cfg.resolution)
        self.var_fps.set(str(cfg.fps))
        self.var_crf.set(str(cfg.crf))
        self.var_encoder_label.set(ENCODER_LABELS.get(cfg.encoder, ENCODER_LABELS["auto"]))
        self.var_segment_min.set(str(cfg.segment_minutes))
        self.var_container.set(cfg.container)
        self.var_skip_still.set(cfg.skip_still_frames)
        self.var_daily_folders.set(cfg.daily_subfolders)
        self.var_timestamp.set(cfg.timestamp_overlay)
        self.var_audio.set(cfg.audio_enabled)
        self.var_auto_record.set(cfg.auto_record_on_start)
        self.var_prevent_sleep.set(cfg.prevent_sleep)
        self.var_autostart.set(is_autostart_enabled())

        self.var_gdrive_enabled.set(cfg.gdrive_enabled)
        self.var_gdrive_secrets.set(cfg.gdrive_client_secrets_path)
        self.var_gdrive_folder.set(cfg.gdrive_folder_name)
        self.var_gdrive_delete_label.set(
            DRIVE_DELETE_LABELS.get(cfg.gdrive_delete_mode, DRIVE_DELETE_LABELS["after_retention"])
        )

        self.var_cleanup_enabled.set(cfg.cleanup_enabled)
        self.var_cleanup_mode_label.set(
            CLEANUP_MODE_LABELS.get(cfg.cleanup_mode, CLEANUP_MODE_LABELS["rolling_days"])
        )
        self.var_retention_days.set(str(cfg.retention_days))
        self.var_max_gb.set(str(cfg.max_folder_gb))
        self.var_min_free_gb.set(str(cfg.min_free_disk_gb))
        self._syncing_preset_ui = False

        self._update_storage_estimate()
        self._refresh_devices(initial_cam=cfg.camera_name, initial_mic=cfg.audio_device)
        self.refresh_timeline()
        self._refresh_log_view()

    def _on_preset_selected(self, _event=None) -> None:
        if self._syncing_preset_ui:
            return
        key = LABEL_TO_PRESET.get(self.var_preset_label.get(), "custom")
        if key in QUALITY_PRESETS:
            spec = QUALITY_PRESETS[key]
            self._syncing_preset_ui = True
            self.var_resolution.set(spec["resolution"])
            self.var_fps.set(str(spec["fps"]))
            self.var_crf.set(str(spec["crf"]))
            self.var_skip_still.set(bool(spec["skip_still_frames"]))
            self._syncing_preset_ui = False
        self._update_storage_estimate()

    def _on_custom_tune(self, _event=None) -> None:
        if self._syncing_preset_ui:
            return
        self.var_preset_label.set(PRESET_LABELS["custom"])
        self._update_storage_estimate()

    def _update_storage_estimate(self) -> None:
        temp = AppConfig(
            resolution=self.var_resolution.get() or "640x480",
            fps=int(self.var_fps.get() or 5),
            crf=int(self.var_crf.get() or 30),
            skip_still_frames=bool(self.var_skip_still.get()),
            audio_enabled=bool(self.var_audio.get()),
        )
        mb_hr = estimate_storage_mb_per_hour(temp)
        gb_day = (mb_hr * 24) / 1024.0
        self.var_storage_est.set(f"Est. ~{mb_hr:.0f} MB/hr · ~{gb_day:.2f} GB/day")

    def _refresh_devices(self, initial_cam: str = "", initial_mic: str = "") -> None:
        ff = find_ffmpeg(self._cfg.ffmpeg_path)
        if not ff:
            self.cmb_camera["values"] = []
            self.cmb_audio["values"] = []
            return
        vdevs, adevs = list_dshow_devices(ff)
        self.cmb_camera["values"] = vdevs
        self.cmb_audio["values"] = adevs
        if initial_cam and initial_cam in vdevs:
            self.var_camera_name.set(initial_cam)
        elif vdevs:
            self.var_camera_name.set(vdevs[0])
        if initial_mic and initial_mic in adevs:
            self.var_audio_dev.set(initial_mic)
        elif adevs:
            self.var_audio_dev.set(adevs[0])

    def _browse_folder(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.var_output_dir.get() or str(Path.home()))
        if chosen:
            self.var_output_dir.set(chosen)

    def _browse_secrets(self) -> None:
        chosen = filedialog.askopenfilename(
            title="Select Google OAuth client_secret.json",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
        )
        if chosen:
            self.var_gdrive_secrets.set(chosen)

    def _show_gdrive_help(self) -> None:
        messagebox.showinfo(
            "How to get client_secret.json (One-Time Setup)",
            "1. Open console.cloud.google.com and create/select a project.\n"
            "2. Enable 'Google Drive API' under APIs & Services.\n"
            "3. Go to 'OAuth consent screen' → External → add your Gmail as a Test User.\n"
            "4. Go to 'Credentials' → Create Credentials → OAuth client ID → Application type: 'Desktop app'.\n"
            "5. Download the JSON file, select it here, and click 'Connect Google Drive'.",
        )

    def _connect_drive(self) -> None:
        secrets = self.var_gdrive_secrets.get().strip()
        if not secrets:
            self._browse_secrets()
            secrets = self.var_gdrive_secrets.get().strip()
        if not secrets:
            return
        self.var_gdrive_status.set("Opening browser for Google sign-in...")

        def _worker() -> None:
            ok, msg = connect_google_drive(secrets)

            def _done() -> None:
                if ok:
                    with self._cfg_lock:
                        self._cfg.gdrive_client_secrets_path = secrets
                        self._cfg.gdrive_enabled = True
                        save_config(self._cfg)
                    self.var_gdrive_enabled.set(True)
                    self._uploader.trigger_sync()
                    messagebox.showinfo("Google Drive Connected", msg)
                else:
                    messagebox.showerror("Connection Failed", msg)
                self._refresh_ui_once()

            self.root.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def _disconnect_drive(self) -> None:
        disconnect_google_drive()
        self.var_gdrive_enabled.set(False)
        with self._cfg_lock:
            self._cfg.gdrive_enabled = False
            save_config(self._cfg)
        self._refresh_ui_once()

    def save_and_apply(self) -> None:
        try:
            retention = float(self.var_retention_days.get().strip())
            max_gb = float(self.var_max_gb.get().strip())
            min_free = float(self.var_min_free_gb.get().strip())
        except ValueError:
            messagebox.showerror("Invalid Value", "Retention days, Max Cap GB, and Min Free Disk GB must be numbers.")
            return

        new_cfg = AppConfig(
            output_dir=self.var_output_dir.get().strip() or str(Path.home() / "Videos" / "LapCam"),
            camera_name=self.var_camera_name.get().strip(),
            audio_enabled=bool(self.var_audio.get()),
            audio_device=self.var_audio_dev.get().strip(),
            quality_preset=LABEL_TO_PRESET.get(self.var_preset_label.get(), "custom"),
            resolution=self.var_resolution.get().strip() or "640x480",
            fps=int(self.var_fps.get() or 5),
            crf=int(self.var_crf.get() or 30),
            encoder=LABEL_TO_ENCODER.get(self.var_encoder_label.get(), "auto"),
            preset=self._cfg.preset,
            skip_still_frames=bool(self.var_skip_still.get()),
            segment_minutes=int(self.var_segment_min.get() or 15),
            container=self.var_container.get().strip() or "mp4",
            timestamp_overlay=bool(self.var_timestamp.get()),
            daily_subfolders=bool(self.var_daily_folders.get()),
            auto_record_on_start=bool(self.var_auto_record.get()),
            prevent_sleep=bool(self.var_prevent_sleep.get()),
            min_free_disk_gb=min_free,
            cleanup_enabled=bool(self.var_cleanup_enabled.get()),
            cleanup_mode=LABEL_TO_CLEANUP_MODE.get(self.var_cleanup_mode_label.get(), "rolling_days"),
            retention_days=retention,
            max_folder_gb=max_gb,
            ffmpeg_path=self._cfg.ffmpeg_path,
            wizard_completed=True,
            gdrive_enabled=bool(self.var_gdrive_enabled.get()),
            gdrive_folder_name=self.var_gdrive_folder.get().strip() or "LapCam Footage",
            gdrive_client_secrets_path=self.var_gdrive_secrets.get().strip(),
            gdrive_delete_mode=LABEL_TO_DRIVE_DELETE.get(
                self.var_gdrive_delete_label.get(), "after_retention"
            ),
        ).normalized()

        save_config(new_cfg)
        with self._cfg_lock:
            self._cfg = new_cfg

        ok, msg = set_autostart(bool(self.var_autostart.get()))
        if not ok:
            messagebox.showwarning("Startup Setting", msg)

        if self._recorder.is_active():
            self._recorder.restart()
        self._uploader.trigger_sync()
        self.refresh_timeline()
        messagebox.showinfo("Saved", "Settings saved and applied.")

    def _create_shortcut(self) -> None:
        ok, msg = create_desktop_shortcut()
        if ok:
            messagebox.showinfo("Desktop Shortcut", msg)
        else:
            messagebox.showerror("Shortcut Error", msg)

    def open_setup_wizard(self) -> None:
        def _done(new_cfg: AppConfig) -> None:
            with self._cfg_lock:
                self._cfg = new_cfg
            self._load_settings_into_form()
            if new_cfg.auto_record_on_start and not self._recorder.is_active():
                self._recorder.start()
            elif self._recorder.is_active():
                self._recorder.restart()

        SetupWizard(self.root, self.get_config(), _done)

    def screen_off(self) -> None:
        turn_off_display()

    def toggle_recording(self) -> None:
        if self._recorder.is_active():
            self._recorder.stop()
        else:
            self._recorder.start()
        self._refresh_ui_once()

    def open_output_folder(self) -> None:
        out_dir = Path(self.get_config().output_dir)
        today_dir = out_dir / datetime.now().strftime("%Y-%m-%d")
        target = today_dir if today_dir.is_dir() else out_dir
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(target))
        except Exception as exc:
            messagebox.showerror("Error", f"Could not open folder: {exc}")

    def _open_log_file(self) -> None:
        log_file = LOGS_DIR / "lapcam.log"
        if log_file.is_file():
            os.startfile(str(log_file))

    def run_cleanup_now(self) -> None:
        cfg = self.get_config()
        report = run_cleanup(cfg, is_recording=self._recorder.is_active())
        self._refresh_ui_once()
        self.refresh_timeline()
        self._refresh_log_view()
        if report.skipped_reason:
            messagebox.showinfo("Cleanup", report.skipped_reason)
        else:
            messagebox.showinfo(
                "Cleanup Complete",
                f"Removed {report.deleted_count} clip(s) ({_format_bytes(report.deleted_bytes)}).",
            )

    def purge_completed_now(self) -> None:
        if not messagebox.askyesno(
            "Confirm Purge",
            "Delete ALL completed video clips in the recordings folder now?\n"
            "(The active recording segment and Kept Forever clips will stay safe.)",
        ):
            return
        cfg = self.get_config()
        report = run_cleanup(cfg, is_recording=self._recorder.is_active(), force_purge=True)
        self._refresh_ui_once()
        self.refresh_timeline()
        self._refresh_log_view()
        messagebox.showinfo(
            "Purge Complete",
            f"Removed {report.deleted_count} completed clip(s) ({_format_bytes(report.deleted_bytes)}).",
        )

    # --- Phase 4: Clips & Timeline methods ---

    def refresh_timeline(self) -> None:
        cfg = self.get_config()
        out_dir = Path(cfg.output_dir)
        all_regular = list_video_files(out_dir)
        saved = list_saved_clips(out_dir)

        dates = sorted({ _clip_date_time(p)[0] for p in all_regular }, reverse=True)
        filter_opts = ["All Clips", SAVED_CLIPS_DIR_NAME, *dates]
        self.cmb_timeline_filter["values"] = filter_opts
        cur_filter = self.var_timeline_filter.get()
        if cur_filter not in filter_opts:
            cur_filter = "All Clips"
            self.var_timeline_filter.set(cur_filter)

        snap = self._recorder.snapshot()
        active_name = snap.current_file

        self.tree_clips.delete(*self.tree_clips.get_children())
        self._timeline_items.clear()

        if cur_filter == SAVED_CLIPS_DIR_NAME:
            display = [(p, "Saved Forever") for p in saved]
        else:
            combined = [(p, "Active" if p.name == active_name else "Recorded") for p in reversed(all_regular)]
            if cur_filter == "All Clips":
                combined.extend((p, "Saved Forever") for p in saved)
                display = combined
            else:
                display = [(p, st) for p, st in combined if _clip_date_time(p)[0] == cur_filter]

        for idx, (clip, status) in enumerate(display[:400]):
            try:
                sz = _format_bytes(clip.stat().st_size)
            except OSError:
                sz = "—"
            d_str, t_str = _clip_date_time(clip)
            iid = f"clip_{idx}"
            self._timeline_items[iid] = clip
            self.tree_clips.insert("", tk.END, iid=iid, values=(d_str, t_str, sz, status))

    def _selected_clip_path(self) -> Optional[Path]:
        sel = self.tree_clips.selection()
        if not sel:
            return None
        return self._timeline_items.get(sel[0])

    def _on_clip_select(self, _event=None) -> None:
        clip = self._selected_clip_path()
        if not clip or not clip.is_file():
            return
        self.var_clip_info.set(f"{clip.name}\n{_format_bytes(clip.stat().st_size)}")
        ff = find_ffmpeg(self.get_config().ffmpeg_path)
        if not ff:
            return
        self.lbl_clip_thumb.configure(text="Loading frame...", image="")

        def _worker() -> None:
            thumb_path = LOGS_DIR / "timeline_thumb.jpg"
            ok = extract_frame_from_video(ff, clip, thumb_path)

            def _apply() -> None:
                if not self.winfo_exists():
                    return
                if ok and thumb_path.is_file():
                    try:
                        img = Image.open(thumb_path)
                        img.thumbnail((240, 180))
                        self._timeline_photo = ImageTk.PhotoImage(img)
                        self.lbl_clip_thumb.configure(image=self._timeline_photo, text="")
                        return
                    except Exception:
                        pass
                self.lbl_clip_thumb.configure(text="Preview unavailable\n(clip still recording?)", image="")

            self.root.after(0, _apply)

        threading.Thread(target=_worker, daemon=True).start()

    def play_selected_clip(self) -> None:
        clip = self._selected_clip_path()
        if not clip or not clip.is_file():
            return
        try:
            os.startfile(str(clip))
        except Exception as exc:
            messagebox.showerror("Playback Error", f"Could not open clip: {exc}")

    def star_selected_clip(self) -> None:
        clip = self._selected_clip_path()
        if not clip or not clip.is_file():
            return
        snap = self._recorder.snapshot()
        if snap.current_file and clip.name == snap.current_file:
            messagebox.showinfo("Active Recording", "Wait until this segment finishes before moving it to Saved_Clips.")
            return
        dest = save_clip_forever(clip, Path(self.get_config().output_dir))
        self.refresh_timeline()
        messagebox.showinfo("Kept Forever", f"Moved to {dest.parent.name}/{dest.name}. Auto-cleanup will never delete it.")

    def delete_selected_clip(self) -> None:
        clip = self._selected_clip_path()
        if not clip or not clip.is_file():
            return
        snap = self._recorder.snapshot()
        if snap.current_file and clip.name == snap.current_file:
            messagebox.showwarning("Active Recording", "Cannot delete the clip currently being recorded.")
            return
        if not messagebox.askyesno("Delete Clip", f"Permanently delete {clip.name} from disk?"):
            return
        try:
            clip.unlink()
            self.refresh_timeline()
            self._refresh_ui_once()
        except OSError as exc:
            messagebox.showerror("Error", f"Could not delete file: {exc}")

    def refresh_preview_async(self) -> None:
        self.lbl_preview.configure(text="Capturing preview...", image="")
        threading.Thread(target=self._capture_preview_worker, daemon=True).start()

    def _capture_preview_worker(self) -> None:
        cfg = self.get_config()
        ff = find_ffmpeg(cfg.ffmpeg_path)
        if not ff:
            self.root.after(0, lambda: self.lbl_preview.configure(text="FFmpeg not found"))
            return

        preview_path = LOGS_DIR / "preview.jpg"
        ok = False
        note = ""

        if self._recorder.is_active():
            files = list_video_files(Path(cfg.output_dir))
            for candidate in reversed(files[-2:]):
                if extract_frame_from_video(ff, candidate, preview_path):
                    ok = True
                    note = f"From {candidate.name}"
                    break

        if not ok and not self._recorder.is_active():
            vdevs, _ = list_dshow_devices(ff)
            dev = cfg.camera_name if cfg.camera_name in vdevs else (vdevs[0] if vdevs else "")
            if dev:
                ok, note = capture_snapshot(ff, dev, preview_path, cfg.resolution)

        def _apply_preview() -> None:
            if ok and preview_path.is_file():
                try:
                    img = Image.open(preview_path)
                    img.thumbnail((280, 210))
                    self._preview_photo = ImageTk.PhotoImage(img)
                    self.lbl_preview.configure(image=self._preview_photo, text="")
                    return
                except Exception as exc:
                    self.lbl_preview.configure(text=f"Preview error: {exc}", image="")
                    return
            self.lbl_preview.configure(
                text=note or "Wait for first segment\nor pause to test live cam",
                image="",
            )

        self.root.after(0, _apply_preview)

    def _refresh_log_view(self) -> None:
        log_file = LOGS_DIR / "lapcam.log"
        content = "(No log entries yet.)"
        if log_file.is_file():
            try:
                lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
                content = "\n".join(lines[-100:]) or content
            except Exception as exc:
                content = f"Could not read log: {exc}"
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", tk.END)
        self.txt_log.insert("1.0", content)
        self.txt_log.see(tk.END)
        self.txt_log.configure(state="disabled")

    def _refresh_ui_once(self) -> None:
        snap = self._recorder.snapshot()
        cfg = self.get_config()
        out_dir = Path(cfg.output_dir)
        stats = get_storage_stats(out_dir)
        free_gb = get_disk_free_gb(out_dir)
        pwr = get_power_status()
        dstat = self._uploader.status()

        status_label = snap.status.replace("_", " ").upper()
        if snap.restart_count > 0 and snap.status != "stopped":
            status_label += f" (restarts: {snap.restart_count})"
        self.var_status.set(status_label)
        self.var_camera.set(snap.camera_name or "Auto")
        self.var_encoder.set(ENCODER_LABELS.get(snap.encoder, snap.encoder))
        self.var_uptime.set(_format_duration(time.time() - snap.started_at) if snap.started_at else "00:00:00")
        self.var_perf.set(f"{snap.cpu_percent:.1f}% CPU / {snap.memory_mb:.0f} MB RAM")
        self.var_file.set(snap.current_file or "—")
        self.var_disk_free.set(f"{free_gb:.1f} GB free (guard: {cfg.min_free_disk_gb:.1f} GB)")
        self.var_err.set(snap.last_error)

        self.btn_toggle.configure(text="Pause Recording" if self._recorder.is_active() else "Start Recording")

        if pwr.on_ac is True:
            self.lbl_power_badge.configure(text=f"AC Plugged In ({pwr.percent}%)", fg="#4ade80")
        elif pwr.on_ac is False:
            self.lbl_power_badge.configure(text=f"ON BATTERY ({pwr.percent}%) — Plug in charger!", fg="#fbbf24")
        else:
            self.lbl_power_badge.configure(text="AC Power", fg="#94a3b8")

        color_map = {
            "recording": ("#22c55e", "#14532d", "#dcfce7", "● RECORDING"),
            "starting": ("#eab308", "#713f12", "#fef9c3", "● STARTING"),
            "reconnecting": ("#f59e0b", "#78350f", "#fef3c7", "● RECONNECTING"),
            "low_disk": ("#ef4444", "#7f1d1d", "#fee2e2", "● LOW DISK"),
            "error": ("#ef4444", "#7f1d1d", "#fee2e2", "● ERROR"),
            "stopped": ("#94a3b8", "#1e293b", "#cbd5e1", "● PAUSED"),
        }
        tray_color, bg_col, fg_col, badge = color_map.get(
            snap.status, ("#94a3b8", "#1e293b", "#cbd5e1", snap.status.upper())
        )
        self.lbl_header_badge.configure(text=badge, bg=bg_col, fg=fg_col)

        if tray_color != self._last_tray_color:
            self._last_tray_color = tray_color
            try:
                self._tray_icon.icon = _make_tray_icon(tray_color)
                self._tray_icon.title = f"LapCam Security — {badge.replace('● ', '')}"
            except Exception:
                pass

        self.var_storage.set(
            f"{stats.file_count} clip(s) · {_format_bytes(stats.total_bytes)} · "
            f"Oldest: {_format_ts(stats.oldest_mtime)} · Folder: {cfg.output_dir}"
        )
        if not cfg.cleanup_enabled:
            self.var_next_cleanup.set("Local auto-cleanup: Disabled")
        elif cfg.cleanup_mode == "periodic_purge":
            nxt = next_purge_timestamp(cfg)
            self.var_next_cleanup.set(
                f"Retention: Wipe completed clips every {cfg.retention_days:g} day(s) · Next purge: {_format_ts(nxt)}"
            )
        else:
            cap = f" · Max cap: {cfg.max_folder_gb:g} GB" if cfg.max_folder_gb > 0 else ""
            self.var_next_cleanup.set(f"Retention: Delete clips older than {cfg.retention_days:g} day(s){cap}")

        if cfg.gdrive_enabled and dstat.connected:
            active_up = f" · Uploading {dstat.uploading_file}" if dstat.uploading_file else ""
            err_up = f" · Error: {dstat.last_error}" if dstat.last_error else ""
            msg = (
                f"Direct Google Drive ({dstat.account_email} → '{dstat.folder_name}'): "
                f"{dstat.uploaded_count} uploaded ({_format_bytes(dstat.uploaded_bytes)}) · "
                f"{dstat.queue_count} queued{active_up}{err_up}"
            )
            self.var_drive_summary.set(msg)
            self.var_gdrive_status.set(msg)
        elif dstat.connected:
            self.var_drive_summary.set(f"Google Drive connected ({dstat.account_email}) — auto-upload paused")
            self.var_gdrive_status.set(f"Connected as {dstat.account_email} (Enable checkbox above to auto-upload)")
        else:
            self.var_drive_summary.set("Direct Google Drive upload: Not connected (configure in Cloud Backup tab)")
            self.var_gdrive_status.set("Not connected")

        if is_gdrive_desktop_path(out_dir):
            if not self.drive_desktop_warn.winfo_ismapped():
                self.drive_desktop_warn.pack(fill=tk.X)
        elif self.drive_desktop_warn.winfo_ismapped():
            self.drive_desktop_warn.pack_forget()

    def _schedule_poll(self) -> None:
        if self._quitting:
            return
        self._refresh_ui_once()
        self.root.after(2000, self._schedule_poll)

    def show_window(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def hide_window(self) -> None:
        self.root.withdraw()

    def _on_tray_open(self, icon=None, item=None) -> None:
        self.root.after(0, self.show_window)

    def _on_tray_toggle(self, icon=None, item=None) -> None:
        self.root.after(0, self.toggle_recording)

    def _on_tray_screen_off(self, icon=None, item=None) -> None:
        self.root.after(0, self.screen_off)

    def _on_tray_folder(self, icon=None, item=None) -> None:
        self.root.after(0, self.open_output_folder)

    def _on_tray_sync(self, icon=None, item=None) -> None:
        self._uploader.trigger_sync()

    def _on_tray_cleanup(self, icon=None, item=None) -> None:
        self.root.after(0, self.run_cleanup_now)

    def _on_tray_quit(self, icon=None, item=None) -> None:
        self.root.after(0, self.quit_app)

    def quit_app(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._uploader.stop()
        self._recorder.stop()
        try:
            self._tray_icon.stop()
        except Exception:
            pass
        self.root.destroy()

    def _start_instance_server(self) -> None:
        def _serve() -> None:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                srv.bind(("127.0.0.1", SINGLE_INSTANCE_PORT))
                srv.listen(4)
                while not self._quitting:
                    srv.settimeout(1.5)
                    try:
                        conn, _ = srv.accept()
                    except socket.timeout:
                        continue
                    with conn:
                        data = conn.recv(64)
                        if b"SHOW" in data:
                            self.root.after(0, self.show_window)
            except OSError:
                pass
            finally:
                try:
                    srv.close()
                except Exception:
                    pass

        threading.Thread(target=_serve, daemon=True).start()

    def run(self) -> None:
        self._tray_icon.run_detached()
        self._schedule_poll()
        self.root.mainloop()


def notify_existing_instance() -> bool:
    """If LapCam is already running, ask it to show its window and return True."""
    try:
        with socket.create_connection(("127.0.0.1", SINGLE_INSTANCE_PORT), timeout=1.0) as sock:
            sock.sendall(b"SHOW\n")
        return True
    except OSError:
        return False

"""3-step First-Run Setup Wizard for LapCam Security."""

from __future__ import annotations

import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk
from typing import Callable, Optional

from PIL import Image, ImageTk

from .autostart import is_autostart_enabled, set_autostart
from .camera import capture_snapshot, find_ffmpeg, list_dshow_devices
from .config import (
    BASE_DIR,
    QUALITY_PRESETS,
    AppConfig,
    estimate_storage_mb_per_hour,
    save_config,
)


class SetupWizard(tk.Toplevel):
    """Guided 3-step onboarding dialog for non-technical first-time setup."""

    def __init__(
        self,
        parent: tk.Tk,
        initial_cfg: AppConfig,
        on_complete: Callable[[AppConfig], None],
    ) -> None:
        super().__init__(parent)
        self.title("LapCam Security — Quick Setup Wizard")
        self.geometry("640x500")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self._cfg = AppConfig(**initial_cfg.__dict__)
        self._on_complete = on_complete
        self._step = 0
        self._preview_img: Optional[ImageTk.PhotoImage] = None

        self.var_cam = tk.StringVar(value=self._cfg.camera_name)
        self.var_preset = tk.StringVar(
            value=self._cfg.quality_preset if self._cfg.quality_preset in QUALITY_PRESETS else "balanced"
        )
        self.var_folder = tk.StringVar(value=self._cfg.output_dir)
        self.var_skip_still = tk.BooleanVar(value=self._cfg.skip_still_frames)
        self.var_retention = tk.StringVar(value=str(int(self._cfg.retention_days)))
        self.var_prevent_sleep = tk.BooleanVar(value=self._cfg.prevent_sleep)
        self.var_autostart = tk.BooleanVar(value=is_autostart_enabled())
        self.var_auto_record = tk.BooleanVar(value=True)
        self.var_est = tk.StringVar(value="")

        self._build_chrome()
        self._show_step(0)

    def _build_chrome(self) -> None:
        header = tk.Frame(self, bg="#0f172a", padx=16, pady=12)
        header.pack(fill=tk.X)
        self.lbl_title = tk.Label(
            header,
            text="Welcome to LapCam Security",
            bg="#0f172a",
            fg="#f8fafc",
            font=("Segoe UI", 13, "bold"),
        )
        self.lbl_title.pack(anchor="w")
        self.lbl_sub = tk.Label(
            header,
            text="Step 1 of 3",
            bg="#0f172a",
            fg="#94a3b8",
            font=("Segoe UI", 9),
        )
        self.lbl_sub.pack(anchor="w")

        self.body = ttk.Frame(self, padding=16)
        self.body.pack(fill=tk.BOTH, expand=True)

        footer = ttk.Frame(self, padding=(16, 10))
        footer.pack(fill=tk.X)
        self.btn_back = ttk.Button(footer, text="← Back", command=self._go_back)
        self.btn_back.pack(side=tk.LEFT)
        self.btn_next = ttk.Button(footer, text="Next →", command=self._go_next)
        self.btn_next.pack(side=tk.RIGHT)

    def _clear_body(self) -> None:
        for child in self.body.winfo_children():
            child.destroy()

    def _show_step(self, step: int) -> None:
        self._step = step
        self._clear_body()

        if step == 0:
            self.lbl_title.configure(text="Step 1: Check Your Camera")
            self.lbl_sub.configure(text="Verify your laptop webcam works and aim it where you want.")
            self.btn_back.configure(state="disabled")
            self.btn_next.configure(text="Next →")

            ff = find_ffmpeg(self._cfg.ffmpeg_path)
            vdevs, _ = list_dshow_devices(ff) if ff else ([], [])
            if not self.var_cam.get() and vdevs:
                self.var_cam.set(vdevs[0])

            row = ttk.Frame(self.body)
            row.pack(fill=tk.X, pady=(0, 10))
            ttk.Label(row, text="Detected Camera:").pack(side=tk.LEFT)
            cmb = ttk.Combobox(row, textvariable=self.var_cam, values=vdevs, width=38, state="readonly")
            cmb.pack(side=tk.LEFT, padx=8)
            ttk.Button(row, text="Test Snapshot", command=self._test_snapshot).pack(side=tk.LEFT)

            self.lbl_snap = ttk.Label(
                self.body,
                text="Click 'Test Snapshot' to preview your camera view.",
                anchor="center",
                justify="center",
            )
            self.lbl_snap.pack(fill=tk.BOTH, expand=True, pady=8)

        elif step == 1:
            self.lbl_title.configure(text="Step 2: Storage & Compression")
            self.lbl_sub.configure(text="Choose where clips are saved and how small to keep files.")
            self.btn_back.configure(state="normal")
            self.btn_next.configure(text="Next →")

            ttk.Label(self.body, text="Recordings Folder:").pack(anchor="w")
            frow = ttk.Frame(self.body)
            frow.pack(fill=tk.X, pady=(2, 10))
            ttk.Entry(frow, textvariable=self.var_folder).pack(side=tk.LEFT, fill=tk.X, expand=True)
            ttk.Button(frow, text="Browse...", command=self._browse).pack(side=tk.LEFT, padx=(6, 0))

            ttk.Label(self.body, text="Video Quality Preset:").pack(anchor="w")
            for key, spec in QUALITY_PRESETS.items():
                ttk.Radiobutton(
                    self.body,
                    text=spec["label"],
                    value=key,
                    variable=self.var_preset,
                    command=self._update_est,
                ).pack(anchor="w", pady=2)

            ttk.Checkbutton(
                self.body,
                text="Skip identical still frames (dramatically reduces overnight file sizes)",
                variable=self.var_skip_still,
                command=self._update_est,
            ).pack(anchor="w", pady=(8, 6))

            ttk.Label(self.body, textvariable=self.var_est, foreground="#0369a1").pack(anchor="w", pady=(4, 0))
            self._update_est()

        elif step == 2:
            self.lbl_title.configure(text="Step 3: 24/7 Always-On & Cleanup")
            self.lbl_sub.configure(text="Configure automatic retention and power behavior.")
            self.btn_back.configure(state="normal")
            self.btn_next.configure(text="Finish & Start Recording")

            rrow = ttk.Frame(self.body)
            rrow.pack(fill=tk.X, pady=(4, 12))
            ttk.Label(rrow, text="Auto-delete local clips older than (days):").pack(side=tk.LEFT)
            ttk.Entry(rrow, textvariable=self.var_retention, width=8).pack(side=tk.LEFT, padx=8)

            ttk.Checkbutton(
                self.body,
                text="Prevent laptop from going to sleep while recording",
                variable=self.var_prevent_sleep,
            ).pack(anchor="w", pady=4)
            ttk.Checkbutton(
                self.body,
                text="Start silently when Windows logs in",
                variable=self.var_autostart,
            ).pack(anchor="w", pady=4)
            ttk.Checkbutton(
                self.body,
                text="Start recording immediately when setup finishes",
                variable=self.var_auto_record,
            ).pack(anchor="w", pady=4)

            note = tk.Label(
                self.body,
                text=(
                    "Tip: After setup, you can connect your Google Drive account in the 'Cloud Backup' tab "
                    "for direct uploads, or use the 'Turn Off Screen' button at night while keeping the lid open."
                ),
                bg="#eff6ff",
                fg="#1e3a8a",
                wraplength=580,
                justify="left",
                padx=10,
                pady=8,
            )
            note.pack(fill=tk.X, pady=(14, 0))

    def _browse(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.var_folder.get() or str(Path.home()))
        if chosen:
            self.var_folder.set(chosen)

    def _update_est(self) -> None:
        temp = AppConfig(**self._cfg.__dict__)
        temp.apply_preset(self.var_preset.get())
        temp.skip_still_frames = bool(self.var_skip_still.get())
        mb_hr = estimate_storage_mb_per_hour(temp)
        gb_day = (mb_hr * 24) / 1024.0
        self.var_est.set(f"Estimated size: ~{mb_hr:.0f} MB/hour  ·  ~{gb_day:.2f} GB/day  ·  ~{gb_day * 3:.2f} GB per 3 days")

    def _test_snapshot(self) -> None:
        cam = self.var_cam.get()
        ff = find_ffmpeg(self._cfg.ffmpeg_path)
        if not ff or not cam:
            self.lbl_snap.configure(text="FFmpeg or camera not found.")
            return
        self.lbl_snap.configure(text="Capturing snapshot...", image="")

        def _worker() -> None:
            out = BASE_DIR / "logs" / "wizard_preview.jpg"
            ok, msg = capture_snapshot(ff, cam, out, "640x480")

            def _apply() -> None:
                if not self.winfo_exists():
                    return
                if ok and out.is_file():
                    img = Image.open(out)
                    img.thumbnail((360, 240))
                    self._preview_img = ImageTk.PhotoImage(img)
                    self.lbl_snap.configure(image=self._preview_img, text="")
                else:
                    self.lbl_snap.configure(text=f"Could not capture: {msg}", image="")

            self.after(0, _apply)

        threading.Thread(target=_worker, daemon=True).start()

    def _go_back(self) -> None:
        if self._step > 0:
            self._show_step(self._step - 1)

    def _go_next(self) -> None:
        if self._step < 2:
            self._show_step(self._step + 1)
            return

        try:
            retention = max(0.25, float(self.var_retention.get().strip()))
        except ValueError:
            retention = 3.0

        self._cfg.camera_name = self.var_cam.get().strip()
        self._cfg.output_dir = self.var_folder.get().strip() or str(Path.home() / "Videos" / "LapCam")
        self._cfg.apply_preset(self.var_preset.get())
        self._cfg.skip_still_frames = bool(self.var_skip_still.get())
        self._cfg.retention_days = retention
        self._cfg.prevent_sleep = bool(self.var_prevent_sleep.get())
        self._cfg.auto_record_on_start = bool(self.var_auto_record.get())
        self._cfg.wizard_completed = True
        save_config(self._cfg)
        set_autostart(bool(self.var_autostart.get()))
        self.destroy()
        self._on_complete(self._cfg)

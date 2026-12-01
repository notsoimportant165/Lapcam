"""24/7 FFmpeg webcam recording manager with stall watchdog, sleep prevention, and disk guard."""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, Optional

import psutil

from .camera import find_ffmpeg, list_dshow_devices, resolve_encoder
from .cleanup import list_video_files, organize_completed_clips, run_cleanup
from .config import LOGS_DIR, AppConfig
from .power import get_disk_free_gb, set_prevent_sleep

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
STALL_TIMEOUT_SECONDS = 65.0


def setup_logger() -> logging.Logger:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("lapcam")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    handler = RotatingFileHandler(
        LOGS_DIR / "lapcam.log",
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    logger.addHandler(handler)
    return logger


@dataclass
class RecorderSnapshot:
    status: str  # stopped | starting | recording | reconnecting | low_disk | error
    encoder: str
    camera_name: str
    started_at: Optional[float]
    current_file: Optional[str]
    restart_count: int
    last_error: str
    ffmpeg_pid: Optional[int]
    cpu_percent: float
    memory_mb: float


class SecurityRecorder:
    """Manages continuous segmented FFmpeg webcam recording, stall detection, and cleanup."""

    def __init__(self, config_getter: Callable[[], AppConfig]) -> None:
        self._get_config = config_getter
        self._logger = setup_logger()
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._cleanup_thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None
        self._ps_proc: Optional[psutil.Process] = None

        self._status = "stopped"
        self._encoder = "auto"
        self._camera_name = ""
        self._started_at: Optional[float] = None
        self._restart_count = 0
        self._last_error = ""
        self._force_libx264 = False
        self._stderr_tail: deque[str] = deque(maxlen=30)

        self._start_cleanup_thread()

    def _start_cleanup_thread(self) -> None:
        if self._cleanup_thread and self._cleanup_thread.is_alive():
            return
        self._cleanup_thread = threading.Thread(
            target=self._cleanup_loop,
            name="LapCamCleanup",
            daemon=True,
        )
        self._cleanup_thread.start()

    def _cleanup_loop(self) -> None:
        time.sleep(8)
        while True:
            try:
                cfg = self._get_config()
                run_cleanup(
                    cfg,
                    is_recording=self.is_active(),
                    logger=self._logger.info,
                )
            except Exception as exc:
                self._logger.error("Periodic cleanup failed: %s", exc)
            time.sleep(300)

    def is_active(self) -> bool:
        with self._lock:
            return self._status in ("starting", "recording", "reconnecting", "low_disk")

    def start(self) -> None:
        with self._lock:
            if self._worker_thread and self._worker_thread.is_alive():
                return
            self._stop_event.clear()
            self._status = "starting"
            self._last_error = ""
            self._restart_count = 0
            self._force_libx264 = False
            cfg = self._get_config()
            if cfg.prevent_sleep:
                set_prevent_sleep(True)
            self._worker_thread = threading.Thread(
                target=self._watchdog_loop,
                name="LapCamWatchdog",
                daemon=True,
            )
            self._worker_thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            proc = self._proc
        self._terminate_ffmpeg(proc)
        worker = self._worker_thread
        if worker and worker.is_alive() and threading.current_thread() != worker:
            worker.join(timeout=8)
        set_prevent_sleep(False)
        with self._lock:
            self._status = "stopped"
            self._started_at = None
            self._proc = None
            self._ps_proc = None

    def restart(self) -> None:
        self.stop()
        self.start()

    def snapshot(self) -> RecorderSnapshot:
        with self._lock:
            cfg = self._get_config()
            out_dir = Path(cfg.output_dir)
            current_file = None
            if self._status == "recording" and out_dir.is_dir():
                top_files = [
                    p
                    for p in out_dir.iterdir()
                    if p.is_file() and p.suffix.lower() in (".mp4", ".mkv")
                ]
                if top_files:
                    top_files.sort(key=lambda p: p.stat().st_mtime)
                    current_file = top_files[-1].name

            cpu = 0.0
            mem_mb = 0.0
            pid = None
            if self._proc and self._proc.poll() is None:
                pid = self._proc.pid
                try:
                    if self._ps_proc is None or self._ps_proc.pid != pid:
                        self._ps_proc = psutil.Process(pid)
                        self._ps_proc.cpu_percent(interval=None)
                    else:
                        cpu = self._ps_proc.cpu_percent(interval=None)
                    mem_mb = self._ps_proc.memory_info().rss / (1024 * 1024)
                except Exception:
                    pass

            return RecorderSnapshot(
                status=self._status,
                encoder=self._encoder,
                camera_name=self._camera_name,
                started_at=self._started_at,
                current_file=current_file,
                restart_count=self._restart_count,
                last_error=self._last_error,
                ffmpeg_pid=pid,
                cpu_percent=cpu,
                memory_mb=mem_mb,
            )

    def _build_command(
        self,
        ffmpeg_bin: str,
        cfg: AppConfig,
        video_device: str,
        audio_device: Optional[str],
        encoder: str,
    ) -> list[str]:
        out_dir = Path(cfg.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        ext = "mkv" if cfg.container == "mkv" else "mp4"
        out_pattern = str(out_dir / f"lapcam_%Y-%m-%d_%H-%M-%S.{ext}")

        input_spec = f"video={video_device}"
        if cfg.audio_enabled and audio_device:
            input_spec += f":audio={audio_device}"

        vf_parts = [f"fps={cfg.fps}"]
        if cfg.skip_still_frames:
            # Drop duplicate static frames before drawtext; keep at least 1 heartbeat frame every ~5s
            max_drop = max(cfg.fps * 5, 5)
            vf_parts.append(f"mpdecimate=hi=768:lo=320:frac=0.33:max={max_drop}")

        if cfg.timestamp_overlay:
            font_path = self._find_font_path()
            if font_path:
                escaped = font_path.replace("\\", "/").replace(":", "\\:")
                vf_parts.append(
                    f"drawtext=fontfile='{escaped}':text='%{{localtime}}':"
                    "x=10:y=10:fontsize=16:fontcolor=white:box=1:boxcolor=black@0.55"
                )
        vf_parts.append("format=nv12" if encoder == "h264_qsv" else "format=yuv420p")
        vf = ",".join(vf_parts)

        gop = max(cfg.fps * 10, 10)
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-rtbufsize",
            "64M",
            "-f",
            "dshow",
            "-video_size",
            cfg.resolution,
            "-i",
            input_spec,
            "-vf",
            vf,
        ]
        if cfg.skip_still_frames:
            cmd.extend(["-fps_mode", "vfr"])

        if encoder == "h264_qsv":
            cmd.extend(
                [
                    "-c:v",
                    "h264_qsv",
                    "-preset",
                    "veryfast",
                    "-global_quality",
                    str(cfg.crf),
                    "-g",
                    str(gop),
                ]
            )
        else:
            cmd.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    cfg.preset,
                    "-crf",
                    str(cfg.crf),
                    "-threads",
                    "2",
                    "-g",
                    str(gop),
                ]
            )

        if cfg.audio_enabled and audio_device:
            cmd.extend(["-c:a", "aac", "-b:a", "48k", "-ac", "1"])
        else:
            cmd.append("-an")

        cmd.extend(
            [
                "-f",
                "segment",
                "-segment_time",
                str(cfg.segment_minutes * 60),
                "-reset_timestamps",
                "1",
                "-strftime",
                "1",
                out_pattern,
            ]
        )
        return cmd

    @staticmethod
    def _find_font_path() -> Optional[str]:
        for p in (
            "C:/Windows/Fonts/consola.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/segoeui.ttf",
        ):
            if Path(p).is_file():
                return p
        return None

    def _check_disk_guard(self, cfg: AppConfig) -> bool:
        """Return True if enough disk space exists (after emergency cleanup if needed)."""
        out_dir = Path(cfg.output_dir)
        free_gb = get_disk_free_gb(out_dir)
        if free_gb >= cfg.min_free_disk_gb:
            return True
        if cfg.cleanup_enabled:
            run_cleanup(cfg, is_recording=False, logger=self._logger.info)
            free_gb = get_disk_free_gb(out_dir)
        return free_gb >= cfg.min_free_disk_gb

    def _watchdog_loop(self) -> None:
        backoff = 3.0
        while not self._stop_event.is_set():
            cfg = self._get_config()
            set_prevent_sleep(cfg.prevent_sleep)

            if not self._check_disk_guard(cfg):
                free_gb = get_disk_free_gb(Path(cfg.output_dir))
                with self._lock:
                    self._status = "low_disk"
                    self._last_error = (
                        f"Low disk space ({free_gb:.1f} GB free < {cfg.min_free_disk_gb:.1f} GB guard). Waiting..."
                    )
                self._logger.warning("Low disk guard triggered: %.2f GB free", free_gb)
                if self._stop_event.wait(30.0):
                    break
                continue

            ffmpeg_bin = find_ffmpeg(cfg.ffmpeg_path)
            if not ffmpeg_bin:
                with self._lock:
                    self._status = "error"
                    self._last_error = "FFmpeg executable not found."
                self._logger.error("FFmpeg executable not found.")
                return

            video_devs, audio_devs = list_dshow_devices(ffmpeg_bin)
            if not video_devs:
                with self._lock:
                    self._status = "reconnecting"
                    self._last_error = "No webcam detected. Retrying..."
                self._logger.warning("No DirectShow video devices found; retrying in %.0fs", backoff)
                if self._stop_event.wait(backoff):
                    break
                backoff = min(30.0, backoff * 1.5)
                continue

            video_device = cfg.camera_name if cfg.camera_name in video_devs else video_devs[0]
            audio_device = None
            if cfg.audio_enabled and audio_devs:
                audio_device = cfg.audio_device if cfg.audio_device in audio_devs else audio_devs[0]

            encoder = "libx264" if self._force_libx264 else resolve_encoder(ffmpeg_bin, cfg.encoder)
            cmd = self._build_command(ffmpeg_bin, cfg, video_device, audio_device, encoder)

            with self._lock:
                self._encoder = encoder
                self._camera_name = video_device
                self._stderr_tail.clear()

            self._logger.info(
                "Starting recording: cam='%s', enc=%s, res=%s, fps=%d, crf=%d, vfr=%s, dir='%s'",
                video_device,
                encoder,
                cfg.resolution,
                cfg.fps,
                cfg.crf,
                cfg.skip_still_frames,
                cfg.output_dir,
            )

            kwargs: dict = {}
            if os.name == "nt":
                kwargs["creationflags"] = CREATE_NO_WINDOW

            launch_time = time.time()
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    **kwargs,
                )
            except Exception as exc:
                with self._lock:
                    self._status = "error"
                    self._last_error = f"Failed to launch FFmpeg: {exc}"
                self._logger.exception("Failed to launch FFmpeg")
                if self._stop_event.wait(backoff):
                    break
                backoff = min(30.0, backoff * 1.5)
                continue

            with self._lock:
                self._proc = proc
                self._ps_proc = None
                self._status = "recording"
                self._started_at = launch_time
                self._last_error = ""

            stderr_thread = threading.Thread(
                target=self._drain_stderr,
                args=(proc,),
                daemon=True,
            )
            stderr_thread.start()

            stalled = self._monitor_running_process(proc, cfg, launch_time)
            if stalled and proc.poll() is None:
                self._terminate_ffmpeg(proc)

            returncode = proc.wait()
            stderr_thread.join(timeout=1.0)
            self._close_pipes(proc)
            elapsed = time.time() - launch_time

            with self._lock:
                self._proc = None
                self._ps_proc = None

            if self._stop_event.is_set():
                break

            if stalled:
                tail_msg = f"FFmpeg stalled (no clip growth for {int(STALL_TIMEOUT_SECONDS)}s); restarted."
                self._logger.warning(tail_msg)
            else:
                tail_msg = " | ".join(self._stderr_tail) if self._stderr_tail else f"exit code {returncode}"
                self._logger.warning(
                    "FFmpeg exited unexpectedly after %.1fs (code=%s): %s",
                    elapsed,
                    returncode,
                    tail_msg,
                )

            if not stalled and encoder == "h264_qsv" and elapsed < 8.0 and not self._force_libx264:
                self._logger.warning("QuickSync failed at runtime; falling back to CPU libx264.")
                self._force_libx264 = True
                backoff = 2.0
            else:
                backoff = 3.0 if elapsed > 30.0 else min(30.0, backoff * 1.5)

            with self._lock:
                self._status = "reconnecting"
                self._started_at = None
                self._restart_count += 1
                self._last_error = tail_msg[-240:]

            if self._stop_event.wait(backoff):
                break

        with self._lock:
            self._status = "stopped"
            self._started_at = None

    def _monitor_running_process(
        self,
        proc: subprocess.Popen,
        cfg: AppConfig,
        launch_time: float,
    ) -> bool:
        """Poll FFmpeg every 5s: organize closed segments, check disk guard, detect stalls."""
        out_dir = Path(cfg.output_dir)
        last_signature: Optional[tuple[str, int]] = None
        last_growth_ts = launch_time
        last_organize_ts = launch_time

        while not self._stop_event.is_set():
            if proc.poll() is not None:
                return False

            now = time.time()
            # Check active segment file growth
            try:
                top_files = [
                    p
                    for p in out_dir.iterdir()
                    if p.is_file() and p.suffix.lower() in (".mp4", ".mkv")
                ]
                if top_files:
                    top_files.sort(key=lambda p: p.stat().st_mtime)
                    newest = top_files[-1]
                    sig = (newest.name, newest.stat().st_size)
                    if sig != last_signature:
                        last_signature = sig
                        last_growth_ts = now
            except OSError:
                pass

            if (now - launch_time) > (STALL_TIMEOUT_SECONDS + 15.0) and (now - last_growth_ts) > STALL_TIMEOUT_SECONDS:
                return True

            if (now - last_organize_ts) > 60.0:
                last_organize_ts = now
                organize_completed_clips(cfg, is_recording=True, logger=self._logger.info)
                if get_disk_free_gb(out_dir) < cfg.min_free_disk_gb:
                    self._logger.warning("Disk space dropped below guard while recording; pausing.")
                    return True

            if self._stop_event.wait(5.0):
                return False
        return False

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        if not proc.stderr:
            return
        try:
            for raw in iter(proc.stderr.readline, b""):
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    self._stderr_tail.append(line)
        except Exception:
            pass

    @staticmethod
    def _close_pipes(proc: subprocess.Popen) -> None:
        for stream in (proc.stdin, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def _terminate_ffmpeg(self, proc: Optional[subprocess.Popen]) -> None:
        if proc is None:
            return
        if proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
                proc.wait(timeout=6)
                self._close_pipes(proc)
                return
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=4)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._close_pipes(proc)

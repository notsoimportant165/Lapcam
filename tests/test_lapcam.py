"""Automated tests covering Phases 1-5 of LapCam Security."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from lapcam import config as cfg_mod  # noqa: E402
from lapcam.camera import find_ffmpeg, list_dshow_devices  # noqa: E402
from lapcam.cleanup import (  # noqa: E402
    SAVED_CLIPS_DIR_NAME,
    get_storage_stats,
    list_saved_clips,
    list_video_files,
    organize_completed_clips,
    run_cleanup,
    save_clip_forever,
)
from lapcam.config import AppConfig, estimate_storage_mb_per_hour  # noqa: E402
from lapcam.gdrive import GoogleDriveUploader, is_gdrive_desktop_path  # noqa: E402
from lapcam.power import ensure_app_icon, get_disk_free_gb, get_power_status, set_prevent_sleep  # noqa: E402
from lapcam.recorder import SecurityRecorder  # noqa: E402


class TestPhase1PowerAndConfig(unittest.TestCase):
    def test_presets_and_estimator(self) -> None:
        cfg = AppConfig().apply_preset("ultra_saver")
        self.assertEqual(cfg.fps, 2)
        self.assertEqual(cfg.crf, 34)
        self.assertTrue(cfg.skip_still_frames)
        est_ultra = estimate_storage_mb_per_hour(cfg)

        cfg_hi = AppConfig().apply_preset("high_detail")
        est_hi = estimate_storage_mb_per_hour(cfg_hi)
        self.assertGreater(est_hi, est_ultra)

    def test_power_and_icon_helpers(self) -> None:
        pwr = get_power_status()
        self.assertIn(pwr.on_ac, (True, False, None))
        free_gb = get_disk_free_gb(BASE)
        self.assertGreater(free_gb, 0.0)
        self.assertTrue(set_prevent_sleep(True))
        self.assertTrue(set_prevent_sleep(False))
        ico = ensure_app_icon()
        self.assertTrue(ico.is_file())


class TestPhase2CleanupAndOrganization(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._orig_state = cfg_mod.STATE_PATH
        cfg_mod.STATE_PATH = self.tmp_path / "state.json"

    def tearDown(self) -> None:
        cfg_mod.STATE_PATH = self._orig_state
        self.tmp.cleanup()

    def _touch_clip(self, name: str, size_bytes: int, age_days: float) -> Path:
        p = self.tmp_path / name
        p.write_bytes(b"0" * size_bytes)
        mtime = time.time() - age_days * 86400.0
        os.utime(p, (mtime, mtime))
        return p

    def test_daily_subfolders_and_saved_clips_protection(self) -> None:
        old = self._touch_clip("lapcam_2026-11-25_10-00-00.mp4", 1000, age_days=5.0)
        starred = self._touch_clip("lapcam_2026-11-24_08-00-00.mp4", 1000, age_days=6.0)
        recent = self._touch_clip("lapcam_2026-11-30_12-00-00.mp4", 1000, age_days=1.0)
        active = self._touch_clip("lapcam_2026-12-01_09-00-00.mp4", 1000, age_days=0.0)

        kept = save_clip_forever(starred, self.tmp_path)
        self.assertEqual(kept.parent.name, SAVED_CLIPS_DIR_NAME)

        cfg = AppConfig(
            output_dir=str(self.tmp_path),
            daily_subfolders=True,
            cleanup_enabled=True,
            cleanup_mode="rolling_days",
            retention_days=3.0,
            max_folder_gb=0.0,
        )
        moved = organize_completed_clips(cfg, is_recording=True)
        self.assertGreaterEqual(moved, 2)
        self.assertTrue((self.tmp_path / "2026-11-30" / recent.name).is_file())
        self.assertTrue(active.is_file())  # newest stays at root while recording

        report = run_cleanup(cfg, is_recording=True)
        self.assertEqual(report.deleted_count, 1)
        self.assertFalse((self.tmp_path / "2026-11-25" / old.name).exists())
        self.assertFalse((self.tmp_path / "2026-11-25").exists())  # empty dir pruned
        self.assertTrue(kept.is_file())  # Saved_Clips never deleted
        self.assertEqual(len(list_saved_clips(self.tmp_path)), 1)

    def test_periodic_purge_and_max_cap(self) -> None:
        c1 = self._touch_clip("lapcam_2026-11-27_01-00-00.mp4", 2000, age_days=3.5)
        c2 = self._touch_clip("lapcam_2026-11-30_01-00-00.mp4", 2000, age_days=0.5)
        active = self._touch_clip("lapcam_2026-12-01_09-00-00.mp4", 2000, age_days=0.0)

        cfg = AppConfig(
            output_dir=str(self.tmp_path),
            daily_subfolders=False,
            cleanup_enabled=True,
            cleanup_mode="periodic_purge",
            retention_days=3.0,
            max_folder_gb=0.0,
        )
        run_cleanup(cfg, is_recording=True)
        report = run_cleanup(cfg, is_recording=True)
        self.assertEqual(report.deleted_count, 2)
        self.assertFalse(c1.exists())
        self.assertFalse(c2.exists())
        self.assertTrue(active.exists())
        self.assertEqual(get_storage_stats(self.tmp_path).file_count, 1)


class TestPhase5GoogleDriveUploader(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._orig_state = cfg_mod.STATE_PATH
        cfg_mod.STATE_PATH = self.tmp_path / "state.json"

    def tearDown(self) -> None:
        cfg_mod.STATE_PATH = self._orig_state
        self.tmp.cleanup()

    def test_gdrive_desktop_detection(self) -> None:
        self.assertTrue(is_gdrive_desktop_path(Path("G:/My Drive/LapCam")))
        self.assertTrue(is_gdrive_desktop_path(Path("C:/Users/souvi/Google Drive/Cam")))
        self.assertFalse(is_gdrive_desktop_path(Path("C:/Users/souvi/Videos/LapCam")))

    def test_upload_and_safe_local_delete(self) -> None:
        day_dir = self.tmp_path / "2026-12-01"
        day_dir.mkdir()
        clip = day_dir / "lapcam_2026-12-01_08-00-00.mp4"
        clip.write_bytes(b"abc" * 400)
        old_t = time.time() - 300
        os.utime(clip, (old_t, old_t))

        active = self.tmp_path / "lapcam_2026-12-01_09-00-00.mp4"
        active.write_bytes(b"xyz" * 100)

        cfg = AppConfig(
            output_dir=str(self.tmp_path),
            gdrive_enabled=True,
            gdrive_folder_name="LapCam Footage",
            gdrive_delete_mode="immediately",
        )
        uploader = GoogleDriveUploader(lambda: cfg, lambda: True)
        pending = uploader._pending_clips(cfg)
        self.assertEqual(pending, [clip])

        fake_service = MagicMock()
        fake_service.files.return_value.list.return_value.execute.return_value = {"files": [{"id": "fld_1"}]}
        fake_req = MagicMock()
        fake_req.next_chunk.return_value = (None, {"id": "drv_1", "size": str(clip.stat().st_size)})
        fake_service.files.return_value.create.return_value = fake_req

        with patch("lapcam.gdrive._load_google_libs", return_value=(None, None, None, None, MagicMock())):
            ok = uploader._upload_one(fake_service, cfg, clip)

        self.assertTrue(ok)
        self.assertFalse(clip.exists())
        self.assertTrue(active.exists())
        self.assertEqual(uploader.status().uploaded_count, 1)


class TestPhase2And1LiveRecorder(unittest.TestCase):
    def test_live_webcam_with_mpdecimate_6s(self) -> None:
        ff = find_ffmpeg()
        self.assertIsNotNone(ff)
        vdevs, _ = list_dshow_devices(ff)
        self.assertTrue(len(vdevs) > 0)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(
                output_dir=tmp,
                camera_name=vdevs[0],
                resolution="640x480",
                fps=5,
                crf=30,
                encoder="auto",
                skip_still_frames=True,
                segment_minutes=5,
                container="mp4",
                timestamp_overlay=True,
                prevent_sleep=True,
            )
            rec = SecurityRecorder(lambda: cfg)
            rec.start()
            try:
                deadline = time.time() + 10.0
                while time.time() < deadline:
                    if rec.snapshot().status == "recording":
                        break
                    time.sleep(0.3)
                time.sleep(5.0)
                snap = rec.snapshot()
                self.assertEqual(snap.status, "recording", f"Unexpected status: {snap}")
                print(
                    f"\n[Live Test] cam={snap.camera_name} enc={snap.encoder} "
                    f"cpu={snap.cpu_percent:.1f}% mem={snap.memory_mb:.1f}MB file={snap.current_file}"
                )
            finally:
                rec.stop()

            clips = list_video_files(Path(tmp))
            self.assertEqual(len(clips), 1)
            size = clips[0].stat().st_size
            self.assertGreater(size, 3000)
            ffprobe = str(Path(ff).with_name("ffprobe.exe"))
            probe = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "stream=codec_name,width,height", "-of", "default=noprint_wrappers=1", str(clips[0])],
                capture_output=True,
                text=True,
            )
            self.assertEqual(probe.returncode, 0, probe.stderr)
            print(f"[Live Test] clip_size={size} bytes (with mpdecimate) | {probe.stdout.strip().replace(chr(10), ', ')}")


class TestPhase3And4UISmoke(unittest.TestCase):
    def test_console_and_wizard_smoke(self) -> None:
        from lapcam.app import LapCamApp
        from lapcam.wizard import SetupWizard

        orig_cfg = cfg_mod.CONFIG_PATH
        with tempfile.TemporaryDirectory() as tmp:
            cfg_mod.CONFIG_PATH = Path(tmp) / "config.json"
            cfg_mod.save_config(AppConfig(output_dir=tmp, auto_record_on_start=False, wizard_completed=True))
            try:
                app = LapCamApp(start_minimized=True)
                app._tray_icon.run_detached()
                app.root.update()
                app._refresh_ui_once()
                app.refresh_timeline()
                wiz = SetupWizard(app.root, app.get_config(), lambda _c: None)
                wiz.update()
                wiz._show_step(1)
                wiz._show_step(2)
                wiz.destroy()
                app.quit_app()
            finally:
                cfg_mod.CONFIG_PATH = orig_cfg


if __name__ == "__main__":
    unittest.main(verbosity=2)

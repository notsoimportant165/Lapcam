"""Entry point for LapCam Security."""

from __future__ import annotations

import argparse
import time

from lapcam.app import LapCamApp, notify_existing_instance
from lapcam.config import load_config
from lapcam.gdrive import GoogleDriveUploader
from lapcam.recorder import SecurityRecorder


def main() -> None:
    parser = argparse.ArgumentParser(description="LapCam Security 24/7 Webcam Recorder")
    parser.add_argument("--minimized", action="store_true", help="Start hidden in the system tray")
    parser.add_argument("--headless", action="store_true", help="Run recorder without GUI/tray")
    args = parser.parse_args()

    if args.headless:
        rec = SecurityRecorder(load_config)
        uploader = GoogleDriveUploader(load_config, rec.is_active, rec._logger)
        rec.start()
        uploader.start()
        try:
            while True:
                time.sleep(2)
        except KeyboardInterrupt:
            uploader.stop()
            rec.stop()
        return

    if notify_existing_instance():
        return

    app = LapCamApp(start_minimized=args.minimized)
    app.run()


if __name__ == "__main__":
    main()

# LapCam Security — 24/7 Laptop Webcam Security Recorder

Lightweight 24/7 webcam security console built for low-power Windows laptops (such as HP 15R with Intel ULV processors and `HP Truevision HD`).

## Key Capabilities
- **24/7 Reliable Laptop Operation (Phase 1)**
  - **Automatic Sleep Prevention**: Keeps Windows awake while recording is active.
  - **One-Click Turn Off Screen**: Powers down the laptop display from the header or system tray while keeping the lid open for airflow and webcam power.
  - **Freeze / Stall Watchdog**: Restarts FFmpeg automatically if the webcam disconnects or the active clip stops growing for 65 seconds.
  - **Power & Low-Disk Guard**: Displays AC/battery status and pauses before filling up your hard drive.
- **Smart Compression & Organization (Phase 2)**
  - **Quality Presets + Live Storage Estimator**: *Ultra-Saver 24/7*, *Balanced Security*, and *High Detail*, using Intel QuickSync (`h264_qsv`) hardware encoding when available.
  - **Skip Identical Still Frames (`mpdecimate`)**: Enabled by default so static rooms overnight use drastically less storage while still keeping periodic timestamped frames.
  - **Daily `YYYY-MM-DD/` Subfolders**: Completed clips are automatically organized by date.
- **First-Run Wizard, Console UI & Timeline (Phases 3–4)**
  - Guided 3-step setup wizard on first launch.
  - Built-in **Clips & Timeline** tab with date filtering, thumbnail previews, double-click playback, and **Keep Forever (Star)** (`Saved_Clips/` is excluded from auto-cleanup).
  - One-click **Desktop Shortcut** and **Start silently when Windows logs in**.
- **Built-In Direct Google Drive Backup (Phase 5)**
  - Connects directly via OAuth (`drive.file` least-privilege scope), uploads finished clips into `LapCam Footage/YYYY-MM-DD/` on Google Drive, verifies file size, and safely removes local copies on your chosen schedule **without** triggering Google Drive Desktop's two-way Trash deletion.

## Setting Up Direct Google Drive Uploads
1. Visit [Google Cloud Console](https://console.cloud.google.com/) and create or select a project.
2. Enable **Google Drive API** under *APIs & Services → Library*.
3. Configure **OAuth consent screen** (*External* → add your Google account email as a Test User).
4. Under **Credentials → Create Credentials → OAuth client ID**, choose **Desktop app** and download the `client_secret_...json` file.
5. In LapCam's **Cloud Backup & Retention** tab, browse to that JSON file and click **Connect Google Drive**.

## Launching
- Double-click **`Launch LapCam.vbs`** (or use **Create Desktop Shortcut** in Settings).
- Double-click **`Launch LapCam (Console).bat`** for console logs.

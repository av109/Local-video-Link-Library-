# Local Video Bookmark Library

I built this to keep video links from different sites in one searchable library. The thumbnails and links stay on your computer, and the app listens only on `127.0.0.1`.

On Windows, start with `run.bat`. The Python app starts in `app/main.py`. Look in `app/duplicates.py` and `app/link_checker.py` for library cleanup, or `extension/` for the browser companion.

## Setup on Windows (Beginner Guide)

1. **Install Python 3.11 or newer**
   - Download Python from [python.org/downloads](https://www.python.org/downloads/).
   - During installation, check **"Add Python to PATH"**.

2. **Start the app**
   - Double-click **`run.bat`** in this folder.
   - On the first run, it will automatically create a `.venv` folder, install the required Python packages, and open `http://localhost:8000` in Microsoft Edge.
   - Next time you double-click `run.bat`, it will start immediately.

3. **Optional PIN / Password Lock**
   - Open `config.json` in Notepad.
   - Set `"pin_or_password"` to your chosen PIN or password (for example `"1234"`), save the file, and restart the app.
   - Leave it as `""` (empty) for no lock.

## Where Your Data Lives

- `data/library.db` — SQLite database with all your video links, performers, tags, ratings, and notes.
- `data/thumbs/` — Locally downloaded thumbnail images.
- `config.json` — Optional PIN/password and port settings.
- `app/sites.py` — Optional per-domain CSS selectors to improve performer/tag auto-fetching on your favorite sites.

## Extra Features

- **Bulk Add (`/bulk-add`)**: Paste many URLs at once (one per line) with optional batch performers/tags and live progress.
- **Select Mode & Trash (`/trash`)**: Click **Select** on the library grid to bulk-tag, bulk-favorite, bulk-download, or soft-delete videos into Trash (auto-purged after 30 days by default).
- **Find Duplicates (`/duplicates`)**: Scans for similar titles, durations (±3s), and shared performers, letting you merge alternate URLs into one card.
- **Dead Link Checker (`/dead-links`)**: Checks links in the background and only marks a link dead after 2 failed checks on different days (nothing is ever auto-deleted).
- **Video Downloads & Player (`/downloads`)**: Download videos with quality selection via `yt-dlp` and play them locally in your browser.
- **Settings (`/settings`)**: Configure your download folder, default quality, link-check schedule, trash retention, and browser extension API token.
- **Bookmarklet (`/bookmarklet`)**: Fallback single-click bookmarklet if you don't use the browser extension.
- **Backup & Import (`/backup`)**: Download a full `.zip` backup (database + thumbnails), export JSON/CSV, import backups, or convert existing thumbnails to WebP.

## Installing `ffmpeg` (Recommended for Video Downloads)

`ffmpeg` is used to merge high-resolution video and audio streams into `.mp4`.
For a portable setup, put ffmpeg.exe and ffprobe.exe in tools/ffmpeg/bin/ inside the project folder. Audio-only saves use FFmpeg to extract the audio track when needed.

1. Open **Command Prompt** or **PowerShell** on Windows.
2. Run:
   ```
   winget install --id Gyan.FFmpeg --exact
   ```
3. Close and re-open `run.bat` so it picks up `ffmpeg` from PATH.
   *(Manual alternative: download a Windows build from [ffmpeg.org](https://ffmpeg.org/download.html), unzip it, and add its `bin` folder to your Windows `PATH`.)*

## Browser Extension Setup ("Link Notes")

The `/extension` folder contains a private Manifest V3 extension that lets you save the current tab (or all video links on a page) in one click.

### Chrome / Edge / Brave
1. Start the app with `run.bat`, open `http://localhost:8000/settings`, and click **Copy** next to **Browser Extension API Token**.
2. Open your browser's Extensions page:
   - **Chrome**: go to `chrome://extensions`
   - **Edge**: go to `edge://extensions`
   - **Brave**: go to `brave://extensions`
3. Turn on **Developer mode** (toggle in the top-right or left corner).
4. Click **Load unpacked** and select the **`extension`** folder inside this project.
5. Pin **Link Notes**. Right-click the icon, open **Extension options**, paste the library API token and save. Existing settings carry over when you reload the unpacked extension.
6. Click the icon on a video page for **Quick Save**. The badge shows a check mark on success. Hover over a warning badge for details. If the page has no usable thumbnail, the extension captures the visible part of the source tab.
7. Right-click the icon and choose **Edit before saving…** to change fields, save and download, or collect video links on the page. Quick Save pauses for exact matches, suspected duplicates and items in Trash. Use the editor to decide what to keep.

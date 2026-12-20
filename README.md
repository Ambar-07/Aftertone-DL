# Aftertone-DL

A local web interface for downloading Apple Music songs, albums, playlists, and music videos. Built on top of [gamdl 5.0](https://github.com/glomatico/gamdl) and `aiohttp`, Aftertone-DL keeps a single authenticated session open in memory so you can search the catalog, browse your personal library, pick individual tracks or full collections, and monitor downloads in real time without using command-line flags.

## Features

- **Unified Desktop-Style Interface**: Frosted glass split workspace with a Discover and Library stage on the left, a persistent live Downloads queue on the right, and a reactive album-artwork ambient backdrop.
- **Direct Apple Account Sign-In**: Uses gamdl 5.0's built-in Apple Account authentication with in-flight two-factor verification. No external wrapper server, cookie export extension, or manual token extraction is required.
- **Auto (Best) Audio Quality**: Automatically selects the highest stream available per track (`ALAC Hi-Res -> ALAC Lossless -> ALAC -> AAC 256 -> AAC Web -> AAC-HE`), with explicit options for ALAC Hi-Res, ALAC Lossless, AAC 256, Dolby Atmos, and AAC-HE.
- **Search, Paste Links, or Browse Your Library**:
  - Search songs, albums, playlists, and music videos directly from the command bar (`Ctrl+K` / `Cmd+K` or `/`).
  - Paste one or more Apple Music URLs or `isrc:` identifiers to queue downloads immediately.
  - Browse your personal Apple Music playlists, albums, songs, and music videos with live filtering and pagination.
- **Album and Playlist Track Picker**: Click any album or playlist in Quick Access, Search, or Library to inspect its full tracklist, filter tracks, download a single song, multi-select specific tracks, or download the entire collection.
- **Live Queue Controls**: Real-time stage, percentage, transfer speed, and resolved codec badge (`ALAC Hi-Res`, `ALAC`, `AAC 256`, `Atmos`) streamed over Server-Sent Events, with Cancel, Cancel All, Retry, Clear, and Open Folder actions.
- **Self-Contained Local State**: All configuration, session state, and the SQLite media index stay strictly inside a local `data/` directory and the server binds exclusively to `127.0.0.1`.

## Prerequisites

- **Python 3.10 or newer**
- An **Apple Account** with an active Apple Music subscription

## Installation

1. Clone this repository:

   ```bash
   git clone https://github.com/Ambar-07/Aftertone-DL.git
   cd Aftertone-DL
   ```

2. Create a virtual environment and install dependencies:

   **Windows (PowerShell or Command Prompt):**

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\pip install -r requirements.txt
   ```

   **macOS / Linux:**

   ```bash
   python3 -m venv .venv
   ./.venv/bin/pip install -r requirements.txt
   ```

## Usage

### Starting the App

- **Windows**: Double-click `start.bat` (or run `.\.venv\Scripts\python app.py`).
- **macOS / Linux**: Run `./.venv/bin/python app.py`.

The server starts on `http://127.0.0.1:8765` and opens your default browser automatically. If it is already running on that port, launching it again opens the existing tab cleanly instead of failing.

Optional CLI flags:

- `--port <number>`: Use a different local port (default: `8765`).
- `--no-browser`: Start the server without opening a browser tab automatically.

### First-Time Sign-In

1. Click **Sign In** in the top-right corner.
2. Enter your Apple Account email and password.
3. If Apple prompts for a 6-digit verification code, enter the code sent to your trusted Apple device and click **Verify**.
4. Your session is saved locally inside `data/apple-auth.json` so future launches reconnect automatically. You can remove the local session anytime from the Account modal via **Sign Out**.

### Downloading Music

- **Paste links**: Paste one or more Apple Music song, album, playlist, artist, or music video URLs (or `isrc:XXXXXXXXXXXX`) into the main bar and press `Enter`.
- **Search**: Type a query, choose **Songs**, **Albums**, **Playlists**, or **Videos**, and press `Enter`. Click any song to download, or click an album or playlist to open its tracklist.
- **Library**: Switch to **Library** in the top bar to browse your saved playlists, albums, songs, and music videos. Click any card to pick specific tracks or use the card's download button to queue the whole collection.
- **Settings**: Click the gear icon in the top-right corner to choose your download folder, audio quality, speed preset (`Normal 2x8`, `Fast 4x12`, `Turbo 6x16`), lyrics format (`lrc`, `enhanced-lrc`, `srt`, `ttml`, `enhanced-ttml`, `text`), lyrics-only mode, cover art, and overwrite behavior.

### Folder Organization

Downloads are automatically organized by category inside your configured Music Folder:

- `Playlists/<Playlist Name>/01 <Track Title>.m4a` -- Whole playlists and individual songs picked from inside a playlist.
- `Albums/<Album Artist>/<Album>/01 <Track Title>.m4a` -- Albums and individual tracks picked from inside an album.
- `Songs/<Artist>/<Track Title>.m4a` -- Standalone songs downloaded from Search, Library Songs, or direct song links.
- `Videos/<Artist>/<Video Title>.m4v` -- Music videos and uploaded videos.

## Android App (Standalone APK)

Aftertone-DL also includes a standalone Android app (`android/`) that embeds Python 3.11, `gamdl 5.0`, and the full web interface inside a single APK -- no PC, Termux, or companion server required.

- **Supported devices**: Android 7.0+ (API 24+) across all major architectures (`arm64-v8a`, `armeabi-v7a`, `x86_64`, `x86`), built as both per-ABI APKs and a single `Aftertone-DL-universal.apk`.
- **Storage**: Saves downloads directly into `Music/Aftertone-DL/` (organized into `Playlists/`, `Albums/`, `Songs/`, and `Videos/`) and notifies Android's media scanner so tracks appear in your music player right away.
- **Background downloads**: Runs a local foreground service so active downloads continue when the screen turns off.
- **Prebuilt APKs**: Download from the **Actions** tab (latest `Build Android APK` workflow run) or from **Releases** when a version tag (`v*`) is pushed.

## Privacy and Local Files

Aftertone-DL runs strictly on `127.0.0.1` (loopback only) and never sends your credentials anywhere other than Apple's official authentication endpoints via gamdl.

Runtime files created on your machine are stored in `data/` (excluded by `.gitignore`):

- `data/apple-auth.json` -- Your local Apple Account session and device state. Never share or commit this file.
- `data/config.yml` -- Local preferences validated by gamdl.
- `data/media.sqlite3` -- Local index of downloaded tracks used to skip duplicates cleanly.

## Troubleshooting

- **Did not receive a 2FA verification code**: Apple's Store login pushes verification prompts to trusted Apple devices rather than sending SMS automatically. On an iPhone, iPad, or Mac signed into the same Apple Account, open **Settings -> [Your Name] -> Sign-In & Security -> Two-Factor Authentication -> Get Verification Code** and enter the 6-digit code in the prompt.
- **Store error `failureType=3058` (offline device limit)**: This indicates your Apple Account has reached its authorized-device limit for Store/FairPlay playback. In **Auto (Best)** or **AAC 256** mode, Aftertone-DL automatically falls back to WebPlayback + Widevine AAC 256 so downloads still complete. To restore ALAC Lossless / Hi-Res, open Apple Music, Apple TV, or iTunes on a computer, go to **Account -> View My Account -> Manage Devices / Authorizations**, and remove an unused device or computer.
- **Port 8765 already in use by another app**: Launch with `.\.venv\Scripts\python app.py --port 8766`.

## Running Tests

```powershell
.\.venv\Scripts\python test_app.py -v
```

## Project Structure

- `app.py` -- Local `aiohttp` server, persistent gamdl 5.0 session manager, collection/library/search endpoints, and SSE download queue.
- `index.html` -- Self-contained single-page frontend (no Node or build step required).
- `start.bat` -- Windows launcher targeting the local `.venv`.
- `requirements.txt` -- Pinned Python dependencies (`gamdl 5.0`, `pywidevine`, `aiohttp`).
- `test_app.py` -- Offline unit tests covering API routes, 2FA login flow, fallback logic, config validation, and folder path guards.

## Acknowledgments

Powered by [glomatico/gamdl](https://github.com/glomatico/gamdl). This project is intended for personal use with an active Apple Music subscription.

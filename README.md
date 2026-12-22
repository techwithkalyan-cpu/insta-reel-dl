# Reel4K — Instagram Reel 4K Downloader (Full-Stack)

Local ga run chesukune **Instagram Reel Downloader** web app:
- Automatic highest original quality download (`yt-dlp`)
- Automatic **4K Upscale** (`ffmpeg` Lanczos + H.264 CRF 18 + mild sharpening) — vertical reels `2160×3840`, landscape `3840×2160`
- **Reel Preview** (thumbnail, caption, creator handle, duration, original vs 4K resolution)
- **Audio-Only MP3** (320 kbps) option
- **Batch Download** (multiple Instagram Reel links okesari + Download All ZIP)

## 1. Prerequisites
- **Python 3.10+** — https://www.python.org/downloads/
- **FFmpeg** (4K upscale & MP3 extraction kosam compulsory):
  - **Windows:** `winget install Gyan.FFmpeg` (install ayyaka terminal restart cheyandi)
  - **macOS:** `brew install ffmpeg`
  - **Ubuntu/Debian:** `sudo apt install ffmpeg`

## 2. Easy Run
- **Windows:** `start.bat` double-click cheyandi.
- **macOS / Linux:**
  ```bash
  chmod +x start.sh
  ./start.sh
  ```

Browser lo open cheyandi: `http://127.0.0.1:5000`

## 3. Manual Run
```bash
python -m venv venv
# Windows: venv\Scripts\activate
# Mac/Linux: source venv/bin/activate
pip install -r requirements.txt
python app.py
```

## 4. Private / Login-Required Reels (Optional)
Instagram konni reels ki login adugite:
1. Browser extension tho mee Instagram cookies ni Netscape format lo `cookies.txt` ga export cheyandi.
2. Aa `cookies.txt` file ni `app.py` unna folder lo pettandi.
3. App automatic ga detect chesukuni use chestundi.

## Note
Instagram Reels native ga mostly 1080p varake vastayi. `4K Auto Upscale` mode highest original video ni download chesi `ffmpeg` Lanczos scaling tho 4K (`2160×3840`) ki upscale chesi clean MP4 ga istundi.

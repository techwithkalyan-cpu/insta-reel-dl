#!/usr/bin/env bash
set -e
echo "============================================"
echo "  Reel4K - Setup & Start"
echo "============================================"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[ERROR] python3 dorakaledu. Install Python 3.10+ first."
  exit 1
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "[WARNING] ffmpeg dorakaledu. Install cheyandi:"
  echo "  macOS: brew install ffmpeg"
  echo "  Ubuntu/Debian: sudo apt install ffmpeg"
fi

if [ ! -d "venv" ]; then
  python3 -m venv venv
fi

source venv/bin/activate
pip install -r requirements.txt
echo "Server starting at http://127.0.0.1:5000"
python app.py

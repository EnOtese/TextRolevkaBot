#!/data/data/com.termux/files/usr/bin/bash
set -e

cd "$(dirname "$0")"

if [ -d ".git" ] && command -v git >/dev/null 2>&1; then
  git pull --ff-only || true
fi

if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock || true
fi

if [ -f "TextRolevkaBot_mobile.py" ]; then
  python3 TextRolevkaBot_mobile.py
else
  python3 bot_mobile.py
fi

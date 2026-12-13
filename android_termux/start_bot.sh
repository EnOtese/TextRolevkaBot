#!/data/data/com.termux/files/usr/bin/bash
cd "$(dirname "$0")"
termux-wake-lock 2>/dev/null || true
while true; do
  python TextRolevkaBot_mobile.py
  echo "Бот остановился. Перезапуск через 3 сек... (Ctrl+C чтобы выйти)"
  sleep 3
done

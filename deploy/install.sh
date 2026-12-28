#!/bin/sh
# Install CTV as a systemd service for the current user. Re-run any time to update.
set -eu
cd "$(dirname "$0")/.."
APP_DIR=$(pwd)
USER_NAME=$(id -un)

command -v ffmpeg >/dev/null || sudo apt-get install -y ffmpeg
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install --quiet --upgrade pip
.venv/bin/pip install --quiet --upgrade -e . yt-dlp

# Older versions updated yt-dlp blindly with a timer; CTV now does it itself, self-tested (Settings → Updates).
if [ -f /etc/systemd/system/ctv-ytdlp-update.timer ]; then
  sudo systemctl disable --now ctv-ytdlp-update.timer || true
  sudo rm -f /etc/systemd/system/ctv-ytdlp-update.timer /etc/systemd/system/ctv-ytdlp-update.service
fi
sed -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@DATA_DIR@|${CTV_DATA_DIR:-$APP_DIR/data}|g" -e "s|@USER@|$USER_NAME|g" deploy/ctv.service | sudo tee /etc/systemd/system/ctv.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable ctv.service
sudo systemctl restart ctv.service

IP=$(hostname -I | awk '{print $1}')
echo "CTV is running: http://$IP:8000  (logs: journalctl -u ctv -f)"

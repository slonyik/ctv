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

for f in ctv.service ctv-ytdlp-update.service ctv-ytdlp-update.timer; do
  sed -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@USER@|$USER_NAME|g" "deploy/$f" | sudo tee "/etc/systemd/system/$f" >/dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable --now ctv-ytdlp-update.timer
sudo systemctl enable ctv.service
sudo systemctl restart ctv.service

IP=$(hostname -I | awk '{print $1}')
echo "CTV is running: http://$IP:8000  (logs: journalctl -u ctv -f)"

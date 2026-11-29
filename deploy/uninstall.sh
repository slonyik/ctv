#!/bin/sh
# Remove the systemd units (keeps the code and your video library in data/).
set -eu
sudo systemctl disable --now ctv.service ctv-ytdlp-update.timer || true
sudo rm -f /etc/systemd/system/ctv.service /etc/systemd/system/ctv-ytdlp-update.service /etc/systemd/system/ctv-ytdlp-update.timer
sudo systemctl daemon-reload
echo "CTV service removed. Library data is still in $(cd "$(dirname "$0")/.." && pwd)/data"

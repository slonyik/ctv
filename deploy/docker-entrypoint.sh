#!/bin/sh
# YouTube changes often break older yt-dlp versions: update on every container start
# (restart the container — e.g. nightly — to pick up new releases).
if [ "${CTV_YTDLP_AUTOUPDATE:-1}" = "1" ]; then
  timeout 120 pip install --quiet --no-cache-dir --upgrade yt-dlp \
    && echo "yt-dlp $(python -m yt_dlp --version)" \
    || echo "warning: yt-dlp update failed, using $(python -m yt_dlp --version)" >&2
fi
exec python -m ctv.main "$@"

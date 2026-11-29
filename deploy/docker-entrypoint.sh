#!/bin/sh
# Start CTV through its boot guard. Component updates (yt-dlp, …) are handled by CTV itself
# (Settings → Updates): self-tested, rolled back automatically if anything breaks.
exec python -m ctv.boot "$@"

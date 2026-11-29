# CTV — send a video link, watch it on the TV.
FROM python:3.14-slim

# ffmpeg: merge/remux/previews · iproute2: interface discovery for SSDP · tini: clean signal handling
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg iproute2 tini \
 && rm -rf /var/lib/apt/lists/*

ARG UID=1000
ARG GID=1000
RUN groupadd -g ${GID} ctv && useradd -u ${UID} -g ctv -m -s /usr/sbin/nologin ctv \
 && python -m venv /opt/venv && chown -R ctv:ctv /opt/venv \
 && mkdir /data && chown ctv:ctv /data

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CTV_DATA_DIR=/data \
    CTV_PORT=8000 \
    CTV_YTDLP_AUTOUPDATE=1

USER ctv
WORKDIR /app
COPY --chown=ctv:ctv pyproject.toml README.md ./
COPY --chown=ctv:ctv ctv ./ctv
RUN pip install --no-cache-dir . yt-dlp

COPY --chown=ctv:ctv deploy/docker-entrypoint.sh /usr/local/bin/ctv-entrypoint
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"CTV_PORT\"]}/api/stats', timeout=4)"
ENTRYPOINT ["tini", "--", "ctv-entrypoint"]

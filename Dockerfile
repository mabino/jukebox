# jukebox: family jukebox. Pinned bases; rebuild to pick up security updates.
FROM denoland/deno:bin-2.9.9 AS deno
FROM ghcr.io/astral-sh/uv:0.13.10 AS uv

FROM python:3.14.11-slim-trixie
# ffmpeg: audio remux/transcode + SponsorBlock cuts. deno: yt-dlp's YouTube challenge solver.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 1000 --create-home --home-dir /home/jukebox jukebox
COPY --from=deno /deno /usr/local/bin/deno
COPY --from=uv /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev && rm /usr/local/bin/uv

# Everything writable lives in /data (state, cache) or /tmp, so the root filesystem
# can be mounted read-only.
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    JUKEBOX_DATA_DIR=/data \
    XDG_CACHE_HOME=/tmp/cache \
    DENO_DIR=/tmp/deno \
    HOME=/tmp
USER 1000:1000
EXPOSE 8080 8081
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('JUKEBOX_PORT', '8080'), timeout=4)"]
CMD ["python", "-m", "jukebox"]

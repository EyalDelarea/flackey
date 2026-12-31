# Secrets are not baked in (.dockerignore drops .env). Run with:
#   docker run --env-file .env -v flackey-data:/data -v /path/to/library:/library -p 127.0.0.1:8765:8765 flackey
# and log in once beforehand with `docker run --env-file .env -it -v flackey-data:/data flackey uv run flackey login`.
# Base images pinned by digest (multi-arch index); Dependabot's docker entry bumps tag and digest together.
FROM node:26-slim@sha256:a74d637856659a6f5bb7e8e815a0c9c0be1901711ae0d0279c1e8a53e8d0c27e AS ui
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.12.15@sha256:62f8c047d0a0e9ece6b53fc63df902585a67a47a7f318ddec4a37db586edc8e3 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY --from=ui /web/dist ./web/dist
RUN uv sync --frozen --no-dev
RUN groupadd -r flackey && useradd -r -g flackey -d /app flackey \
    && mkdir -p /data /library \
    && chown -R flackey:flackey /app /data /library
USER flackey
ENV DATA_DIR=/data LIBRARY_ROOT=/library WEB_PORT=8765 WEB_HOST=0.0.0.0
VOLUME ["/data", "/library"]
EXPOSE 8765
CMD ["uv", "run", "flackey", "start", "--no-browser"]

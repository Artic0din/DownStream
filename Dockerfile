# Unified single-container DownStream image (linux/amd64).
# Private config, CDMs (WVDs/, PRDs/), and Cookies/ are never baked into the image:
# mount them externally at /config (DOWNSTREAM_CONFIG_DIR=/config).

FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS media-tools

ARG TARGETARCH
RUN test "${TARGETARCH:-amd64}" = "amd64" || { echo "DownStream media binaries are pinned for linux/amd64 only" >&2; exit 1; }

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl unzip \
    && rm -rf /var/lib/apt/lists/*

# Pinned x86_64 media binaries verified against their release SHA-256 checksums.
ARG SHAKA=v3.9.3
ARG SHAKA_SHA256=7a3cf35ad146fd7810b4ededab363c8a3e6121d1b2c8391f53863126186f9ee6
ARG DOVI=2.3.4
ARG DOVI_SHA256=1844258e13c26607b32224bf1fa82b595d3b35949f5467405fda560daad32b3f
ARG HDR10PLUS=1.7.2
ARG HDR10PLUS_SHA256=06385f37a639d61ba21d4be3150c863846933bc3b58110e094d8fc8f1c2249f2
ARG BENTO4=1-6-0-641
ARG BENTO4_SHA256=d48dc6b164941212e5614237b4d9aeff81d4d111ee8b1508892764078a0870e8

RUN set -eux; \
    mkdir -p /out/bin /tmp/tools; \
    cd /tmp/tools; \
    curl -fsSLo shaka "https://github.com/shaka-project/shaka-packager/releases/download/${SHAKA}/packager-linux-x64"; \
    curl -fsSLo dovi.tgz "https://github.com/quietvoid/dovi_tool/releases/download/${DOVI}/dovi_tool-${DOVI}-x86_64-unknown-linux-musl.tar.gz"; \
    curl -fsSLo hdr.tgz "https://github.com/quietvoid/hdr10plus_tool/releases/download/${HDR10PLUS}/hdr10plus_tool-${HDR10PLUS}-x86_64-unknown-linux-musl.tar.gz"; \
    curl -fsSLo bento.zip "https://www.bok.net/Bento4/binaries/Bento4-SDK-${BENTO4}.x86_64-unknown-linux.zip"; \
    printf '%s  %s\n' \
        "${SHAKA_SHA256}" shaka \
        "${DOVI_SHA256}" dovi.tgz \
        "${HDR10PLUS_SHA256}" hdr.tgz \
        "${BENTO4_SHA256}" bento.zip \
        | sha256sum -c -; \
    install -m 0755 shaka /out/bin/shaka-packager; \
    tar xzf dovi.tgz -C /out/bin; \
    tar xzf hdr.tgz -C /out/bin; \
    unzip -j bento.zip '*/bin/mp4decrypt' -d /out/bin; \
    chmod 0755 /out/bin/*; \
    rm -rf /tmp/tools


FROM node:26.14.0-trixie-slim@sha256:0266f6c9d930c7e62881a56f737231ea23fc02b0e96703da0784a09032f71389 AS frontend-builder

RUN npm install -g pnpm@12.29.0

WORKDIR /src
COPY frontend/package.json frontend/pnpm-lock.yaml ./frontend/
RUN pnpm --dir frontend install --frozen-lockfile

COPY frontend ./frontend
COPY downstream/web/static ./downstream/web/static
RUN pnpm --dir frontend run build


FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb /uv /usr/local/bin/uv

# git is needed at build time for pinned git dependencies in uv.lock.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates git \
    && rm -rf /var/lib/apt/lists/*

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_PREFERENCE=only-system \
    UV_PYTHON_DOWNLOADS=0 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1

WORKDIR /src
COPY pyproject.toml uv.lock hatch_build.py README.md LICENSE THIRD_PARTY_NOTICES.md ./
RUN uv sync --locked --no-dev --no-install-project

COPY CHANGELOG.md ./
COPY downstream ./downstream
COPY --from=frontend-builder /src/downstream/web/dist ./downstream/web/dist
RUN uv build --wheel --out-dir /tmp/dist \
    && uv pip install --python /opt/venv/bin/python --no-deps --compile-bytecode /tmp/dist/downstream-*.whl \
    && rm -rf /tmp/dist


FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS runtime

ARG SOURCE_REVISION=""
ARG BUILD=""

LABEL org.opencontainers.image.title="DownStream" \
      org.opencontainers.image.description="Unified streaming archival downloader, built-in service adapters, web UI, and Sonarr automation." \
      org.opencontainers.image.source="https://github.com/threadalus/DownStream" \
      org.opencontainers.image.revision="${SOURCE_REVISION}" \
      org.opencontainers.image.licenses="GPL-3.0-only"

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates ffmpeg git libmediainfo0v5 mkvtoolnix tini tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY --from=media-tools /out/bin/ /usr/local/bin/
COPY --from=builder /opt/venv /opt/venv

RUN groupadd --gid 1000 downstream \
    && useradd --uid 1000 --gid 1000 --home-dir /data --no-create-home --shell /usr/sbin/nologin downstream \
    && mkdir -p /config /data /downloads \
    && chown 1000:1000 /config /data /downloads \
    && chmod 0775 /config /data /downloads

ENV PATH=/opt/venv/bin:$PATH \
    HOME=/data \
    DOWNSTREAM_CONFIG_DIR=/config \
    DOWNSTREAM_DATA_DIR=/data \
    DOWNSTREAM_DATA=/data \
    DOWNSTREAM_DOWNLOADS=/downloads \
    DOWNLOADS=/downloads \
    HOST=0.0.0.0 \
    PORT=8788 \
    TZ=Australia/Melbourne \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DOWNSTREAM_BUILD=$BUILD

USER 1000:1000
WORKDIR /data
EXPOSE 8788
VOLUME ["/config", "/data", "/downloads"]

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8788\")}/health', timeout=4)"

ENTRYPOINT ["/usr/bin/tini", "-s", "--", "downstream"]

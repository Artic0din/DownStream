# syntax=docker/dockerfile:1.7
#
# DownStream single-architecture (linux/amd64) application image targeting the verified
# Synology NAS Docker host (x86_64, Docker 24.0.2).
#
# Reuses the inspected Bento4 (mp4decrypt) and media-tools stages from the prior draft
# (ffmpeg, mkvtoolnix, gpac, libmediainfo, shaka-packager 2.6.1, dovi_tool, hdr10plus_tool)
# on Pure Python 3.13 + uv (ADR-001).

ARG PYTHON_VERSION=3.13

# ---------------------------------------------------------------- python base ---
FROM --platform=linux/amd64 python:${PYTHON_VERSION}-slim-trixie AS python-base

ARG TARGETARCH=amd64
RUN set -eux; \
    if [ "${TARGETARCH}" != "amd64" ]; then \
        echo "error: DownStream currently targets linux/amd64 only (got TARGETARCH=${TARGETARCH})" >&2; \
        exit 1; \
    fi

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    UV_NO_CACHE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH

COPY --from=ghcr.io/astral-sh/uv:0.12.22@sha256:f513a91fc62fe7c17567eee97230dd198e43edb8a9fbecca843714a4358fe1bc /uv /uvx /usr/local/bin/

# -------------------------------------------------------------------- bento4 ---
# Build mp4decrypt in an isolated stage so compilers never reach the runtime image.
FROM python-base AS bento4

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends build-essential cmake git ca-certificates; \
    rm -rf /var/lib/apt/lists/*

ARG BENTO4_TAG=v1.6.0-641

RUN set -eux; \
    git clone --depth 1 --branch "${BENTO4_TAG}" \
        https://github.com/axiomatic-systems/Bento4 /tmp/bento4; \
    cmake -S /tmp/bento4 -B /tmp/bento4/build \
        -DCMAKE_BUILD_TYPE=Release -DBUILD_APPS=ON >/dev/null; \
    cmake --build /tmp/bento4/build --target mp4decrypt -j"$(nproc)"; \
    install -m 0755 /tmp/bento4/build/mp4decrypt /usr/local/bin/mp4decrypt

# --------------------------------------------------------------- media tools ---
# Native media decryption and muxing tools. shaka-packager is deliberately pinned to 2.6.1
# (3.0-3.9.x segfault on single-track MP4 files with track_id >= 2).
FROM python-base AS media-tools

ARG SHAKA_VERSION=2.6.1
ARG SHAKA_SHA256=328317e8f12dbcf9a5a172704699c2da51e54feb68cec5787666c2ab07b2c88d
ARG DOVI_VERSION=2.3.4
ARG DOVI_SHA256=1844258e13c26607b32224bf1fa82b595d3b35949f5467405fda560daad32b3f
ARG HDR10PLUS_VERSION=1.7.2
ARG HDR10PLUS_SHA256=06385f37a639d61ba21d4be3150c863846933bc3b58110e094d8fc8f1c2249f2

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        ca-certificates curl \
        ffmpeg \
        mkvtoolnix \
        gpac \
        libmediainfo0v5 \
        gosu \
        tini \
        passwd \
        tzdata; \
    rm -rf /var/lib/apt/lists/*

COPY --from=bento4 /usr/local/bin/mp4decrypt /usr/local/bin/mp4decrypt

RUN set -eux; \
    cd /tmp; \
    curl -fsSLo packager \
        "https://github.com/shaka-project/shaka-packager/releases/download/v${SHAKA_VERSION}/packager-linux-x64"; \
    echo "${SHAKA_SHA256}  packager" | sha256sum -c -; \
    install -m 0755 packager /usr/local/bin/shaka-packager; \
    ln -sf /usr/local/bin/shaka-packager /usr/local/bin/packager; \
    rm packager

RUN set -eux; \
    cd /tmp; \
    curl -fsSLo dovi.tgz \
        "https://github.com/quietvoid/dovi_tool/releases/download/${DOVI_VERSION}/dovi_tool-${DOVI_VERSION}-x86_64-unknown-linux-musl.tar.gz"; \
    echo "${DOVI_SHA256}  dovi.tgz" | sha256sum -c -; \
    tar xzf dovi.tgz -C /usr/local/bin; \
    curl -fsSLo hdr.tgz \
        "https://github.com/quietvoid/hdr10plus_tool/releases/download/${HDR10PLUS_VERSION}/hdr10plus_tool-${HDR10PLUS_VERSION}-x86_64-unknown-linux-musl.tar.gz"; \
    echo "${HDR10PLUS_SHA256}  hdr.tgz" | sha256sum -c -; \
    tar xzf hdr.tgz -C /usr/local/bin; \
    rm -f dovi.tgz hdr.tgz; \
    chmod 0755 /usr/local/bin/dovi_tool /usr/local/bin/hdr10plus_tool

# ------------------------------------------------------------------ runtime ---
FROM media-tools AS runtime

ARG SOURCE_REVISION=""
LABEL org.opencontainers.image.revision="${SOURCE_REVISION}" \
      org.opencontainers.image.title="DownStream" \
      org.opencontainers.image.description="Private Docker application consolidating unshackle, Unshacklarr, and Molt."

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project

COPY src ./src
RUN uv sync --locked --no-dev --no-editable

COPY rootfs/entrypoint.sh /usr/local/bin/downstream-entrypoint.sh
RUN chmod 0755 /usr/local/bin/downstream-entrypoint.sh

ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    HOME=/data \
    XDG_CONFIG_HOME=/config \
    DOWNSTREAM_HOST=0.0.0.0 \
    DOWNSTREAM_PORT=8788 \
    DOWNSTREAM_LOG_LEVEL=info \
    DOWNSTREAM_DATA_DIR=/data \
    DOWNSTREAM_CONFIG_DIR=/config \
    DOWNSTREAM_DOWNLOADS_DIR=/downloads

EXPOSE 8788
VOLUME ["/data", "/config", "/downloads"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; port = (os.environ.get('DOWNSTREAM_PORT') or '8788').strip(); urllib.request.urlopen(f'http://127.0.0.1:{port}/health?strict=true', timeout=4)"

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/downstream-entrypoint.sh"]
CMD ["downstream"]

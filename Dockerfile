# DownStream: the web page, the schedule and Sonarr's imports. The downloads are Unshackle
# serve's job, in its own container (docker/unshackle.Dockerfile) or anywhere else.
FROM python:3.12-slim-trixie

ARG SOURCE_REVISION=""
LABEL org.opencontainers.image.revision=$SOURCE_REVISION

# mkvtoolnix: joining an episode's parts and titling the files
RUN apt-get update && apt-get install -y --no-install-recommends mkvtoolnix tzdata \
    && rm -rf /var/lib/apt/lists/*

# uv installs exactly what uv.lock says, the versions the tests ran with, into the image's Python
COPY --from=ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/usr/local UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_CACHE=1

WORKDIR /app
# The dependencies first: a change to the code alone reuses this layer
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --no-install-project
COPY unshacklarr ./unshacklarr
COPY CHANGELOG.md ./
RUN uv sync --locked --no-dev --no-editable

# A test build of a branch says so in the page (docker build --build-arg BUILD=features-aed807a); a release has none
ARG BUILD=""
# the data folder under its old name: an UNSHACKLARR_DATA set on a container from before the rename still overrides it
ENV UNSHACKLARR_DATA=/data DOWNLOADS=/downloads HOST=0.0.0.0 PORT=8788 PYTHONUNBUFFERED=1 DOWNSTREAM_BUILD=$BUILD
EXPOSE 8788
VOLUME ["/data"]
# DownStream itself answering (Sonarr or Unshackle down is not its fault: /health?strict=1 says that too)
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8788\")}/health', timeout=4)"
ENTRYPOINT ["downstream"]

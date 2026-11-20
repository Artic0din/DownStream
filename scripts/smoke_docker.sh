#!/usr/bin/env bash
# Local/CI smoke test for the single-architecture linux/amd64 DownStream image.
# Verifies visible startup failures, strict /health (all 6 media tools + writable dirs),
# bearer vs *arr route separation, OpenAPI serving, and query-secret log redaction.
set -euo pipefail

IMAGE="${DOWNSTREAM_SMOKE_IMAGE:-downstream:ci}"
CONTAINER="${DOWNSTREAM_SMOKE_CONTAINER:-downstream-smoke-$$}"
HOST_PORT="${DOWNSTREAM_SMOKE_PORT:-18788}"
DOCKER_BIN="${DOCKER_BIN:-docker}"
DO_BUILD=1
CLEANUP_IMAGE=0

for arg in "$@"; do
    case "$arg" in
        --no-build) DO_BUILD=0 ;;
        --cleanup-image) CLEANUP_IMAGE=1 ;;
        *)
            echo "usage: $0 [--no-build] [--cleanup-image]" >&2
            exit 2
            ;;
    esac
done

cleanup() {
    "${DOCKER_BIN}" rm -f "${CONTAINER}" >/dev/null 2>&1 || true
    if [ "${CLEANUP_IMAGE}" -eq 1 ]; then
        "${DOCKER_BIN}" rmi -f "${IMAGE}" >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT

if [ "${DO_BUILD}" -eq 1 ]; then
    "${DOCKER_BIN}" build --platform linux/amd64 -t "${IMAGE}" .
fi

echo "[smoke] verifying visible startup failures..."
if output=$("${DOCKER_BIN}" run --rm --platform linux/amd64 "${IMAGE}" 2>&1); then
    echo "error: container started without DOWNSTREAM_API_TOKEN" >&2
    exit 1
fi
echo "${output}" | grep -q "DOWNSTREAM_API_TOKEN"

if output=$("${DOCKER_BIN}" run --rm --platform linux/amd64 \
    -e DOWNSTREAM_API_TOKEN=duplicate-secret \
    -e DOWNSTREAM_ARR_API_KEY=duplicate-secret \
    "${IMAGE}" 2>&1); then
    echo "error: container started with identical bearer and arr keys" >&2
    exit 1
fi
echo "${output}" | grep -q "must differ"

if output=$("${DOCKER_BIN}" run --rm --platform linux/amd64 \
    -e PUID=notanumber \
    -e DOWNSTREAM_API_TOKEN=smoke-app-token \
    "${IMAGE}" 2>&1); then
    echo "error: container started with non-numeric PUID" >&2
    exit 1
fi
echo "${output}" | grep -q "PUID must be a non-negative integer"

APP_TOKEN="smoke-fixture-bearer-token-001"
ARR_KEY="smoke-fixture-arr-key-002"

echo "[smoke] starting ephemeral container ${CONTAINER} on 127.0.0.1:${HOST_PORT}..."
"${DOCKER_BIN}" run -d --platform linux/amd64 --name "${CONTAINER}" \
    -p "127.0.0.1:${HOST_PORT}:8788" \
    -e PUID=1000 \
    -e PGID=1000 \
    -e DOWNSTREAM_PORT="" \
    -e DOWNSTREAM_API_TOKEN="${APP_TOKEN}" \
    -e DOWNSTREAM_ARR_API_KEY="${ARR_KEY}" \
    "${IMAGE}" >/dev/null

BASE="http://127.0.0.1:${HOST_PORT}"
HEALTH_JSON=""
for _ in $(seq 1 30); do
    if HEALTH_JSON=$(curl -fsS "${BASE}/health?strict=true" 2>/dev/null); then
        break
    fi
    sleep 1
done

if [ -z "${HEALTH_JSON}" ]; then
    echo "error: /health?strict=true did not become healthy" >&2
    "${DOCKER_BIN}" logs "${CONTAINER}" >&2 || true
    exit 1
fi

echo "[smoke] /health?strict=true -> ${HEALTH_JSON}"
python3 - "${HEALTH_JSON}" <<'PY'
import json, sys
body = json.loads(sys.argv[1])
assert body["status"] == "ok", body
assert body["architecture"] in ("x86_64", "amd64"), body
assert all(body["media_tools"].values()), body["media_tools"]
assert all(d["exists"] and d["writable"] for d in body["directories"].values()), body["directories"]
PY

# Exercise the exact Dockerfile HEALTHCHECK logic inside the running container (with DOWNSTREAM_PORT="").
"${DOCKER_BIN}" exec "${CONTAINER}" python -c \
    "import os, urllib.request; port = (os.environ.get('DOWNSTREAM_PORT') or '8788').strip(); urllib.request.urlopen(f'http://127.0.0.1:{port}/health?strict=true', timeout=4)"

# Verify all installed media binaries actually execute on this kernel/glibc.
"${DOCKER_BIN}" exec "${CONTAINER}" sh -eu -c '
    ffmpeg -version >/dev/null
    mkvmerge --version >/dev/null
    shaka-packager --version >/dev/null
    dovi_tool --version >/dev/null
    hdr10plus_tool --version >/dev/null
    mp4decrypt 2>&1 | grep -qi "mp4decrypt"
'

echo "[smoke] checking bearer vs *arr route separation and OpenAPI..."
test "$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/api/v1/system")" = "401"
test "$(curl -s -o /dev/null -w '%{http_code}' -H "X-Api-Key: ${ARR_KEY}" "${BASE}/api/v1/system")" = "403"
test "$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer ${APP_TOKEN}" "${BASE}/api/v1/system")" = "200"
test "$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer ${APP_TOKEN}" "${BASE}/api/v1/arr/status")" = "403"
test "$(curl -s -o /dev/null -w '%{http_code}' -H "X-Api-Key: ${ARR_KEY}" "${BASE}/api/v1/arr/status")" = "200"
test "$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/api/v1/arr/status?apikey=${ARR_KEY}")" = "200"
test "$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/api/v1/arr/status?%61pikey=${ARR_KEY}")" = "200"
test "$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/api/v1/openapi.json")" = "200"

LOGS=$("${DOCKER_BIN}" logs "${CONTAINER}" 2>&1)
if echo "${LOGS}" | grep -q "${ARR_KEY}"; then
    echo "error: raw arr API key leaked into container logs" >&2
    exit 1
fi
echo "${LOGS}" | grep -q "apikey=REDACTED"
echo "${LOGS}" | grep -q "%61pikey=REDACTED"

echo "[smoke] PASS: linux/amd64 container build, startup errors, health, auth, OpenAPI, and log redaction verified"

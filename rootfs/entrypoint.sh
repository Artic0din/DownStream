#!/bin/sh
# DownStream container entrypoint.
# Validates PUID/PGID, ensures mounted runtime directories exist, drops privileges via gosu,
# and execs the DownStream application under tini.
set -eu

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
DATA_DIR="${DOWNSTREAM_DATA_DIR:-/data}"
CONFIG_DIR="${DOWNSTREAM_CONFIG_DIR:-/config}"
DOWNLOADS_DIR="${DOWNSTREAM_DOWNLOADS_DIR:-/downloads}"
export HOME="${DATA_DIR}"
export XDG_CONFIG_HOME="${CONFIG_DIR}"

log() { printf '[downstream] %s\n' "$*" >&2; }

is_uint() {
    case "$1" in
        ''|*[!0-9]*) return 1 ;;
        *) return 0 ;;
    esac
}

if ! is_uint "${PUID}"; then
    log "startup error: PUID must be a non-negative integer, got '${PUID}'"
    exit 2
fi
if ! is_uint "${PGID}"; then
    log "startup error: PGID must be a non-negative integer, got '${PGID}'"
    exit 2
fi

for dir in "${DATA_DIR}" "${CONFIG_DIR}" "${DOWNLOADS_DIR}"; do
    if [ ! -d "${dir}" ]; then
        mkdir -p "${dir}" || {
            log "startup error: failed to create directory ${dir}"
            exit 2
        }
    fi
done

if [ "$(id -u)" = "0" ] && [ "${PUID}:${PGID}" != "0:0" ]; then
    if ! getent group "${PGID}" >/dev/null 2>&1; then
        groupadd -g "${PGID}" downstream
    fi
    if ! getent passwd "${PUID}" >/dev/null 2>&1; then
        useradd -u "${PUID}" -g "${PGID}" -d "${DATA_DIR}" -M -s /usr/sbin/nologin downstream
    fi
    for dir in "${DATA_DIR}" "${CONFIG_DIR}"; do
        chown -R "${PUID}:${PGID}" "${dir}" || {
            log "startup error: cannot chown ${dir} to ${PUID}:${PGID}"
            exit 2
        }
    done
    chown "${PUID}:${PGID}" "${DOWNLOADS_DIR}" 2>/dev/null || \
        log "warning: cannot chown ${DOWNLOADS_DIR} (read-only or external mount?)"
    exec gosu "${PUID}:${PGID}" "$@"
fi

exec "$@"

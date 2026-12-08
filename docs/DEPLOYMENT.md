# Deploying DownStream

DownStream runs as a **single container** (`ghcr.io/artic0din/downstream`, `linux/amd64`) serving both the web UI / Sonarr scheduler and the embedded downloader REST API on port `8788`. All 14 built-in streaming service adapters ship inside the image; private configuration, CDMs, and cookies are mounted externally and never baked into the image.

## Quickstart (Docker Compose)

1. Copy `.env.example` to `.env` next to `docker-compose.yml` and set your host paths and `PUID`/`PGID` (matching Sonarr file ownership).
2. Load your `.env` values, create the three host directories, and ensure they are owned/writable by `PUID:PGID` **before** starting Compose (so Docker does not create root-owned folders):
   ```bash
   set -a && . ./.env && set +a
   mkdir -p "${CONFIG_DIR:-./config}" "${DATA_DIR:-./data}" "${DOWNLOADS_DIR:-./downloads}"
   chown -R "${PUID:-1000}:${PGID:-1000}" "${CONFIG_DIR:-./config}" "${DATA_DIR:-./data}" "${DOWNLOADS_DIR:-./downloads}"
   ```
   - `CONFIG_DIR` (`/config`): `downstream.yaml`, `WVDs/`, `PRDs/`, `Cookies/` (kept outside Git).
   - `DATA_DIR` (`/data`): web UI `config.yaml`, job queue/history, cache, logs, and temp files. When upgrading from a legacy two-container install, mount your existing UI data directory (or copy its contents) at `/data` so existing settings, series, and scheduler history are preserved.
   - `DOWNLOADS_DIR` (`/downloads`): completed media folder shared with Sonarr.
3. Start the container (binds `127.0.0.1:8788` by default; place a TLS-terminating reverse proxy in front for remote access, or set `BIND_HOST=0.0.0.0` only on a trusted LAN):
   ```bash
   docker compose up -d
   ```
4. Check health:
   ```bash
   curl -fsS http://127.0.0.1:8788/health
   ```
   Read the first-run setup code from `docker logs downstream` (or pass `SETUP_TOKEN`).

> **Note:** On NAS hosts managed by Dockhand, use `docker stop` followed by `docker start` (or a stack recreate) rather than Dockhand's `/restart` endpoint.

## External Private Config Layout

Mount private assets at `/config` (`DOWNSTREAM_CONFIG_DIR=/config`):

```text
/config/
├── downstream.yaml   # Engine config (serve.api_secret, cdm mappings, credentials, proxies)
├── WVDs/             # Widevine .wvd device files
├── PRDs/             # PlayReady .prd device files
└── Cookies/          # Per-service Netscape cookie files
```

Do **not** bind-mount a legacy `/services` folder over the container unless you intentionally want to override specific built-in adapters. To override one or more adapters temporarily, mount a separate host directory (for example `/overrides`) and set `DOWNSTREAM_SERVICES_DIR=/overrides`; any adapter not present in that directory automatically falls back to the built-in copy in `site-packages/downstream/services/`.

## Environment Variable Migration Table

DownStream reads canonical `DOWNSTREAM_*` variables first and falls back to allowlisted legacy aliases non-destructively (leaving legacy files untouched on disk for safe rollback).

| Legacy variable | Canonical variable | Status | Behavior in single-container DownStream |
| --- | --- | --- | --- |
| `UNSHACKLE_CONFIG_DIR` | `DOWNSTREAM_CONFIG_DIR` | Supported alias | Directory (or file path) for `downstream.yaml`, `WVDs/`, `PRDs/`, `Cookies/`. Falls back to read-only `unshackle.yaml` if `downstream.yaml` does not exist yet; writes always go to `downstream.yaml`. |
| `UNSHACKLE_CONFIG` | `DOWNSTREAM_CONFIG_DIR` | Supported alias | Same resolution as above; file-valued paths resolve their parent as the config directory. |
| `UNSHACKLE_DATA_DIR` | `DOWNSTREAM_DATA_DIR` | Supported alias | Engine runtime data directory (cache, temp, logs, fallback cookies/CDMs when not present under `/config`). |
| `UNSHACKLARR_DATA` | `DOWNSTREAM_DATA` / `DOWNSTREAM_DATA_DIR` | Supported alias | Web UI and Sonarr scheduler state directory (`config.yaml`, backups, run history). In the unified image both default to `/data`. |
| `DOWNSTREAM_DATA` | `DOWNSTREAM_DATA` / `DOWNSTREAM_DATA_DIR` | Canonical | Preferred web/state path; falls back to `DOWNSTREAM_DATA_DIR` when unset. |
| `UNSHACKLE_SERVICES_DIR` | `DOWNSTREAM_SERVICES_DIR` | Supported alias | Optional override directory prepended ahead of the 14 built-in adapters. Omit during normal operation. |
| `UNSHACKLE_DOWNLOADS` | `DOWNSTREAM_DOWNLOADS` / `DOWNLOADS` | Supported alias | Download output directory. In the single container, set both `DOWNSTREAM_DOWNLOADS=/downloads` (engine/CLI) and `DOWNLOADS=/downloads` (web/Sonarr). |
| `UNSHACKLE_TEMP_DIR` | `DOWNSTREAM_TEMP_DIR` | Supported alias | Temporary working directory for active downloads (defaults to `/data/temp`). |
| `UNSHACKLE_WORKER_CONFIG` | `DOWNSTREAM_WORKER_CONFIG` | Renamed (internal) | Internal env var passed to per-job download worker processes. Do not set manually. |
| `UNSHACKLE_URL` | *(removed)* | Ignored (logged once) | Obsolete: the downloader engine now runs in-process inside the same container. Remove from compose/env. |
| `UNSHACKLE_API_KEY` | *(removed)* | Ignored (logged once) | Obsolete for UI-to-engine calls. External CLI/API clients authenticate against `serve.api_secret` in `/config/downstream.yaml` via `X-Secret-Key`. |

## Non-Root `PUID:PGID` Operation

The image defaults to `USER 1000:1000` and supports arbitrary numeric `user: "${PUID}:${PGID}"` (such as `1026:100` on Synology/NAS hosts):

- Keep `HOME=/data`, `DOWNSTREAM_CONFIG_DIR=/config`, `DOWNSTREAM_DATA_DIR=/data`, `DOWNSTREAM_DATA=/data`, `DOWNSTREAM_DOWNLOADS=/downloads`, and `DOWNLOADS=/downloads`.
- Ensure the host directories mapped to `/data`, `/downloads`, and `/config` are writable by the configured `PUID:PGID`.
- `/opt/venv` is pre-compiled and read-only safe (`PYTHONDONTWRITEBYTECODE=1`).

## Updating & Pinning by Digest

Every push to `main` builds a `linux/amd64` image, runs layer/secret checks and a `--user 1026:100 --read-only` live smoke test, pushes `ghcr.io/artic0din/downstream:sha-<full-commit>`, and promotes that exact manifest digest (`--prefer-index=false`) to `:latest` (and semver `>= v1.0.0` tags on release pushes).

For production NAS deployments, pin the exact immutable registry digest printed by CI (commit-SHA tags can move if a commit is rebuilt against an updated base image):

```yaml
image: ghcr.io/artic0din/downstream@sha256:<verified-digest>
```

## Rollback to Legacy Two-Container Stack

Because DownStream never modifies legacy `unshackle.yaml` or legacy per-user web configs in place and keeps engine config separate from UI state:

1. Stop the `downstream` container (`docker stop downstream`).
2. Restore the pre-cutover `/data` snapshot if you want to revert UI/scheduler state created after cutover.
3. Restore the backed-up legacy compose file (referencing the preserved local `unshackle-serve` image tag and the legacy UI image rollback tag).
4. Start the legacy stack (`docker compose up -d`) and verify `/api/health` and Sonarr connectivity.

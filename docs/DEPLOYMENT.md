# Deploying DownStream

DownStream runs as a **single container** (`ghcr.io/threadalus/downstream`, `linux/amd64`) serving both the web UI / Sonarr scheduler and the embedded downloader REST API on port `8788`. All 14 built-in streaming service adapters ship inside the image; private configuration, CDMs, and cookies are mounted externally and never baked into the image.

## Quickstart (Docker Compose)

1. Copy `.env.example` to `.env` next to `docker-compose.yml` and set your host paths and `PUID`/`PGID` (matching Sonarr file ownership).
2. Load your `.env` values, create the three host directories, and ensure they are owned/writable by `PUID:PGID` **before** starting Compose (so Docker does not create root-owned folders):
   ```bash
   set -a && . ./.env && set +a
   mkdir -p "${CONFIG_DIR:-./config}" "${DATA_DIR:-./data}" "${DOWNLOADS_DIR:-./downloads}"
   chown -R "${PUID:-1000}:${PGID:-1000}" "${CONFIG_DIR:-./config}" "${DATA_DIR:-./data}" "${DOWNLOADS_DIR:-./downloads}"
   ```
   - `CONFIG_DIR` (`/config`): `downstream.yaml`, `WVDs/`, `PRDs/`, `Cookies/` (kept outside Git).
   - `DATA_DIR` (`/data`): web UI `config.yaml`, SQLite operational/cache state (`state.db`), a key that tells when saved season qualities are out of date (`quality_stamps.key`; without it they are checked once more), logs, and temp files. Mount `/data` on local host storage (ext4, btrfs, xfs, zfs, APFS) rather than NFS/SMB so SQLite WAL shared-memory locking stays safe (DownStream automatically detects known network filesystems and falls back to `DELETE` journal mode with a warning). When taking raw filesystem backups of `/data`, stop the container first or use SQLite's online backup API (`sqlite3 /data/state.db ".backup /path/to/state.db"`) so `state.db`, `state.db-wal`, and `state.db-shm` stay consistent. To restore a `state.db` backup or roll back to a pre-SQLite image, first export the current job queue if needed (`python3 -c "from pathlib import Path; from downstream.web.jobs import JobStore; JobStore(Path('/data/jobs.json')).export_jobs_json(Path('/data/jobs.json'))"`), stop the container, move `state.db`, `state.db-wal`, `state.db-shm`, and `.jobs-migrated` aside, restore the snapshot (or rename `*.migrated` files back to `*.json`), and start the container. Built-in scheduled and offsite encrypted backups continue backing up `config.yaml` only. When upgrading from a legacy two-container install, mount your existing UI data directory (or copy its contents) at `/data` so existing settings, series, and scheduler history are preserved.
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

## Optional Independent Workers

By default DownStream runs all downloads through its single built-in `EmbeddedEngine`. When you want specific services to download on separate hosts (for example behind regional egress or dedicated IPs), you can attach optional independent Downloader workers (`downstream-dl serve`).

1. Run an independent `downstream-dl serve` instance with its own `/config` (cookies, CDMs, `serve.api_secret`) and **mount the same shared downloads storage** as the main DownStream container.
2. Add the worker in **Settings › Workers › Add Worker** (or under `settings.workers` in `config.yaml`) with its `name`, base `url`, `api_key` (`X-Secret-Key`), worker-local `downloads` mount path (if it differs from DownStream's `/downloads`), optional `max_concurrent` limit (`0` to `16`, `0` falls back to `downloads_at_once`), and `enabled` toggle. Use **Test** (`POST /api/workers/test`) to verify health, service catalogue, CDM readiness, and path mapping before saving.
3. Assign a service to a worker under **Settings › Service Routing** (`service_defaults.<SERVICE>.worker`). Unassigned services continue using the built-in engine.
4. Direct downloads executed on workers or the built-in engine stage outputs under `<downloads>/.downstream-staging/<run_id>` and atomically move completed files (including auxiliary sidecars and samples) into the target folder according to `existing_file_policy` (`replace`, `skip`, or `keep_both`), refusing collisions cleanly when no policy is set.
5. Worker `api_key` values are redacted in UI reads (`api_key_set: true`) and offsite/YAML backups, and preserved across partial edits as long as the worker URL is unchanged. Use `https://` for worker URLs whenever traffic crosses an untrusted network; plain `http://` is intended only for private LAN or internal Docker bridge networks. Editing a worker's address, key, or downloads path is rejected while it owns active downloads, while removing or unassigning a worker rolls new downloads back to the built-in engine immediately and lets already submitted in-flight attempts finish or cancel cleanly on their original worker.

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

Every push to `main` builds a `linux/amd64` image, runs layer/secret checks and a `--user 1026:100 --read-only` live smoke test, pushes `ghcr.io/threadalus/downstream:sha-<full-commit>`, and promotes that exact manifest digest (`--prefer-index=false`) to `:latest`, unless `:latest` is already at a newer commit. A release tag (semver `>= v1.0.0`) publishes its version the same way and leaves `:latest` alone.

For production NAS deployments, pin the exact immutable registry digest printed by CI (commit-SHA tags can move if a commit is rebuilt against an updated base image):

```yaml
image: ghcr.io/threadalus/downstream@sha256:<verified-digest>
```

## Rollback to Legacy Two-Container Stack

Because DownStream never modifies legacy `unshackle.yaml` or legacy per-user web configs in place and keeps engine config separate from UI state:

1. Stop the `downstream` container (`docker stop downstream`).
2. Restore the pre-cutover `/data` snapshot if you want to revert UI/scheduler state created after cutover.
3. Restore the backed-up legacy compose file (referencing the preserved local `unshackle-serve` image tag and the legacy UI image rollback tag).
4. Start the legacy stack (`docker compose up -d`) and verify `/api/health` and Sonarr connectivity.

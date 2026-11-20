# Source Inventory 2: `Artic0din/Unshacklarr`

- **Repository:** `https://github.com/Artic0din/Unshacklarr`
- **Pinned revision:** `1977316d9d742487a875fb760029169403df15b1` (`main`, clean checkout)
- **Role in consolidation:** Web UI, Sonarr automation, provider release-time scheduling, episode numbering corrections, quality ladders and upgrades, cookie/CDM/YAML management, notifications, and `/api/v1` automation API.

## 1. Module architecture (`unshacklarr/`)

| Module | Purpose |
| --- | --- |
| `web.py` (7,192 lines) | `aiohttp` web server, session/password/reverse-proxy auth, internal UI `/api/*` routes, public `/api/v1/*` routes, WebSocket terminal, SSE live runs, config validation & secret masking |
| `sync.py` | Sonarr API client (currently `/api/v3/*`), missing-episode sync, release-time burst scheduler, broadcast schedules, episode/season numbering reconciliation, part joining, quality ladders, audio/video upgrades, `add_track` audio injection, post-download webhook, Sonarr `DownloadedEpisodesScan` import |
| `backend.py` | Local vs remote `unshackle serve` client, multi-backend routing (`backends`), readiness checks, and request-rate backoff |
| `options.py` | Typed translation between Unshacklarr UI/config `--flag` dicts, `unshackle.yaml` `dl:` defaults, `unshackle serve` JSON params, and copyable `unshackle dl` command lines |
| `cookies.py` | Browser cookie file listing, upload, validation, and deletion |
| `cdm.py` | Local `.wvd`/`.prd` upload/delete/selection, remote CDM config, and `/api/cdm/devices/{test,reprovision}` proxy |
| `files.py` | Atomic config/data file I/O and library path browsing/verification |
| `offsite.py` | Encrypted local and remote (WebDAV / S3) backups and restore |
| `push.py` | VAPID Web Push browser notifications |
| `servicecheck.py` | Periodic and on-demand provider readiness checks |
| `i18n.py` + `static/i18n/` | Multi-language UI and notification strings (9 locales: `de`, `en`, `es`, `fr`, `it`, `ja`, `pt-BR`, `ru`, `zh-CN`) |
| `static/` + `static/js/` | Single-page PWA web UI (16 JS modules: Series, Schedule/Calendar, Activity/Runs/Live Logs, Upgrades, Languages, Inbox, Bulk actions, Cookies & CDM, CodeMirror YAML editor, xterm.js terminal, Setup wizard, What's New) |

## 2. Core user-facing capabilities

- **Multi-Sonarr management (`settings.sonarrs`):** Manage one primary plus additional Sonarr instances (e.g. 4K), with per-instance library folders, quality ladders, `download_only` mode, and serialised imports (one import at a time per Sonarr).
- **Series mapping & suggestions (`web.py`, `sync.py`):** Map each Sonarr series (by TVDB ID) to a primary service, optional fallback service, title/show URL, per-series options/service options, `since` cutoff date, and `file_name` override; TMDB/JustWatch watch-offer scraping suggests home services vs Channels/storefronts plus network catch-up hints.
- **Release-time & broadcast scheduling (`sync.py`):** Periodic sync (`sync_every_hours`), `auto_days` window, provider `release_time` + `release_day` (-14..+1) + `release_gap` burst polling (`burst_every_seconds` / `burst_minutes`), custom `broadcast` calendars (daily/weekly/evenings overrides), optional `release_learn`, and local `download_from`/`download_to` download windows.
- **Episode numbering & part handling (`sync.py`):** `season_map`, `season_offset` (+ `season_offset_from`), `episode_offset`, `episode_map` (including `.N` parts), `sonarr_order`, `join_parts` / `parts` waiting & concatenation, `episode_name` handling (`keep` / `always` / `joined`), separate programmes by title, and seasons listed as separate shows.
- **Quality ladders & upgrades (`sync.py`, `web.py`):** Named multi-step quality ladders (`codec`, `range` including DV+HDR10 hybrid, `min`/`max` height), per-series/service/global inheritance, scheduled & manual upgrade checks (`upgrade_recheck_days`, `upgrade_check_days`, `upgrade_max_age_years`, `upgrade_other_groups`), and language audio upgrades (`audio_accept`, `audio_prefer`, `upgrade_mode: redownload | add_track` with confirmation inbox).
- **Downloads & queue controls:** Concurrency cap per backend (`downloads_at_once`), disk-space floor (`min_free_gb`), interactive sign-in/pairing prompt relay (`/api/runs/{run_id}/input`, `/api/remote-logins/{login}/input`), leftovers inspection/manual import/delete, one-click redacted run diagnostics, and `after_download_url` JSON webhook.
- **Operations & administration:** First-run setup code & password auth, optional reverse-proxy header auth (`proxy_auth_header` / `proxy_auth_from`), scoped `/api/v1` API key (hashed at rest), Apprise + Web Push notifications + bell inbox, local/WebDAV/S3 encrypted backups, web YAML editor for `unshackle.yaml`, cookie & CDM managers, service readiness checks, spoiler-free mode, and embedded `xterm.js` terminal.

## 3. HTTP API inventory (`unshacklarr/web.py`, `docs/API.md`)

### Public stable automation API (`/api/v1/*`, `X-Api-Key` scoped strictly to `/api/v1/*`)

| Method & Path | Purpose |
| --- | --- |
| `GET /api/v1/status` | Version, Sonarr/Unshackle health, sync state, running/queued download counts, unread count |
| `POST /api/v1/sync` | Trigger missing-episode sync (`409` if already running) |
| `GET /api/v1/downloads` | List active/recent download runs |
| `POST /api/v1/downloads` | Queue episodes by `tvdbId` + `episodes` or `episodeIds` (max 100), with optional `sonarr`, `replace`, `retry`, `proxy`, `vcodec`, `quality`, `audio` overrides |
| `POST /api/v1/downloads/{run_id}/stop` | Stop an active download run |
| `POST /api/v1/downloads/{run_id}/answer` | Answer an interactive prompt (e.g. OTP/pairing code) for a run |
| `GET /api/v1/notifications` | Read inbox notifications |

### Internal web UI routes (`unshacklarr/web.py:7044-7152`, exact count: 97 internal `/api/*` routes + 2 root/health routes `/` & `/health`, alongside the 7 `/api/v1/*` routes = 106 total `app.add_routes` entries; session-cookie / reverse-proxy auth)

- **Health & auth (unauthenticated/setup):** `GET /health`, `GET /api/session`, `POST /api/login`, `POST /api/logout`, `POST /api/setup`, `POST /api/setup/found`, `POST /api/setup/backups`, `POST /api/setup/restore`, `POST /api/sonarr/test`, `POST /api/unshackle/test`.
- **State, series & discovery:** `GET /api/state`, `GET /api/status`, `GET /api/services/{tag}`, `GET /api/profiles/{service}`, `GET /api/suggest/{tmdb_id}`, `POST /api/series/search`, `GET /api/series/{series_id}`, `GET /api/series/{series_id}/episodes`, `GET /api/series/{tvdb}/release`, `POST /api/hidden`, `POST /api/probe`, `GET /api/probe/{tvdb}`, `GET /api/missing`, `GET /api/networks`, `GET /api/schedule`, `GET /api/calendar`, `GET /api/health`, `GET /api/stats`, `GET /api/busy`, `GET /api/changelog`, `POST /api/news/seen`.
- **Config, cookies, CDM & Unshackle control:** `PUT /api/config`, `GET /api/cookies`, `POST /api/cookies`, `POST /api/cookies/delete`, `GET /api/cdm`, `POST /api/cdm/{add|delete|choose|remote-save|remote-delete}`, `POST /api/cdm/test`, `POST /api/cdm/reprovision`, `POST /api/unshackle/config-file/{open|version|save}`, `POST /api/unshackle/restart`, `GET /api/unshackle/log`, `POST /api/unshackle/maintenance/{action}`, `POST /api/unshackle/cache/{tag}/clear`, `POST /api/unshackle/allow-proxies`, `POST/DELETE /api/unshackle/authentication/{service}[/input]`, `GET/POST /api/service-checks`.
- **Sync, jobs, runs, upgrades, languages & leftovers:** `POST /api/sync`, `POST /api/download`, `GET /api/runs`, `GET /api/runs/live` (SSE), `POST /api/runs/{run_id}/stop`, `DELETE /api/runs/{run_id}`, `GET /api/runs/{run_id}/diagnostic`, `POST /api/runs/{run_id}/input`, `POST /api/runs/clear`, `POST /api/remote-logins/{login}/input`, `POST /api/unshackle/jobs/{job_id}/cancel`, `POST /api/jobs/{batch}/stop`, `DELETE /api/jobs/{batch}`, `POST /api/jobs/{batch}/{pause|resume}`, `GET/POST /api/jobs/{batch}/options`, `POST /api/queue/{episode_id}/{remove|add}`, `GET /api/upgrades`, `GET /api/upgrades/groups`, `POST /api/upgrades/{check|stop}`, `GET /api/languages`, `POST /api/series/{tvdb}/language`, `POST /api/languages/{check|stop}`, `POST /api/languages/wait`, `POST /api/audio-upgrade/{episode_id}`, `GET /api/library/browse`, `GET /api/library/check`, `GET /api/leftovers`, `POST /api/leftovers/{import|delete}`, `GET /api/log`, `GET /api/terminal` (WebSocket).
- **Notifications, backups & account:** `GET /api/inbox`, `POST /api/inbox/{read|clear}`, `POST /api/notifications/test`, `GET /api/notifications/sent`, `GET /api/push/key`, `POST /api/push/{subscribe|unsubscribe|test}`, `POST /api/backup`, `POST /api/restore`, `POST /api/backups/download`, `POST /api/backup/offsite`, `POST /api/password`, `POST /api/logout-others`, `POST /api/language`, `POST /api/api-key/{new|delete}`.

## 4. Configuration surface (`unshacklarr/sync.py`, `web.py`)

Top-level sections in Unshacklarr `config.yaml`:

- `settings` (62 keys in `SETTINGS_DEFAULTS`, 12 env-overridable via `SETTINGS_FROM_ENV`, 5 masked as `SECRET_SETTINGS`: `sonarr_api_key`, `tmdb_api_key`, `unshackle_api_key`, `backup_remote_secret`, `backup_passphrase`, plus per-backend/per-Sonarr `api_key` and notification target credentials).
- `defaults` (global Unshackle CLI flag map), `service_defaults` (per-service `options`, `service_options`, `backend`, `ladder`).
- `series` (keyed by TVDB ID: `service`, `title`, `fallback`, `options`, `service_options`, `season_map`, `season_offset`, `season_offset_from`, `episode_offset`, `episode_map`, `sonarr_order`, `file_name`, `since`, `release_time`, `release_day`, `release_gap`, `broadcast`, `join_parts`, `parts`, `episode_name`, `ladder`, `download_only`, `audio_accept`, `audio_prefer`, `subs_accept`, `notifications`, `spoiler_free`, `sonarrs` per-instance overrides).
- `quality_ladders` (ordered steps of `codec`, `range`, `min`, `max`).
- `notifications` (`targets`, `success`, `warning`, `error`), `auth` (password hash, hashed API key, sessions — never returned to browser).

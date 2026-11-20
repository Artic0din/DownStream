# Source Inventory 1: `Artic0din/unshackle`

- **Repository:** `https://github.com/Artic0din/unshackle`
- **Pinned revision:** `fad202327ab137f3f8c637fe946369f9030bb5b1` (`dev`, clean checkout)
- **Role in consolidation:** Core download engine, DRM/CDM licensing, manifest parsing, decryption, subtitle/chapter/HDR processing, muxing, and HTTP `serve` API.

## 1. CLI commands (`unshackle/commands/`)

| Command | Source | Purpose |
| --- | --- | --- |
| `dl` | `unshackle/commands/dl.py` | Main title download, track selection, licensing, decryption, muxing, and post-scripts |
| `search` | `unshackle/commands/search.py` | Search a service catalogue and return `SearchResult` rows |
| `serve` | `unshackle/commands/serve.py` | Long-running HTTP API, SSE progress, remote-service session relay, and optional CDM server |
| `cfg` | `unshackle/commands/cfg.py` | Inspect and manage `unshackle.yaml` |
| `env` | `unshackle/commands/env.py` | Inspect resolved directories, binaries, and environment health |
| `import` | `unshackle/commands/import.py` | Import external service directories / git repositories |
| `kv` | `unshackle/commands/kv.py` | Inspect, migrate, and query key vaults |
| `wvd` / `prd` | `unshackle/commands/wvd.py`, `prd.py` | Create, inspect, and test Widevine (`.wvd`) and PlayReady (`.prd`) CDM files |
| `setup` | `unshackle/commands/setup.py` | Interactive initial setup wizard |
| `tunnel_test` | `unshackle/commands/tunnel_test.py` | Test remote-service tunnel connectivity |
| `util` | `unshackle/commands/util.py` | Auxiliary helper utilities |

## 2. Core engine capabilities (`unshackle/core/`)

- **Service plugin loader & repo sync:** `unshackle/core/services.py`, `service.py`, `service_repo.py`, `import_service.py` — loads service directories (including git repo specs such as `Artic0din/Molt`) with first-directory-wins tag resolution.
- **Manifest parsers:** `unshackle/core/manifests/` — DASH (`dash.py`), HLS (`hls.py`, `m3u8.py`), Smooth Streaming ISM (`ism.py`, `ism_init.py`), and manifest snapshots (`snapshot.py`).
- **DRM & decryption:** `unshackle/core/drm/` — Widevine (`widevine.py`), PlayReady (`playready.py`, `playready_errors.py`), HLS AES-128 ClearKey (`clearkey.py`), CENC ClearKey (`clearkey_cenc.py`), MonaLisa (`monalisa.py`), CBCS (`cbcs.py`), Blowfish stripe (`blowfish_stripe.py`), per-segment decryption (`segment_decrypt.py`), decrypter dispatch (`decrypters.py`: `shaka-packager`, `mp4decrypt`), and post-decrypt verification (`verify.py`).
- **CDM management:** `unshackle/core/cdm/` — local `.wvd`/`.prd`/MonaLisa loaders (`loader.py`, `detect.py`), custom remote CDM (`custom_remote_cdm.py`), DecryptLabs remote CDM (`decrypt_labs_remote_cdm.py`), unprobed remote CDM (`unprobed_remote_cdm.py`), and client relay (`client_relay.py`).
- **Key vaults:** `unshackle/vaults/` — `SQLite.py`, `MySQL.py`, `HTTP.py`, `API.py`, coordinated by `core/vaults.py` with multi-vault read/write and `vault_timeout`.
- **Downloader & resume:** `unshackle/core/downloaders/requests.py`, `core/tracks/resume.py` — concurrent per-track segment worker pools, adaptive workers (`--adaptive-workers`), multi-process segment batches (`--download-processes`), and resumable segment caches (`continue_downloads`, excluding AES-128/ClearKey in-place merges).
- **Track processing & muxing:** `unshackle/core/tracks/` — video (`video.py`), audio (`audio.py`), subtitles (`subtitle.py`, `subtitle_convert.py`), chapters (`chapter.py`, `chapters.py`), attachments (`attachment.py`), Dolby Vision fixup (`dv_fixup.py`), DV+HDR10 hybrid generation (`hybrid.py`), HDR10+ probing (`hdr10plus_probe`).
- **Metadata & naming:** `unshackle/core/titles/` (`movie.py`, `episode.py`, `music.py`, `title.py`), `core/providers/`, `core/export_name.py`, `core/title_cacher.py` — TMDB/TVDB/OMDb/AniList/SIMKL enrichment, TVDB episode ordering, scene/Plex filename and folder templates, conditional `tag_rules`, `codec_names`, `language_tags`, and `post_scripts`.
- **Proxies:** `unshackle/core/proxies/` — 11 providers (`basic`, `gluetun`, `nordvpn`, `proton`, `surfsharkvpn`, `windscribevpn`, `expressvpn`, `controld`, `hola`, `asn`, base `proxy`).
- **Authentication & interactive prompts:** `unshackle/core/authentication.py`, `approval.py`, `credential.py`, `api/input_bridge.py` — structured auth state observations, cookie/credential/pairing flows, and remote prompt relay.
- **Remote services & tunnel:** `unshackle/core/remote_service.py`, `tunnel.py` — remote server execution of service adapters over authenticated HTTP/tunnel sessions.

## 3. HTTP `serve` API (`unshackle/core/api/routes.py`)

Authentication: API-key middleware gates `/api/*` routes (including `/api/health` in unshackle 6 unless `--no-key` is passed). Swagger UI is mounted at `/api/docs/`.

### Core API routes (`ROUTES` — 42 routes)

| Group | Method & Path | Purpose |
| --- | --- | --- |
| Health & discovery | `GET /api/health`, `GET /api/services`, `GET /api/profiles`, `GET /api/config`, `GET /api/env/check` | Server health, loaded service metadata + `cli_params`, profiles, sanitized server config, binary/env checks |
| Search & listing | `POST /api/search`, `POST /api/list-titles`, `POST /api/list-tracks` | Catalogue search, title enumeration, track listing |
| Downloads & jobs | `POST /api/download`, `GET /api/download/jobs`, `GET /api/download/jobs/{job_id}`, `GET /api/download/jobs/{job_id}/events` (SSE), `DELETE /api/download/jobs/{job_id}`, `POST /api/download/jobs/{job_id}/retry`, `POST /api/download/jobs/{job_id}/priority`, `POST /api/download/jobs/{job_id}/input`, `POST /api/download/jobs/clear-finished` | Job submission, live SSE progress, cancel, retry, reprioritise, interactive prompt reply, cleanup |
| History | `GET /api/history`, `DELETE /api/history/{job_id}` | Completed/failed job history and deletion |
| Maintenance | `POST /api/maintenance/clear-cache`, `POST /api/maintenance/clear-temp`, `POST /api/maintenance/refresh-services` | Cache/temp clearing and service directory refresh |
| CDM devices | `GET /api/cdm/devices`, `POST /api/cdm/devices/test`, `POST /api/cdm/devices/reprovision` | Inspect, test, and reprovision local CDM devices |
| Remote logins | `GET /api/remote/logins`, `POST /api/remote/logins/{login_id}/input` | List pending remote auth prompts and submit user input |
| Remote sessions & tunnel | `POST /api/session/create`, `GET /api/session/{session_id}`, `DELETE /api/session/{session_id}`, `GET /api/session/{session_id}/titles`, `POST /api/session/{session_id}/tracks`, `POST /api/session/{session_id}/segments`, `POST /api/session/{session_id}/segment_filter`, `POST /api/session/{session_id}/samples`, `POST /api/session/{session_id}/license`, `POST /api/session/{session_id}/keys/bad`, `GET /api/session/{session_id}/logs`, `GET /api/session/{session_id}/prompt`, `POST /api/session/{session_id}/prompt`, `GET <TUNNEL_ROUTE>`, `GET <TUNNEL_CHECK_ROUTE>` | Remote-service execution protocol (15 routes) |

### Dashboard routes (`DASHBOARD_ROUTES` — 12 routes, optional `--dashboard`)

- `GET /api/dashboard/status`, `POST /api/dashboard/drain`, `DELETE /api/dashboard/drain`, `GET /api/dashboard/sessions`, `GET /api/dashboard/jobs`, `GET /api/dashboard/logs`, `GET /api/dashboard/cdm-logs`, `GET /api/dashboard/keys`, `GET /api/dashboard/services`, `GET /api/dashboard/health`, `GET /api/dashboard/sessions/{session_id}/logs`, `GET /api/dashboard/events` (SSE).

## 4. Configuration surface (`unshackle/core/config.py`)

62 top-level keys read in `Config.__init__`:

- **Paths & filenames:** `directories` (`services`, `downloads`, `temp`, `cache`, `cookies`, `logs`, `exports`, `wvds`, `prds`, `dcsl`, `fonts`, `data`, `user_configs`), `filenames` (`log`, `debug_log`, `config`, `root_config`, `chapters`, `subtitle`).
- **DRM & vaults:** `cdm`, `remote_cdm`, `key_vaults`, `vault_timeout`, `decryption`, `decrypt_segments`, `merge_segments`, `decrypt_labs_api_key`.
- **Media, naming & metadata:** `output_template`, `tag`, `tag_group_name`, `tag_imdb_tmdb`, `tag_rules`, `codec_names`, `language_tags`, `dual_multi_mode`, `generate_dv_mode`, `hdr10plus_probe`, `scene_naming`, `unicode_filenames`, `chapter_fallback_name`, `audio`, `subtitle`, `muxing`, `dl`, `continue_downloads`, `post_scripts`, `metadata_providers`, `disable_metadata`, `omdb_api_key`, `tmdb_api_key`, `tvdb_api_key`, `tvdb_pin`, `tvdb_order`, `anilist_title_language`, `simkl_client_id`.
- **Network, proxies & services:** `headers`, `network`, `curl_impersonate`, `proxy_providers`, `ipinfo_api_key`, `services`, `services_repo_force`, `remote_services`, `firefox_cookies`, `credentials`.
- **Server, cache & diagnostics:** `serve`, `title_cache_enabled`, `title_cache_time`, `title_cache_max_retention`, `debug`, `debug_keys`, `debug_requests`, `redact_paths`, `update_checks`, `update_check_interval`, `downloader` (deprecated; only `requests`), `theme`, `wide_output`, `set_terminal_bg`.

# DownStream Seven-Source Feature, API, and Configuration Inventory

> **AUDIT GATE SATISFIED ([`#3`](https://github.com/Artic0din/DownStream/issues/3)) — 2026-11-20:**
> Ryan marked all **103/103** rows (`82 keep`, `6 later`, `15 drop`; 5 overrides from recommendations: `ADPT-19`, `DRM-06`, `PIPE-10`, `AUTO-11`, and `CFG-22` moved from `later` to `drop`).
> Later issues [`#4–#20`](https://github.com/Artic0din/DownStream/issues) have been reconciled against these decisions, and three adapter batches ([`#23`](https://github.com/Artic0din/DownStream/issues/23), [`#24`](https://github.com/Artic0din/DownStream/issues/24), [`#25`](https://github.com/Artic0din/DownStream/issues/25)) are filed and dependency-linked between [`#12`](https://github.com/Artic0din/DownStream/issues/12) (adapter hot reload) and [`#20`](https://github.com/Artic0din/DownStream/issues/20) (cutover).
> Phases 3–4 ([`#4`](https://github.com/Artic0din/DownStream/issues/4) Pure Python 3.13 ADR-001 and [`#5`](https://github.com/Artic0din/DownStream/issues/5) Docker spine & API) are complete; Phase 5 ([`#6`](https://github.com/Artic0din/DownStream/issues/6)) is next.

## 1. Pinned source identities

Every finding in this document traces to one of the seven pinned sources below.
Detailed per-source inventories live under `docs/audit/`.

| # | Source | Pinned identity | Per-source inventory | Scope / blocker notes |
| --- | --- | --- | --- | --- |
| 1 | `Artic0din/unshackle` | `dev` @ `fad202327ab137f3f8c637fe946369f9030bb5b1` | [`docs/audit/unshackle.md`](audit/unshackle.md) | Complete clean checkout |
| 2 | `Artic0din/Unshacklarr` | `main` @ `1977316d9d742487a875fb760029169403df15b1` | [`docs/audit/unshacklarr.md`](audit/unshacklarr.md) | Complete clean checkout |
| 3 | `Artic0din/Molt` | `main` @ `1ea11d653650e0713bf8e1ab0ea5d88b5abf14b0` | [`docs/audit/molt.md`](audit/molt.md) | Complete clean checkout (14 AU/global adapters) |
| 4 | `Artic0din/unidl` | `main` @ `9c88ac4ec5add3e8f951bd16b516170890421fbf` | [`docs/audit/unidl.md`](audit/unidl.md) | Complete clean checkout (24 real services + `example`, no HTTP API) |
| 5 | Local DRMLAB `vinetrimmer` | `DRMLAB v3.1.8-2.WV` (13 files, tree SHA-256 `d9824761c54dad3ff02930b683740db8e16da45241739eb403d6a35866a8e186`) | [`docs/audit/drmlab-vinetrimmer.md`](audit/drmlab-vinetrimmer.md) | **Partial artifact (explicit boundary):** contains 4 service modules (`amazon.py`, `disneyplus.py`, `paramountplus.py`, `stan.py`), `amazon.yml`, 5 `.bat` wrappers, `pyproject.toml`, and usage notes; `vinetrimmer` core and bundled `scripts/` are absent and not assumed |
| 6 | Live Sonarr | `5.0.0.2997` (`lscr.io/linuxserver/sonarr:develop` `5.0.0.2997-ls210`, `GET /api` → `current: v5, deprecated: ["v3"]`); OpenAPI `Sonarr/Sonarr@51a2412af235197ce15d7d4a17c053a8e2c26609` `src/Sonarr.Api.V5/openapi.json` (Git blob SHA `8762f561c80472ff3120074dba466c06b6ac2f28`) | [`docs/audit/sonarr.md`](audit/sonarr.md) | Read-only live verification; write/import and live tag-routing behaviour deferred to Phases 14–18 |
| 7 | Live Radarr | `7.0.3.10918` (`lscr.io/linuxserver/radarr:develop` `7.0.3.10918-ls278`, `GET /api` → `current: v3, deprecated: []`); OpenAPI `Radarr/Radarr@c482b3262e2aeedbd11d5491310060193ecd8967` `src/Radarr.Api.V3/openapi.json` (Git blob SHA `9b67712f3c1ade355625186583c4944e5f0c856f`) | [`docs/audit/radarr.md`](audit/radarr.md) | Read-only live verification; write/import and live tag-routing behaviour deferred to Phases 17–18 |

---

## 2. Merged feature inventory (grouped by capability)

Each row carries a recommendation (`keep`, `drop`, or `later`) and Ryan's final decision recorded on 2026-11-20 (`82 keep`, `6 later`, `15 drop`, zero unmarked).

### 2.1 Core container, configuration, and secret management

| ID | Feature | Source reference | Recommended | Rationale | Ryan decision |
| --- | --- | --- | --- | --- | --- |
| `CORE-01` | Single private Docker image with `PUID`/`PGID` privilege drop and multi-arch (`amd64`/`arm64`) media tools (`ffmpeg`, `mkvtoolnix`, `shaka-packager` 2.6.1, Bento4 `mp4decrypt`, `dovi_tool`, `hdr10plus_tool`) | `unshackle/core/binaries.py`, `Unshacklarr/Dockerfile`, local draft `README.md` | `keep` | Agreed target deployment (`#5`) | `keep` |
| `CORE-02` | GUI-first file-backed configuration with atomic writes, typed validation, and schema export | `Unshacklarr/unshacklarr/web.py:checked_config`, `unshackle/core/config.py`, `unidl/core/config.py` | `keep` | Agreed core boundary (`#6`, `#13`) | `keep` |
| `CORE-03` | Authenticated secret-write endpoints & UI uploads (credentials, cookies, `.wvd`/`.prd` CDMs, API keys); normal `/api/v1/config` reads expose references/metadata only | `Unshacklarr/unshacklarr/web.py:public_config`, `cookies.py`, `cdm.py` | `keep` | Required security boundary (`#7`) | `keep` |
| `CORE-04` | Private `0600` atomic session-file locking outside repository paths and shared HTTP retry-log query redaction | `Molt/session_files.py`, `Molt/retry_log_filter.py`, `unshackle/core/utils/redact.py` | `keep` | Prevents token leaks and concurrent pairing races across all adapters | `keep` |
| `CORE-05` | Multi-backend remote `unshackle serve` orchestration (`backends`, remote-service session relay `/api/session/*`, `/api/tunnel`) | `unshackle/core/remote_service.py`, `unshackle/core/tunnel.py`, `Unshacklarr/unshacklarr/backend.py` | `drop` | Consolidating into one app removes split `Unshacklarr ↔ unshackle serve` plumbing | `drop` |
| `CORE-06` | Raw CodeMirror `unshackle.yaml` text editor & embedded `xterm.js` web terminal | `Unshacklarr/unshacklarr/static/js/yaml-editor.js`, `web.py:terminal` | `drop` | Replaced by schema-driven GUI configuration (`#6`, `#13`); raw shell access increases attack surface | `drop` |
| `CORE-07` | Encrypted local and remote (WebDAV / S3) configuration backup & restore | `Unshacklarr/unshacklarr/offsite.py`, `web.py:backup` | `later` | Useful operational safety, not needed for initial cutover if `/config` volume is backed up on NAS | `later` |
| `CORE-08` | Reverse-proxy header authentication (`proxy_auth_header` + trusted CIDR `proxy_auth_from`) alongside built-in password & first-run setup | `Unshacklarr/unshacklarr/web.py` | `keep` | Essential for self-hosted NAS access behind Authelia/Traefik/reverse proxy | `keep` |
| `CORE-09` | Scoped public API keys (hashed at rest): general `/api/v1/*` automation key separate from `*arr`-only query-parameter key | `Unshacklarr/docs/API.md`, `web.py` | `keep` | Preserves automation integrations while confining query-string keys to Newznab/SABnzbd routes | `keep` |
| `CORE-10` | Firefox automatic browser cookie scraping (`firefox_cookies`) | `unshackle/core/config.py` | `drop` | Headless Docker container has no local Firefox profile; cookie uploads live in `#7` | `drop` |
| `CORE-11` | Multi-language UI i18n (9 Unshacklarr locales / 11 unidl locales) | `Unshacklarr/unshacklarr/i18n.py`, `unidl/locales/` | `drop` | Single private Australian user (English); avoids maintaining 9+ translation bundles | `drop` |
| `CORE-12` | Interactive TUI (48 Textual screens) and Windows `.bat` launchers | `unidl/tui/`, `DRMLAB v3.1.8-2.WV/download.*.bat` | `drop` | Replaced by web UI and public HTTP API in Linux Docker | `drop` |

### 2.2 Service adapter platform and catalogues

| ID | Feature | Source reference | Recommended | Rationale | Ryan decision |
| --- | --- | --- | --- | --- | --- |
| `ADPT-01` | External importable adapter directory loading (`directories.services`) with first-directory-wins override | `unshackle/core/services.py`, `service_repo.py` | `keep` | Agreed boundary (`#8`) | `keep` |
| `ADPT-02` | Adapter hot-reload for edited modules picked up on the next job without restarting the container | `unshackle/core/api/handlers.py:refresh_services_handler`, `unidl/core/devreload.py` | `keep` | Agreed boundary (`#12`) | `keep` |
| `ADPT-03` | Interactive device-pairing and OTP prompt relay (API + UI inbox/banner, no-user search/list guard) | `unshackle/core/approval.py`, `api/input_bridge.py`, `Unshacklarr/unshacklarr/web.py:answer_run` | `keep` | Required by 12 of 14 Molt adapters (`AUBC`, `AMZN`, `BINGE`, `DSNP`, `HAYU`, `HMAX`, `NINE`, `PMTP`, `SBS`, `SEVEN`, `STAN`, `TEN`) | `keep` |
| `ADPT-04` | Provider readiness health checks (on-demand and periodic) | `Unshacklarr/unshacklarr/servicecheck.py`, `unidl/core/readiness.py` | `keep` | Surfaces expired sessions/cookies before scheduled grabs fail | `keep` |
| `ADPT-05` | Molt adapter: `AUBC` (ABC iview — AU public catalogue, DRM-free HLS `AES-128` segment encryption, WebVTT captions) | `Molt/AUBC/__init__.py` | `keep` | Recommended **first adapter** (`#8`, no CDM required) | `keep` |
| `ADPT-06` | Molt adapter: `TEN` (10 Play — AU TV pairing, Google DAI HLS, ad filtering, no CDM) | `Molt/TEN/__init__.py` | `keep` | Active AU FTA service | `keep` |
| `ADPT-07` | Molt adapter: `NINE` (9Now — AU TV pairing, Brightcove, optional WV/PR DRM, Melbourne air dates) | `Molt/NINE/__init__.py` | `keep` | Active AU FTA service | `keep` |
| `ADPT-08` | Molt adapter: `SEVEN` (7plus — AU TV pairing + cookies, Widevine) | `Molt/SEVEN/__init__.py` | `keep` | Active AU FTA service | `keep` |
| `ADPT-09` | Molt adapter: `SBS` (SBS On Demand — AU TV pairing, KeyOS WV/PR + Google DAI ad stripping) | `Molt/SBS/__init__.py` | `keep` | Active AU FTA service | `keep` |
| `ADPT-10` | Molt adapter: `STAN` (Stan — AU TV pairing/cookies, CDM-selected WV/PR) | `Molt/STAN/__init__.py` | `keep` | Active AU SVOD service | `keep` |
| `ADPT-11` | Molt adapter: `BINGE` (Binge — AU TV pairing, playback lease heartbeat, Widevine) | `Molt/BINGE/__init__.py` | `keep` | Active AU SVOD service | `keep` |
| `ADPT-12` | Molt adapter: `HAYU` (Hayu — pairing/cookies, Widevine, 720p fallback) | `Molt/HAYU/__init__.py` | `keep` | Active AU SVOD service | `keep` |
| `ADPT-13` | Molt adapter: `AMZN` (Amazon Prime Video AU Far East stack — pairing/cookies, WV/PR) | `Molt/AMZN/__init__.py` | `keep` | Active SVOD service | `keep` |
| `ADPT-14` | Molt adapter: `ATVP` (Apple TV+ — cookies, PlayReady) | `Molt/ATVP/__init__.py` | `keep` | Active SVOD service | `keep` |
| `ADPT-15` | Molt adapter: `DSNP` (Disney+ — pairing/bootstrap/creds, proactive 4h refresh, WV/PR) | `Molt/DSNP/__init__.py` | `keep` | Active SVOD service | `keep` |
| `ADPT-16` | Molt adapter: `HMAX` (HBO Max — pairing/cookies, WV/PR, >100-ep pagination, `/mini-series/`) | `Molt/HMAX/__init__.py` | `keep` | Active SVOD service | `keep` |
| `ADPT-17` | Molt adapter: `NF` (Netflix — cookies/creds, Android MSL, Widevine, skip chapters) | `Molt/NF/__init__.py` | `keep` | Active SVOD service | `keep` |
| `ADPT-18` | Molt adapter: `PMTP` (Paramount+ INTL — pairing/cookies, Irdeto, WV/PR) | `Molt/PMTP/__init__.py` | `keep` | Active SVOD service | `keep` |
| `ADPT-19` | DRMLAB Disney+ extras (`--extras`), IMAX Enhanced (`--imax`), and remastered aspect ratio (`--remastered-ar`) | `DRMLAB v3.1.8-2.WV/vinetrimmer/services/disneyplus.py` | `later` | Valuable enhancement for `DSNP`, not required for parity cutover | `drop` (override) |
| `ADPT-20` | DRMLAB Amazon multi-CDN / CBR vs CVBR / `playbackEnvelope` tuning (`--bitrate`, `--cdn`, `--amanifest`) | `DRMLAB v3.1.8-2.WV/vinetrimmer/services/amazon.py`, `amazon.yml` | `later` | Reference if Molt's AU `AMZN` path hits quality/CDN limits | `later` |
| `ADPT-21` | `unidl` non-Molt services (21 EU/UK/CA/SG/US free-to-air & indie services: `bbciplayer`, `cbcgem`, `channel4`, `channel5`, `cw`, `dafilms`, `eternalfamily`, `fawesometv`, `filmrise`, `francetv`, `goplay`, `itv`, `justwatchtv`, `kviff`, `mewatch`, `nrk`, `orf`, `soundcloud`, `tf1`, `u`, `vrtmax`) | `unidl/src/unidl/services/*` | `drop` | Mostly non-AU regions and uses incompatible `FlowContext` contract; individual services can be ported as adapters later if needed | `drop` |
| `ADPT-22` | QR code rendering for device pairing URLs | `unidl/core/qr.py` | `later` | Nice UX polish in the web UI for TV pairing codes | `later` |

### 2.3 DRM, CDM, key vaults, and decryption

| ID | Feature | Source reference | Recommended | Rationale | Ryan decision |
| --- | --- | --- | --- | --- | --- |
| `DRM-01` | Local Widevine (`.wvd`) and PlayReady (`.prd`) CDM loading, inspection, testing, and reprovisioning | `unshackle/core/cdm/loader.py`, `api/cdm_devices.py`, `DRMLAB How.to.use.txt` | `keep` | Required by 12 of 14 Molt adapters (`#9`) | `keep` |
| `DRM-02` | Remote CDM clients (custom remote CDM, DecryptLabs remote CDM) | `unshackle/core/cdm/custom_remote_cdm.py`, `decrypt_labs_remote_cdm.py`, `Unshacklarr/unshacklarr/cdm.py` | `keep` | Preserves existing remote CDM configurations in `unshackle.yaml` and Unshacklarr | `keep` |
| `DRM-03` | Standard HLS `METHOD=AES-128` segment decryption (HTTPS 16-byte AES-128-CBC key URI) and W3C EME / DASH-CENC ClearKey decryption | `unshackle/core/drm/clearkey.py`, `clearkey_cenc.py`, `manifests/hls.py:728-733` | `keep` | HLS `METHOD=AES-128` is required for live `AUBC` streams (verified on 2026-11-20) with zero CDM | `keep` |
| `DRM-04` | Widevine & PlayReady licence acquisition and `shaka-packager` / `mp4decrypt` decryption + decryption verification | `unshackle/core/drm/widevine.py`, `playready.py`, `decrypters.py`, `verify.py` | `keep` | Core DRM pipeline (`#9`) | `keep` |
| `DRM-05` | Multi-vault Content Encryption Key caching (`SQLite` local vault + `HTTP`/`API`/`MySQL` remote vaults) | `unshackle/vaults/*`, `core/vaults.py` | `keep` | Avoids redundant licence requests; keep SQLite local vault required, external HTTP/API/MySQL optional | `keep` |
| `DRM-06` | MonaLisa DRM, CBCS custom decrypter, and Blowfish stripe decryption | `unshackle/core/drm/monalisa.py`, `cbcs.py`, `blowfish_stripe.py`, `unidl/core/monalisa.py` | `later` | No current Molt adapter requires MonaLisa or Blowfish; defer unless a new adapter needs it | `drop` (override) |
| `DRM-07` | WebM decryption (`webm_decrypt.py`) | `unidl/downloader/webm_decrypt.py` | `drop` | No current Molt adapter delivers encrypted WebM | `drop` |

### 2.4 Manifest parsing, downloading, media processing, and naming

| ID | Feature | Source reference | Recommended | Rationale | Ryan decision |
| --- | --- | --- | --- | --- | --- |
| `PIPE-01` | DASH (`.mpd`) and HLS (`.m3u8`) manifest parsing & track discovery | `unshackle/core/manifests/dash.py`, `hls.py`, `m3u8.py` | `keep` | Used by all 14 Molt adapters (`#8`, `#10`) | `keep` |
| `PIPE-02` | Smooth Streaming (ISM) manifest parsing | `unshackle/core/manifests/ism.py`, `ism_init.py`, `unidl/downloader/parsers/ism.py` | `later` | No current Molt adapter requires ISM; keep only if a target service uses it | `later` |
| `PIPE-03` | Concurrent per-track segment downloader with adaptive workers & retries | `unshackle/core/downloaders/requests.py` | `keep` | Core download performance (`#8`, `#10`) | `keep` |
| `PIPE-04` | Durable restart-safe segment & track-stage resume checkpoints | `unshackle/core/tracks/resume.py`, `unidl/downloader/track_resume.py` | `keep` | Prevents losing long 4K downloads across container restarts (`unidl`'s durable checkpoint model improves on `unshackle`) | `keep` |
| `PIPE-05` | Subtitle extraction, conversion (WebVTT/TTML/SRT/ASS), forced-sub handling, and cue fixing | `unshackle/core/tracks/subtitle.py`, `subtitle_convert.py`, `unidl/downloader/subtitles.py` | `keep` | Core media pipeline (`#10`) | `keep` |
| `PIPE-06` | Chapter extraction & embedding (including Netflix/Disney+ Intro/Recap/Credits markers) | `unshackle/core/tracks/chapters.py`, `Molt/NF`, `Molt/DSNP` | `keep` | Core media pipeline (`#10`) | `keep` |
| `PIPE-07` | Dolby Vision fixup, DV+HDR10 hybrid generation (`dovi_tool`), and HDR10+ probing (`hdr10plus_tool`) | `unshackle/core/tracks/dv_fixup.py`, `hybrid.py` | `keep` | Used by Unshacklarr hybrid quality ladders (`#10`) | `keep` |
| `PIPE-08` | MKV/MP4 muxing with deterministic naming templates, conditional `tag_rules`, `codec_names`, `language_tags`, and metadata tagging | `unshackle/core/export_name.py`, `core/config.py`, `core/providers/` | `keep` | Core output contract for Sonarr/Radarr imports (`#10`) | `keep` |
| `PIPE-09` | Proxy provider integration (HTTP/SOCKS/Gluetun + VPN providers: NordVPN, Proton, Surfshark, Windscribe, ExpressVPN, ControlD, Hola, ASN) | `unshackle/core/proxies/*` | `keep` | Keep basic HTTP/SOCKS + Gluetun + per-service/per-job proxy override; review individual VPN API plugins (`later` for unused VPN brands) | `keep` |
| `PIPE-10` | Live stream recording with duration caps and real-time merge/pipe muxing | `unidl/downloader/live.py`, `live_rules.py`, `ism_live.py`, `webm_live.py` | `later` | Unique `unidl` capability; file between `#12` and `#20` only if Ryan marks `keep` | `drop` (override) |
| `PIPE-11` | SABR / UMP stream parsing | `unidl/downloader/sabr_ump.py`, `parsers/sabr_ump.py` | `drop` | No Molt adapter uses SABR/UMP | `drop` |
| `PIPE-12` | Music/audio-only transcoding (MP3 / FLAC / ALAC + ID3 + lyrics) | `unshackle/core/music/`, `unidl/downloader/audio.py`, `core/lyrics.py` | `drop` | DownStream targets TV (Sonarr) and Movies (Radarr), not Lidarr/music libraries | `drop` |
| `PIPE-13` | Post-download shell `post_scripts` & `after_download_url` JSON webhook | `unshackle/core/config.py`, `Unshacklarr/unshacklarr/sync.py` | `later` | Webhook (`after_download_url`) is lightweight; arbitrary shell scripts add container risk | `later` |

### 2.5 Queue, scheduling, quality ladders, and manual browse UI

| ID | Feature | Source reference | Recommended | Rationale | Ryan decision |
| --- | --- | --- | --- | --- | --- |
| `AUTO-01` | Persistent deduplicated job queue with single import owner, concurrency limits, priority, pause/resume, cancel, retry, and disk-space floor (`min_free_gb`) | `unshackle/core/api/download_manager.py`, `Unshacklarr/unshacklarr/sync.py`, `web.py` | `keep` | Core concurrency & anti-duplication spine (`#11`) | `keep` |
| `AUTO-02` | Scheduled missing-episode sync at provider release time (`release_time`, `release_day`, `release_gap`, burst polling, custom `broadcast` calendars, `download_from`/`download_to` window, `release_learn`) | `Unshacklarr/unshacklarr/sync.py` | `keep` | Agreed grab model 1 (`#15`); scheduler defaults to off until cutover (`#20`) | `keep` |
| `AUTO-03` | Scheduled missing-movie sync & import for Radarr | Target parity (`#17`, extending `Unshacklarr/unshacklarr/sync.py` model to Radarr) | `keep` | Agreed both grab models for Radarr as well as Sonarr (`#17`) | `keep` |
| `AUTO-04` | Episode numbering corrections (`season_map`, `season_offset`, `season_offset_from`, `episode_offset`, `episode_map`, `sonarr_order`, `join_parts`, `parts`, `episode_name`, separate-programme & separate-season handling) | `Unshacklarr/unshacklarr/sync.py` | `keep` | Critical for AU/international streaming mismatches against TVDB (`#16`) | `keep` |
| `AUTO-05` | Multi-step quality ladders (`codec`, `range`, `min`/`max` height, DV+HDR10 hybrid) with global → service → series inheritance & fallback service | `Unshacklarr/unshacklarr/sync.py`, `web.py` | `keep` | Core quality selection for scheduled & manual downloads | `keep` |
| `AUTO-06` | Automatic & manual quality/language upgrades (`upgrade_check_days`, `upgrade_recheck_days`, `upgrade_other_groups`, `audio_accept`/`audio_prefer`, `redownload` vs `add_track` audio injection) | `Unshacklarr/unshacklarr/sync.py`, `web.py` | `keep` | High-value Unshacklarr feature; verify whether `add_track` in-place audio remux is needed before cutover or `later` | `keep` |
| `AUTO-07` | Manual service browse, search, pasted-URL download, and live SSE job progress in the single DownStream web UI | `Unshacklarr/unshacklarr/static/`, local draft `ui/server.py`, `unshackle/core/api/routes.py` | `keep` | Unifies Unshacklarr's library UI and manual service search into one UI (`#13`) | `keep` |
| `AUTO-08` | TMDB / JustWatch watch-offer service suggestion (home vs Channel/storefront + AU network catch-up mapping) | `Unshacklarr/unshacklarr/web.py:suggest`, `unidl/core/justwatch.py` | `keep` | Makes mapping Sonarr/Radarr titles to Molt services fast and accurate | `keep` |
| `AUTO-09` | Notifications (Apprise URLs, bell inbox, per-series notification level, late-episode warnings) and redacted one-click run diagnostics | `Unshacklarr/unshacklarr/sync.py`, `web.py:run_diagnostic` | `keep` | Essential for headless operation and failure triage | `keep` |
| `AUTO-10` | Browser Web Push (VAPID) notifications & PWA service worker | `Unshacklarr/unshacklarr/push.py`, `static/sw.js` | `later` | Apprise + inbox cover notifications; Web Push can follow post-cutover | `later` |
| `AUTO-11` | Spoiler-free blurred episode titles toggle | `Unshacklarr/unshacklarr/sync.py:spoiler_free` | `later` | Minor UI preference | `drop` (override) |
| `AUTO-12` | Leftovers inspection, manual import trigger, and cleanup (`leftovers_days`) | `Unshacklarr/unshacklarr/web.py:list_leftovers` | `keep` | Recovery path when `*arr` declines an automatic import | `keep` |

### 2.6 Sonarr and Radarr integrations (direct client + indexer / download-client)

| ID | Feature | Source reference | Recommended | Rationale | Ryan decision |
| --- | --- | --- | --- | --- | --- |
| `ARR-01` | Sonarr `/api/v5` client (multi-instance support, library sync, missing/calendar, serialised `DownloadedEpisodesScan` import, verified file ID change) | Live Sonarr `5.0.0.2997`, `Sonarr/Sonarr@51a2412af235`, `Unshacklarr/unshacklarr/sync.py` | `keep` | Moves off deprecated `/api/v3` onto verified live `/api/v5` (`#14`, `#15`) | `keep` |
| `ARR-02` | Radarr `/api/v3` client (multi-instance support, library sync, missing movies, `DownloadedMoviesScan` import, verified file ID change) | Live Radarr `7.0.3.10918`, `Radarr/Radarr@c482b3262e2a` | `keep` | Required movie automation parity (`#17`) | `keep` |
| `ARR-03` | Newznab indexer endpoint (`t=caps`, `t=tvsearch`, `t=movie`, `t=search`, `t=get`) serving release descriptions & stub NZBs without creating jobs | Live Sonarr v5 & Radarr v3 `indexer/schema` (`Newznab`) | `keep` | Agreed grab model 2 (`#18`) | `keep` |
| `ARR-04` | SABnzbd-compatible download-client endpoint (`mode=version`, `get_config`, `addfile`, `addurl`, `queue`, `history`, `delete`) creating jobs on grab and reporting completion/paths | Live Sonarr v5 & Radarr v3 `downloadclient/schema` (`Sabnzbd`) | `keep` | Agreed grab model 2 (`#19`) | `keep` |
| `ARR-05` | Pre-cutover test-only isolation (verified tag restriction on DownStream's indexer & download client, or dedicated test `*arr` instances) | Live Sonarr v5 & Radarr v3 `Newznab` (`tags`, `downloadClientId`) & `Sabnzbd` (`tags`) schemas | `keep` | Prevents duplicate grabs against live libraries prior to cutover (`#18`, `#19`, `#20`) | `keep` |
| `ARR-06` | Complete state migration from live Unshacklarr + unshackle + Molt (all series settings including `since`, schedules, numbering, options, cookies, CDMs, key vaults) + explicit cutover/rollback | `Unshacklarr/unshacklarr/sync.py`, `Molt/session_files.py`, `unshackle/core/config.py` | `keep` | Required safe transition (`#20`) | `keep` |

---

## 3. Existing API inventory and consolidation plan

| Legacy API surface | Route count | Auth model | Consolidation target in DownStream |
| --- | ---: | --- | --- |
| `unshackle serve` (`/api/*`) | 42 routes | Single API key on all `/api/*` (incl. `/api/health`) | Absorbed in-process; external callers use DownStream's `/api/v1/*` (no separate `serve` container or remote-session relay) |
| `unshackle serve` (`/api/dashboard/*`) | 12 routes | Dashboard middleware | Replaced by DownStream's unified `/api/v1/*` status, queue, logs, and SSE streams |
| `Unshacklarr` public (`/api/v1/*`) | 7 routes | `X-Api-Key` (hashed, scoped to `/api/v1/*`) | Preserved and expanded as DownStream's public `/api/v1/*` API (`#5`, `#6`, `#7`, `#11`) |
| `Unshacklarr` internal UI (`/api/*`) | 97 `/api/*` routes (+ 2 root/health routes `/` & `/health`; 106 total `app.add_routes` entries incl. 7 `/api/v1/*`) | Session cookie / reverse-proxy header | Replaced by DownStream's typed `/api/v1/*` API so GUI and external automation share one contract (`#5`, `#13`) |
| `unidl` | 0 HTTP routes (CLI/TUI only) | N/A | No HTTP API to preserve |
| DownStream `*arr` protocol routes (new) | Newznab `/api/newznab` + SABnzbd `/api/sabnzbd` | Scoped `*arr` query-param API key (restricted strictly to these two endpoints) | Serves Sonarr v5 and Radarr v3 indexer searches and download-client grabs (`#18`, `#19`) |

---

## 4. Configuration and secret-management inventory

Every relevant setting across `unshackle.yaml`, Molt adapter `config.yaml` / `services.<TAG>.*`, `Unshacklarr config.yaml`, and `unidl.yaml` / `settings.json` is classified below as **GUI-editable** (exposed in the typed schema and writable via `/api/v1/config` — or dedicated write-only secret endpoints for Section 4.1 — and the UI in `#13`) or **file-only** (with an explicit reason).
**No live secret values are recorded anywhere in this inventory.**

### 4.1 Secret-management controls (write-only via authenticated secret endpoints; never returned in `GET /api/v1/config`)

Every secret row below aligns with `CORE-03` (`#7`, `#13`): writes go through dedicated authenticated secret endpoints (set/upload/rotate/delete) and UI controls, while ordinary `GET /api/v1/config` reads expose references and safe metadata (`is_set`, profile name, device metadata) only and never return secret values.

| Secret asset | Legacy location | Edit mode | Reason & secret-management control (`#7`, `#13`) | Recommended | Ryan decision |
| --- | --- | --- | --- | --- | --- |
| Streaming service credentials (`credentials.<TAG>`) | `unshackle.yaml`, `unidl.yaml` | `GUI-editable` | Write-only via authenticated `PUT`/`DELETE /api/v1/secrets/credentials/{service}`; `GET /api/v1/config` returns `{configured: bool, username_hint?}` only | `keep` | `keep` |
| Browser cookies (`Cookies/<TAG>/<profile>.txt`) | `unshackle` Cookies dir, `Unshacklarr/cookies.py`, `unidl` cookies dir | `GUI-editable` | Write-only upload/replace/delete via authenticated `/api/v1/secrets/cookies/{service}/{profile}` (also supports direct volume mount); `GET /api/v1/config` returns profile names, mtime, and expiry metadata only | `keep` | `keep` |
| Local CDM devices (`.wvd`, `.prd`) | `unshackle` `WVDs/` & `PRDs/`, `Unshacklarr/cdm.py`, `unidl.yaml` `cdm.devices` | `GUI-editable` | Write-only binary upload/test/reprovision/delete via authenticated `/api/v1/secrets/cdm/*` (matching `#7` & Unshacklarr CDM manager; direct volume files also read); `GET /api/v1/config` returns device ID, DRM system, and security level only | `keep` | `keep` |
| Provider paired session files (`services.<TAG>.session_file`) | `unshackle.yaml` + private `0600` JSON files (`Molt/session_files.py`) | `GUI-editable` | Managed via authenticated pairing/revoke endpoints into DownStream's private `0600` secrets dir outside git; `GET /api/v1/config` returns state and expiry only | `keep` | `keep` |
| External API keys & credentials (`sonarr_api_key`, `radarr_api_key`, `tmdb_api_key`, `tvdb_api_key`, `omdb_api_key`, `decrypt_labs_api_key`, `ipinfo_api_key`, `simkl_client_id`, notification URLs, backup secrets/passphrase, proxy passwords) | `Unshacklarr config.yaml` (`SECRET_SETTINGS`), `unshackle.yaml` | `GUI-editable` | Write-only via dedicated secret endpoint (set/rotate/delete); `GET /api/v1/config` returns `secret_ref` / `*_set: bool` only | `keep` | `keep` |
| DownStream auth credentials (UI password hash, `/api/v1` API key hash, scoped `*arr` indexer/client API key) | `Unshacklarr` `auth` section | `GUI-editable` | Rotate/regenerate via authenticated account endpoint (one-time display on creation, stored hashed at rest); `*arr` query-parameter key is scoped strictly to Newznab & SABnzbd routes | `keep` | `keep` |

### 4.2 Application & engine settings (`unshackle.yaml`, `Unshacklarr config.yaml`, `unidl.yaml` / `settings.json`)

| Setting group | Legacy keys & source | Edit mode | Reason | Recommended | Ryan decision |
| --- | --- | --- | --- | --- | --- |
| Container volume paths & bind mounts | `unshackle.yaml`: `directories.*`; `Unshacklarr`: `downloads`, `library_local_root`; `unidl.yaml`: `paths.*` | `file-only` | Host volume mounts (`PUID`/`PGID`, `/config`, `/data`, `/downloads`) are Docker infrastructure topology and cannot be safely altered at runtime from the GUI | `keep` | `keep` |
| `*arr` remote-to-local path-mapping overrides | `Unshacklarr`: `sonarr_downloads`, `library_sonarr_root` (+ Radarr equivalents) | `GUI-editable` | Operator-managed logical path translation between DownStream's container paths and Sonarr/Radarr's mount paths | `keep` | `keep` |
| Server bind host, port & reverse-proxy trust (`proxy_auth_header`, `proxy_auth_from`) | `unshackle.yaml`: `serve.*`; `Unshacklarr`: `proxy_auth_header`, `proxy_auth_from` | `file-only` | Misconfiguring bind address or trusted proxy CIDRs can lock out or expose the container; set via config file/env | `keep` | `keep` |
| Adapter filesystem directory mounts | `unshackle.yaml`: `directories.services`, `services_repo_force` | `file-only` | Host adapter mount path is container/volume configuration | `keep` | `keep` |
| Adapter enable/disable & hot-reload controls | `unshackle/core/api/routes.py` (`refresh-services`), DownStream `#12` | `GUI-editable` | Operators toggle installed adapters and trigger module reload for the next job from the UI/API | `keep` | `keep` |
| CDM selection & routing (`cdm.default`, per-service/profile/quality CDM map, `remote_cdm` endpoints) | `unshackle.yaml`: `cdm`, `remote_cdm`; `unidl.yaml`: `cdm.default` | `GUI-editable` | Users routinely switch default/per-service CDM devices without editing YAML | `keep` | `keep` |
| Key vault configuration (`key_vaults`, `vault_timeout`) | `unshackle.yaml`: `key_vaults`, `vault_timeout`; `unidl.yaml`: `paths.keys_db` | `GUI-editable` | Typed enable/order/timeout/endpoint settings (vault credentials handled in Section 4.1; local SQLite path fixed under `/data`) | `keep` | `keep` |
| Decryption engine & segment options | `unshackle.yaml`: `decryption`, `decrypt_segments`, `merge_segments` | `GUI-editable` | Per-service decrypter override (`shaka` vs `mp4decrypt`) is needed for edge tracks (e.g. MV-HEVC) | `keep` | `keep` |
| Download workers, concurrency & resume | `unshackle.yaml`: `dl.workers`, `adaptive_workers`, `download_processes`, `continue_downloads`; `Unshacklarr`: `downloads_at_once`, `min_free_gb`; `unidl`: `workers`, `retries`, `http_timeout`, `max_speed`, `resume_parts`, `keep_temp` | `GUI-editable` | Operational tuning knobs adjusted for NAS CPU, disk, and CDN throttling | `keep` | `keep` |
| Naming, templates & tagging | `unshackle.yaml`: `output_template`, `tag`, `tag_group_name`, `tag_imdb_tmdb`, `tag_rules`, `codec_names`, `language_tags`, `dual_multi_mode`, `scene_naming`, `unicode_filenames`, `chapter_fallback_name` | `GUI-editable` | Directly controls Sonarr/Radarr release parsing and file naming | `keep` | `keep` |
| Video/audio/subtitle & HDR preferences | `unshackle.yaml`: `audio`, `subtitle`, `muxing`, `generate_dv_mode`, `hdr10plus_probe`, `dl.*`; `Unshacklarr`: `defaults`, `service_defaults`, `quality_ladders`, `quality_ladder`, `audio_accept`, `audio_prefer`, `subs_accept`; `unidl`: `settings.json` track/output keys | `GUI-editable` | Primary daily user configuration | `keep` | `keep` |
| Metadata enrichment | `unshackle.yaml`: `metadata_providers`, `disable_metadata`, `tvdb_order`, `anilist_title_language` | `GUI-editable` | Controls external metadata lookup and TVDB episode ordering | `keep` | `keep` |
| Network & proxy routing | `unshackle.yaml`: `headers`, `network`, `curl_impersonate`, `proxy_providers`; `unidl.yaml`: `proxies` | `GUI-editable` | Proxy provider selection and per-service/per-series proxy routing (proxy passwords handled in Section 4.1) | `keep` | `keep` |
| Sonarr & Radarr instances | `Unshacklarr`: `sonarr_name`, `sonarr_url`, `sonarr_public_url`, `sonarrs[]` (+ mirrored `radarrs[]`) | `GUI-editable` | Core `*arr` instance URLs and per-instance policies (API keys handled in Section 4.1) | `keep` | `keep` |
| Scheduler, release-time & download window | `Unshacklarr`: `country`, `timezone`, `sync_every_hours`, `auto_days`, `late_warning_hours`, `burst_every_seconds`, `burst_minutes`, `release_learn`, `download_from`, `download_to`, `download_window_bursts`, `download_only` | `GUI-editable` | Core automation timing; scheduler enabled flag defaults to `false` until `#20` cutover | `keep` | `keep` |
| Per-series / per-movie rules & numbering | `Unshacklarr`: `series.<tvdbId>.*` (`service`, `title`, `fallback`, `options`, `service_options`, `season_map`, `season_offset`, `season_offset_from`, `episode_offset`, `episode_map`, `sonarr_order`, `file_name`, `since`, `release_time`, `release_day`, `release_gap`, `broadcast`, `join_parts`, `parts`, `episode_name`, `ladder`, `download_only`, `audio_accept`, `audio_prefer`, `subs_accept`, `notifications`, `sonarrs`) | `GUI-editable` | Must all be preserved cleanly during `#20` migration | `keep` | `keep` |
| Upgrades & history retention | `Unshacklarr`: `upgrade_days`, `upgrade_recheck_days`, `upgrade_max_age_years`, `upgrade_check_days`, `upgrade_recheck_spread`, `upgrade_check_new`, `upgrade_other_groups`, `upgrade_mode`, `add_track_other_source`, `history_keep`, `history_days`, `leftovers_days` | `GUI-editable` | Controls automated upgrade and cleanup cadence | `keep` | `keep` |
| Notifications & webhook | `Unshacklarr`: `notifications.*`, `after_download_url` | `GUI-editable` | User-managed alerts (target URLs containing credentials handled via Section 4.1) | `keep` | `keep` |
| General debug logging, cache TTL & update checks | `unshackle.yaml`: `debug`, `debug_requests`, `title_cache_*`, `update_checks`; `Unshacklarr`: `debug` | `GUI-editable` | Safe operational troubleshooting controls | `keep` | `keep` |
| Sensitive diagnostic overrides (`debug_keys`, `redact_paths=false`) | `unshackle.yaml`: `debug_keys`, `redact_paths` | `file-only` | Disabling path redaction or logging content keys risks exposing secrets in shared logs; requires explicit host file edit | `keep` | `keep` |
| Legacy split-process settings | `Unshacklarr`: `unshackle_mode`, `unshackle_command`, `unshackle_url`, `unshackle_downloads`, `unshackle_config_dir`, `unshackle_temp_dir`, `cookies_dir`, `cache_dir`, `backends[]`; `unshackle.yaml`: `remote_services`, `downloader`, `theme`, `wide_output`, `set_terminal_bg`, `firefox_cookies` | `N/A (drop)` | Eliminated by single-container consolidation | `drop` | `drop` |
| `unidl` live-recording & JustWatch settings | `unidl`: `live_real_time_merge`, `live_keep_segments`, `live_pipe_mux`, `justwatch_search_region`, `justwatch_regions` | `N/A (drop)` | Only added to schema if `PIPE-10` / JustWatch browsing is marked `keep` | `later` | `drop` (override) |

### 4.3 Adapter-owned static `config.yaml` vs user-configured `services.<TAG>.*`

| Adapter setting layer | Examples across Molt's 14 adapters | Edit mode | Reason | Recommended | Ryan decision |
| --- | --- | --- | --- | --- | --- |
| Adapter bundled `config.yaml` (endpoints, headers, device models, Brightcove/BAMSDK/Gigya/MPX/Netflix profiles, public client IDs & public search keys) | `AMZN`, `ATVP`, `AUBC`, `BINGE`, `DSNP`, `HAYU`, `HMAX`, `NF`, `NINE`, `PMTP`, `SBS`, `SEVEN`, `STAN`, `TEN` `config.yaml` | `file-only` | Provider protocol constants versioned alongside adapter code; edited when updating/hot-reloading an adapter rather than daily UI clicks | `keep` | `keep` |
| Adapter user overrides (`services.<TAG>.*` non-secret options, e.g. `PMTP` CLI options, per-service proxy/quality/language defaults) | `Unshacklarr` `service_defaults.<TAG>`, `unshackle.yaml` `services.<TAG>` | `GUI-editable` | Schema-generated from each loaded adapter's option declarations | `keep` | `keep` |
| Adapter private session/API keys (`services.<TAG>.session_file`, `AUBC.profile_api_key`, `SBS.auth_api_key`, `SEVEN.api_key`) | Referenced in `Molt/{AUBC,AMZN,BINGE,DSNP,HAYU,HMAX,NINE,PMTP,SBS,SEVEN,STAN,TEN}/__init__.py` | `GUI-editable` | Write-only via Section 4.1 secret/pairing endpoints; session files live under private `0600` dir outside git and are never exposed in plain `GET /api/v1/config` | `keep` | `keep` |

---

## 5. Sonarr & Radarr verified contracts and indexer/download-client protocol decision

### 5.1 Live version & API root verification

| Client | Verified live version | Verified active API root | Breaking / key contract findings |
| --- | --- | --- | --- |
| **Sonarr** | `5.0.0.2997` (`develop`) | **`/api/v5`** (`GET /api` → `{"current":"v5","deprecated":["v3"]}`) | `/api/v5/config/naming`, `/config/downloadclient`, `/config/indexer` return `404` — renamed to **`/api/v5/settings/{naming,downloadclient,indexer}`** (all verified `200 OK`). Full `GET /api/v5/series` (336 series) can exceed 30s; client timeouts must be generous (`>= 60s`) or fetch single series where possible. |
| **Radarr** | `7.0.3.10918` (`develop`) | **`/api/v3`** (`GET /api` → `{"current":"v3","deprecated":[]}`; `/api/v5/*` → `404`) | Standard `/api/v3/config/*`, `/api/v3/movie` (1,096 movies), `/api/v3/moviefile?movieId=...`, `/api/v3/wanted/missing`, `/api/v3/command` (`DownloadedMoviesScan`). |

### 5.2 Protocol pair selection: **Newznab + SABnzbd**

Both live Sonarr v5 (`GET /api/v5/{indexer,downloadclient}/schema`) and live Radarr v3 (`GET /api/v3/{indexer,downloadclient}/schema`) were verified for all candidate protocols:

| Candidate pair | Protocol | Auth model | Live schema support | Decision & rationale |
| --- | --- | --- | --- | --- |
| **Newznab + SABnzbd** | `usenet` | Scoped `apikey` query param (strictly confined to indexer & client routes) | Verified on both Sonarr v5 and Radarr v3; both support `tags` and `Newznab` supports `downloadClientId` binding | **Selected.** Clean REST XML (Newznab) + JSON (SABnzbd), zero torrent/seeding/tracker semantics, native `downloadClientId` binding in both `*arr` apps, and zero overlap with Ryan's existing live `Nzbget` client. |
| Newznab + NZBGet | `usenet` | HTTP Basic / JSON-RPC `username` + `password` | Verified on both | Rejected: requires JSON-RPC emulation (`append`, `listgroups`, `history`, `editqueue`) and lacks native API-key auth; Ryan already runs real `Nzbget` on the NAS. |
| Torznab + qBittorrent | `torrent` | Session cookie login + torrent/infohash semantics | Verified on both | Rejected: forces fake `.torrent` files, infohashes, seeder counts, and seed-ratio/seed-time rules that do not fit direct streaming downloads. |

### 5.3 Job-creation boundary & stub NZB contract

1. **Search NEVER creates a download job:** Newznab search responses (`t=tvsearch`, `t=movie`, `t=search`, `t=caps`) query cached/adapter metadata and return RSS/XML release items only. No download job, queue item, or CDM licence call is triggered during search.
2. **Stub NZB payload (`t=get`):** When Sonarr or Radarr fetches an NZB from a search result's `<enclosure url="...">`, DownStream returns a lightweight valid XML NZB document embedding signed/structured metadata (`<head><meta .../></head>`): `service` tag, `title_id`, `episode` or `movie` identity (TVDB/TMDB/IMDb + season/episode), target `quality`/`codec`/`range`, and release title. Still no job is created on `t=get`.
3. **Download-client grab creates the job:** Only when Sonarr or Radarr submits the stub NZB to DownStream's SABnzbd endpoint (`mode=addfile` or `mode=addurl`) does DownStream enqueue a deduplicated download job in the shared queue (`#11`) with `*arr` as its single import owner, return an `nzo_id`, report live progress via `mode=queue`, and publish the completed output path in `mode=history` (`status: Completed`, `storage: <path>`) so `*arr`'s Completed Download Handling imports it cleanly.
4. **Proof limits:** Live Sonarr v5 and Radarr v3 schemas confirm `Newznab`, `Sabnzbd`, `downloadClientId`, and `tags` fields exist, but live tag-isolation routing and end-to-end grab → import verification are **not yet runtime-tested** and remain mandatory validation gates in `#18` and `#19`.

---

## 6. First adapter and clear-media test title selection

- **Selected first adapter (`#8`):** **`AUBC` (ABC iview)** from `Artic0din/Molt`.
  - **Why:** Smallest, cleanest AU adapter with zero Widevine/PlayReady CDM requirement (`557` lines in `Molt/AUBC/__init__.py`), public AU catalogue search, show/season/episode hierarchy, HLS manifest delivery, and WebVTT closed captions (`src-vtt`).
  - **Alternative evaluated:** `TEN` (10 Play, `673` lines) also uses no CDM (Google DAI HLS), but requires an authenticated device-paired 10 Play session and ad-segment filtering; `AUBC` works publicly in AU for catalogue, search, and playback signing.
- **Selected non-CDM test title:** ***Bluey* — `S01E01` "The Magic Xylophone"**
  - **Provider ID / URL:** `CH1702Q005S00` — `https://iview.abc.net.au/show/bluey/series/1/video/CH1702Q005S00`
  - **Live metadata verified on 2026-11-20:** 420 seconds (7 minutes), 7 HLS variants up to 720p (`avc1`/`mp4a`), 42 segments, WebVTT closed captions (`src-vtt`).
- **Explicit live qualification / nuance (recorded honestly for `#8`):**
  - Live media-playlist inspection on 2026-11-20 revealed that ABC iview is **DRM-free (requires no Widevine/PlayReady CDM or licence server)**, **not** unencrypted `METHOD=NONE` clear segments: live HLS playlists use **`#EXT-X-KEY:METHOD=AES-128`** (standard HLS AES-128-CBC segment encryption with a 16-byte key fetched over HTTPS using a short-lived signed token; tested on both *Bluey* `CH1702Q005S00` and *Four Corners* `NC1903H025S00`).
  - Note on terminology: `unshackle` represents HLS `METHOD=AES-128` internally with its `ClearKey` class (`unshackle/core/manifests/hls.py:728-733`), which is distinct from W3C EME / DASH-CENC ClearKey (`org.w3.clearkey`).
  - **Actionable impact on Phase 7 (`#8`):** Phase 7 (`#8`) should validate (a) truly unencrypted (`METHOD=NONE`) HLS/DASH using a local synthetic fixture in automated tests and (b) live end-to-end DRM-free execution against `AUBC` `CH1702Q005S00` by including standard HLS `METHOD=AES-128` key-URI retrieval and AES-128-CBC segment decryption (zero CDM) in the `#8` pipeline. None of Molt's unauthenticated live AU services returned bare zero-`EXT-X-KEY` plaintext segments in this check.

---

## 7. Post-decision reconciliation (completed 2026-11-20)

Ryan's final `keep` / `drop` / `later` decisions across all **103 rows** (`82 keep`, `6 later`, `15 drop`, zero unmarked) are recorded above, including five overrides (`ADPT-19`, `DRM-06`, `PIPE-10`, `AUTO-11`, and `CFG-22` moved from `later` to `drop`).

1. **All 103 rows marked:** zero unmarked or pending rows remain in Sections 2 and 4.
2. **Existing issues reconciled:** [`#4`](https://github.com/Artic0din/DownStream/issues/4), [`#8`](https://github.com/Artic0din/DownStream/issues/8), [`#9`](https://github.com/Artic0din/DownStream/issues/9), [`#10`](https://github.com/Artic0din/DownStream/issues/10), [`#13`](https://github.com/Artic0din/DownStream/issues/13), [`#14`](https://github.com/Artic0din/DownStream/issues/14), [`#17`](https://github.com/Artic0din/DownStream/issues/17), [`#18`](https://github.com/Artic0din/DownStream/issues/18), [`#19`](https://github.com/Artic0din/DownStream/issues/19), and [`#20`](https://github.com/Artic0din/DownStream/issues/20) have been updated with the finalized scope, Sonarr `/api/v5/settings/*` path finding, `AUBC` HLS `METHOD=AES-128` requirement, Newznab + SABnzbd confirmation, and dropped items.
3. **Adapter batches filed between `#12` and `#20`:**
   - [`#23`](https://github.com/Artic0din/DownStream/issues/23) — `feat(adapters): add Australian free-to-air adapters (TEN, NINE, SEVEN, SBS)` (`blockedBy: #12`)
   - [`#24`](https://github.com/Artic0din/DownStream/issues/24) — `feat(adapters): add Australian SVOD adapters (STAN, BINGE, HAYU)` (`blockedBy: #23`)
   - [`#25`](https://github.com/Artic0din/DownStream/issues/25) — `feat(adapters): add global SVOD adapters (AMZN, ATVP, DSNP, HMAX, NF, PMTP)` (`blockedBy: #24`, blocks `#20`)
4. **Retained `unidl` capabilities:** Live recording (`PIPE-10`), live/JustWatch settings (`CFG-22`), SABR/UMP (`PIPE-11`), WebM decrypt (`DRM-07`), music transcoding (`PIPE-12`), and non-Molt services (`ADPT-21`) are dropped; durable restart-safe resume checkpoints (`PIPE-04`) are folded directly into [`#10`](https://github.com/Artic0din/DownStream/issues/10) without extra issues.
5. **Next unblocked phase:** Phase 5 ([`#6`](https://github.com/Artic0din/DownStream/issues/6) — safe file-backed configuration editing); Phases 3 ([`#4`](https://github.com/Artic0din/DownStream/issues/4), [`decisions.md`](decisions.md) ADR-001) and 4 ([`#5`](https://github.com/Artic0din/DownStream/issues/5)) are complete.

# Source Inventory 4: `Artic0din/unidl`

- **Repository:** `https://github.com/Artic0din/unidl` (private)
- **Pinned revision:** `9c88ac4ec5add3e8f951bd16b516170890421fbf` (`main`, verified against clean local worktree `t3-9157a576-d19624a680e658e7`)
- **Role in consolidation:** Secondary audit source evaluated for capabilities that `unshackle` and `Unshacklarr` lack; not assumed to be co-installed or ported wholesale.

## 1. Interface and execution model (`src/unidl/__main__.py`, `src/unidl/tui/`)

- **No HTTP API:** `unidl` has no REST server or webhook API.
- **Primary interface:** Interactive Textual TUI (48 screen/component modules under `src/unidl/tui/`: home, search, JustWatch browser, flow-based generator sign-in, interactive track/chapter/attachment/lyrics selection, download queue, import queue, CDM/vault/proxy/storage/service managers, QR pairing, readiness checks).
- **CLI surface (`__main__.py`, `downloader/cli.py`):** `unidl` (launch TUI), `unidl --config PATH`, `unidl download INPUT` (native engine over resolved/exported manifest or URL), `unidl list INPUT`, `unidl services`, `unidl cdm [--check]`, `unidl keys [KID] [--service]`.
- **Service interface (`core/service.py`, `core/flow.py`, `core/devreload.py`, `core/compiled_service.py`):** Generator-based `FlowContext` sign-in/browsing contract (incompatible with `unshackle.core.service.Service`), with dev-reload and compiled-service packaging support.

## 2. Capabilities unique or differentiated vs `unshackle` (`src/unidl/downloader/`, `src/unidl/core/`)

| Capability | Source modules | Comparison vs `unshackle` |
| --- | --- | --- |
| Live stream recording | `downloader/live.py`, `live_rules.py`, `ism_live.py`, `webm_live.py` | **Unique to `unidl`:** real-time merge, pipe muxing, segment retention, and duration caps; `unshackle` has no live recorder |
| SABR / UMP manifest & stream handling | `downloader/sabr_ump.py`, `downloader/parsers/sabr_ump.py` | **Unique to `unidl`:** YouTube-style SABR/UMP container parsing; no current Molt adapter requires it |
| WebM decryption | `downloader/webm_decrypt.py`, `webm_live.py` | **Unique to `unidl`:** WebM/VP9/AV1 decryption; no current Molt adapter requires it |
| Audio transcoding & music metadata | `downloader/audio.py`, `mux_audio.py`, `core/lyrics.py` | **Unique to `unidl`:** MP3 / FLAC / ALAC transcoding + ID3/lyrics tagging (`unshackle` detects MP3 without transcoding) |
| Durable restart-safe resume | `downloader/track_resume.py`, `downloader/postprocess.py` | **Stronger in `unidl`:** verified segment + completed track-stage checkpoints survive process restarts (unlike `unshackle serve`'s in-memory job queue) |
| JustWatch multi-region catalogue browser | `core/justwatch.py`, `tui/justwatch_screen.py` | Interactive TUI catalogue search across configured ISO regions (Unshacklarr scrapes TMDB/JustWatch only for service suggestions) |
| Service hot-reload (`devreload`) | `core/devreload.py` | In-process reload pattern for edited service modules (useful design reference for DownStream `#12`) |
| QR code pairing | `core/qr.py`, `tui/qr.py` | Renders pairing URLs as QR codes in TUI |
| Export & import queue | `core/exports.py`, `core/third_party_exports.py`, `tui/import_queue.py` | Re-importable resolved-title JSON exports and batch queue |
| Localizations | `src/unidl/locales/` (11 locales) | TUI-only translation tables |

Capabilities already matched or surpassed by `unshackle`: DASH/HLS/ISM VOD parsing, Widevine/PlayReady/MonaLisa/ClearKey DRM, multi-vault key storage, adaptive concurrency, DV+HDR10 hybrid muxing, subtitle conversion/fixing, and proxy providers.

## 3. Bundled service catalogue (`src/unidl/services/`)

24 services (plus `example`):

- **Overlap with Molt (AU):** `10play` (`TEN`), `abciview` (`AUBC`), `sbs` (`SBS`).
- **Non-Molt (mostly EU/UK/CA/SG/US free-to-air & indie):** `bbciplayer` (+ `sounds.py`), `cbcgem`, `channel4`, `channel5`, `cw`, `dafilms`, `eternalfamily`, `fawesometv`, `filmrise`, `francetv`, `goplay`, `itv`, `justwatchtv`, `kviff`, `mewatch`, `nrk`, `orf`, `soundcloud`, `tf1`, `u`, `vrtmax`.

## 4. Configuration surface (`src/unidl/core/config.py`, `settings.py`, `docs/configuration.md`, `docs/settings.md`)

Two-tier split:

1. **Static YAML (`unidl.yaml`):**
   - `paths`: `home`, `downloads`, `commands`, `exports`, `keys_db`, `helpers`, `cdm`, `cookies`, `tokens`.
   - `cdm`: `default`, `devices` (map of name → `.wvd`/`.prd`/`.mld` path).
   - `credentials`: per-service credential dicts.
   - `helpers`: external helper paths/modules.
   - `proxies`: proxy definitions.
   - `services`: per-service static overrides.
2. **Runtime JSON (`<paths.home>/settings.json`):**
   - Track & output: `track_mode`, `output_scope`, `output_types`, `video_selection`, `video_quality`, `video_codec`, `video_range`, `audio_codec`, `audio_profile`, `audio_quality`, `audio_channels`, `audio_langs`, `default_audio`, `default_subtitle`, `audio_selection`, `sub_langs`, `subtitle_kinds`, `subtitle_selection`, `drop_video`, `sub_format`, `mux_format`, `embed_chapters`, `download_attachments`, `audio_format`, `episode_folder_template`.
   - Download & live behavior: `workers`, `concurrent_tracks`, `retries`, `http_timeout`, `max_speed`, `title_delay`, `muxer`, `segment_downloader`, `resume_parts`, `check_segments_count`, `keep_temp`, `keep_failed_intermediates`, `delete_temp_after_done`, `auto_subtitle_fix`, `live_real_time_merge`, `live_keep_segments`, `live_pipe_mux`, `fetch_chapters`, `confirm_batch`.
   - Discovery & UI: `justwatch_search_region`, `justwatch_regions`, theme, locale, vault policy, selected CDM.

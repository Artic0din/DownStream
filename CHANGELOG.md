# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- Brought `README.md`, `AGENTS.md`, and `docs/feature-inventory.md` in line with completed Phases 1–4 (`#2`–`#5`), ADR-001 (Pure Python 3.13), and the local development and `scripts/smoke_docker.sh` verification commands, naming `#6` as the next phase.

### Added

- Added the retained CDM selection, Widevine (`.wvd`) and PlayReady (`.prd`) licence acquisition callbacks, `0600` SQLite content-key vault, and `shaka-packager` 2.6.1 / Bento4 `mp4decrypt` CENC decryption flow (`src/downstream/drm.py`) plus schema-registered `drm` config settings (`DrmConfig`, secret references only) ([#9](https://github.com/Artic0din/DownStream/issues/9)).
- Added the external service adapter loader (`src/downstream/adapters.py`, `GET /api/v1/adapters`, `POST /api/v1/adapters/{tag}/discover`), typed per-adapter config schema (`adapters.<TAG>`), and clear-media / HLS `AES-128` download, mux, `ffprobe` validation, and scene-style naming slice (`src/downstream/clear_media.py`), verified against synthetic clear HLS + WebVTT fixtures and unmodified live `Molt/AUBC` *Bluey* S01E01 (`CH1702Q005S00`) ([#8](https://github.com/Artic0din/DownStream/issues/8)).
- Added private write-only secret management (`src/downstream/secrets_store.py`, `GET /api/v1/secrets`, `PUT /api/v1/secrets/{credentials,cookies,cdms}/...`, `DELETE /api/v1/secrets/{kind}/{name}`) storing `0600` credentials, Netscape cookies, and Widevine/PlayReady CDMs under `<config_dir>/secrets/` with boundary validation, atomic replacement, safe metadata-only reads, and bearer-only auth excluding `*arr` keys ([#7](https://github.com/Artic0din/DownStream/issues/7)).
- Added safe file-backed YAML configuration editing (`src/downstream/config_store.py`, `GET/PUT /api/v1/config`, `GET /api/v1/config/schema`) on `ruamel.yaml` preserving comments, key order, quotes, and unrelated sections, with typed Pydantic validation, atomic writes + `.bak` backup, optimistic-lock `409 Conflict` detection on external hand edits, visible `422` parse/validation errors, inline-secret rejection/masking, and bearer-only auth excluding `*arr` keys ([#6](https://github.com/Artic0din/DownStream/issues/6)).
- Added the Phase 4 Pure Python 3.13 Docker spine and application API skeleton (`src/downstream/`): single-architecture `linux/amd64` `Dockerfile` targeting the verified Synology NAS (`x86_64`) with SHA-256-verified media tools (`ffmpeg`, `mkvtoolnix`, `libmediainfo`, `shaka-packager` 2.6.1, Bento4 `mp4decrypt`, `dovi_tool`, `hdr10plus_tool`), `PUID`/`PGID` entrypoint, `/health` (with `strict` tool/directory checks), `/api/v1` router with separate application bearer token and `*arr` API key scopes, generated OpenAPI contract (`docs/openapi.json`), secret-free `.env.example`, local container smoke script (`scripts/smoke_docker.sh`), and fixture + `linux/amd64` container CI (`.github/workflows/ci.yml`) ([#5](https://github.com/Artic0din/DownStream/issues/5)).
- Completed the Phase 3 runtime language spike (`docs/decisions.md`, ADR-001) comparing All-Rust, Pure Python 3.13, and Rust + embedded Python (`pyo3`) against real unmodified Molt adapters (`AUBC`, `SEVEN`), same-PID hot reload, and comment-preserving YAML round-trips; selected Pure Python 3.13 (`uv` + `ruamel.yaml`) and added reusable spike helpers and verification tests (`tests/spike/`) ([#4](https://github.com/Artic0din/DownStream/issues/4)).
- Completed the Phase 2 seven-source feature, API, configuration, and `*arr` contract audit (`docs/feature-inventory.md` and `docs/audit/*.md`), pinning exact revisions for `unshackle`, `Unshacklarr`, `Molt`, `unidl`, the local DRMLAB `vinetrimmer` reference, live Sonarr 5.0.0.2997 (API v5), and live Radarr 7.0.3.10918 (API v3), confirming Newznab + SABnzbd and `AUBC` (`CH1702Q005S00`), recording all 103 finalized `keep`/`drop`/`later` decisions (`82 keep`, `6 later`, `15 drop`), and reconciling `#4–#20` plus adapter batches `#23–#25` ([#3](https://github.com/Artic0din/DownStream/issues/3)).
- Initialised the DownStream project baseline with `LICENSE` (GPL-3.0), `README.md`, `AGENTS.md`, and `CHANGELOG.md`, documenting consolidation boundaries, live-stack preservation, preserved prior drafts, and the Phase 2 seven-source audit gate ([#2](https://github.com/Artic0din/DownStream/issues/2)).

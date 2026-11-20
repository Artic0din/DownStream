# DownStream

DownStream is a private Docker application that consolidates [`Artic0din/unshackle`](https://github.com/Artic0din/unshackle), [`Artic0din/Unshacklarr`](https://github.com/Artic0din/Unshacklarr), and [`Artic0din/Molt`](https://github.com/Artic0din/Molt) into one system.
[`Artic0din/unidl`](https://github.com/Artic0din/unidl) and the local DRMLAB `vinetrimmer` reference serve as additional audit sources so retained capabilities are chosen deliberately rather than assumed.

## Current status

Phases 1–4 are complete: the project baseline ([`#2`](https://github.com/Artic0din/DownStream/issues/2)), the seven-source feature audit ([`#3`](https://github.com/Artic0din/DownStream/issues/3), [`docs/feature-inventory.md`](docs/feature-inventory.md)), the runtime language spike ([`#4`](https://github.com/Artic0din/DownStream/issues/4), [`docs/decisions.md`](docs/decisions.md) ADR-001), and the single-architecture `linux/amd64` Docker spine and `/api/v1` API skeleton ([`#5`](https://github.com/Artic0din/DownStream/issues/5), [`docs/openapi.json`](docs/openapi.json)).
The next phase is safe file-backed configuration editing ([`#6`](https://github.com/Artic0din/DownStream/issues/6)).
No live service settings have changed.

The existing live stack (`unshackle`, `Unshacklarr`, `Molt`, Sonarr, and Radarr) remains fully operational and untouched until a separately validated cutover phase ([`#20`](https://github.com/Artic0din/DownStream/issues/20)) proves state migration, parity, and rollback.

## Agreed boundaries

- **Single private Docker application:** One container replaces the split engine, scheduler, web UI, and adapter deployment.
- **Importable, hot-reloadable service adapters:** Service adapters load as external modules and reload for subsequent jobs without rebuilding the application ([`#8`](https://github.com/Artic0din/DownStream/issues/8), [`#12`](https://github.com/Artic0din/DownStream/issues/12)).
- **GUI-first, file-backed configuration:** Application and adapter settings persist in configuration files and are edited through a schema-driven web UI backed by the configuration API ([`#6`](https://github.com/Artic0din/DownStream/issues/6), [`#13`](https://github.com/Artic0din/DownStream/issues/13)).
- **Private secret management:** Credentials, cookies, and CDM material are managed through authenticated secret-write endpoints and UI upload controls; normal configuration reads return references and safe metadata, never secret values ([`#7`](https://github.com/Artic0din/DownStream/issues/7)).
- **Public application API:** A documented HTTP API backs the web UI, automation, and external integrations ([`#5`](https://github.com/Artic0din/DownStream/issues/5)).
- **Both grab models:** DownStream supports scheduled missing-media downloads at provider release time ([`#15`](https://github.com/Artic0din/DownStream/issues/15), [`#17`](https://github.com/Artic0din/DownStream/issues/17)) alongside Sonarr- and Radarr-initiated grabs through an indexer and download-client pair ([`#18`](https://github.com/Artic0din/DownStream/issues/18), [`#19`](https://github.com/Artic0din/DownStream/issues/19)).
  Indexer searches describe available releases without creating jobs; download-client grabs create deduplicated jobs with a single import owner ([`#11`](https://github.com/Artic0din/DownStream/issues/11)).
- **Runtime language and upstream divergence:** The runtime spike ([`#4`](https://github.com/Artic0din/DownStream/issues/4)) selected **Pure Python 3.13** (`uv`, `asyncio`, `ruamel.yaml`, `pytest`) using real adapter checks, delegating media decryption and muxing to native binaries ([`docs/decisions.md`](docs/decisions.md), ADR-001).
  Upstream divergence from the consolidated repositories is accepted.

## Delivery order and gates

Work proceeds one issue per focused feature branch and pull request, tracked in [`Artic0din/DownStream` issues](https://github.com/Artic0din/DownStream/issues):

1. **Phase 1 — Project initialisation ([`#2`](https://github.com/Artic0din/DownStream/issues/2)) [Complete]:** Establish `LICENSE`, `README.md`, `AGENTS.md`, and `CHANGELOG.md`.
2. **Phase 2 — Full seven-source feature audit ([`#3`](https://github.com/Artic0din/DownStream/issues/3)) [Complete — hard-stop gate passed]:** Inventory `unshackle`, `Unshacklarr`, `Molt`, `unidl`, the local DRMLAB `vinetrimmer` reference, Sonarr, and Radarr, including APIs, configuration keys, secret controls, and `*arr` contracts.
   Ryan marked all 103 inventory rows `keep`, `drop`, or `later` and downstream issue scopes were reconciled ([`docs/feature-inventory.md`](docs/feature-inventory.md)).
3. **Phase 3 — Runtime language spike ([`#4`](https://github.com/Artic0din/DownStream/issues/4)) [Complete]:** Selected Pure Python 3.13 using real adapter checks against the approved audit scope ([`docs/decisions.md`](docs/decisions.md), ADR-001).
4. **Phase 4 — Docker spine and application API ([`#5`](https://github.com/Artic0din/DownStream/issues/5)) [Complete]:** Built the `linux/amd64` container with media tools, `/health`, `/api/v1` router with bearer vs `*arr` key scope separation, generated OpenAPI contract ([`docs/openapi.json`](docs/openapi.json)), and local/CI smoke tests.
5. **Phases 5–18 — Config, secrets, adapters, pipeline, UI, and `*arr` integration ([`#6–#19`](https://github.com/Artic0din/DownStream/issues), [`#23–#25`](https://github.com/Artic0din/DownStream/issues)) [Next — starts with `#6`]:** Build file-backed configuration, secret management, adapter loading and hot reload, DRM and media pipeline, deduplicated job queue, API-backed UI, Sonarr/Radarr clients, and indexer/download-client routes.
   Pre-cutover testing uses verified test-only isolation and ships with the scheduler disabled.
6. **Phase 19 — Migration and cutover ([`#20`](https://github.com/Artic0din/DownStream/issues/20)):** Migrate retained state (including complete series settings, cookies, CDMs, and numbering mappings), verify parity, switch live traffic without duplicate grabs, and keep a tested rollback path.

## Development

Development checks need [`uv`](https://docs.astral.sh/uv/) with Python 3.13 (the runtime [ADR-001](docs/decisions.md) selected):

```sh
uv sync --locked --dev --python 3.13
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run python scripts/export_openapi.py --check
uv run pytest -v -m "not live"
```

To run the local `linux/amd64` container build and smoke test (requires Docker or Colima):

```sh
bash scripts/smoke_docker.sh --cleanup-image
```

Without extra setup, the adapter checks in [`tests/spike/`](tests/spike/) that need `unshackle` and a Molt checkout are skipped.
To run them, install `unshackle` into the synced environment and pass `--no-sync`, because a plain `uv run` removes packages that `pyproject.toml` does not declare:

```sh
uv sync --python 3.13
uv pip install -e /path/to/unshackle
DOWNSTREAM_MOLT_DIR=/path/to/Molt uv run --no-sync pytest
```

Add `DOWNSTREAM_LIVE_TESTS=1` to opt into the read-only live `AUBC` check, which needs AU network access.

## Supported media pipeline paths

Per the finalized Phase 2 audit (`#3`, `docs/feature-inventory.md`):

- **Manifests (`PIPE-01`):** Static MPEG-DASH (`.mpd`) and HLS (`.m3u8`). Live/dynamic recording (`PIPE-10`), SABR/UMP (`PIPE-11`), and music transcoding (`PIPE-12`) are dropped; Smooth Streaming / ISM (`PIPE-02`) and post-processing hooks (`PIPE-13`) remain deferred.
- **Downloads & resume (`PIPE-03`, `PIPE-04`, `PIPE-09`):** Bounded concurrent segment downloads with durable JSON checkpoints and per-service/global proxy routing.
- **DRM (`DRM-01`–`DRM-05`):** Local Widevine (`.wvd`) and PlayReady (`.prd`), standard HLS `AES-128`/ClearKey, `shaka-packager` 2.6.1 / Bento4 `mp4decrypt`, and `0600` SQLite content-key vault.
- **Subtitles, chapters, HDR, naming (`PIPE-05`–`PIPE-08`):** WebVTT/TTML/SRT normalization, FFMETADATA chapters, `dovi_tool` / `hdr10plus_tool` metadata preservation, MKV/MP4 muxing, and filesystem-safe scene-style naming.

## Preserved drafts

Two earlier drafts exist and are intentionally preserved untouched rather than reset, replaced, or adopted wholesale:

- **Draft PR [`#1`](https://github.com/Artic0din/DownStream/pull/1)** (`copilot/fix-9603319-1459373350-33ef3d98-a865-48b2-ba97-c8f3b08491f0`): contains an empty initial-plan commit with no source files.
- **Local `feat/unify-apps-docker` draft worktree:** contains an uncommitted multi-engine Docker prototype bundling `unshackle`, `Unshacklarr`, `unidl`, `Molt`, and a manual UI.
  Its measured `unshackle`-vs-`unidl` engine notes and arm64 media-tooling build findings (such as `shaka-packager` version constraints and Bento4 `mp4decrypt` source builds) are reference material to verify against primary sources during [`#3`](https://github.com/Artic0din/DownStream/issues/3) and [`#4`](https://github.com/Artic0din/DownStream/issues/4).

## License

DownStream is licensed under the GNU General Public License v3.0.
See [`LICENSE`](LICENSE) for the full text.

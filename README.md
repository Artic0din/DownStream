# DownStream

Unified media downloader, service adapters, web UI, and Sonarr automation application consolidated with full Git history from `Artic0din/unshackle`, `Artic0din/Unshacklarr`, and `Artic0din/Molt`.

## Current Consolidation Layout (Phase 1 — #54)

- `unshackle/` — core download engine and CLI (`Artic0din/unshackle@dev`)
- `unshacklarr/` — Shelf web GUI and Sonarr automation (`Artic0din/Unshacklarr@main`, including `feat/beta-ui-rebuild`)
- `molt/` — 14 streaming service adapters and shared helpers (`Artic0din/Molt@main`)

Follow consolidation milestones `#55`–`#59` for unified `uv` packaging, hard-fork rename into `downstream`, single-process `aiohttp` collapse, GHCR container cutover, and legacy repository archival.

## Licence

Licensed under **GNU General Public License v3.0 only** ([LICENSE](LICENSE)). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for upstream copyright notices and the GPL-3.0 §5(a) modification notice.

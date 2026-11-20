# DownStream

DownStream is a private Docker application that consolidates [`Artic0din/unshackle`](https://github.com/Artic0din/unshackle), [`Artic0din/Unshacklarr`](https://github.com/Artic0din/Unshacklarr), and [`Artic0din/Molt`](https://github.com/Artic0din/Molt) into one system.
[`Artic0din/unidl`](https://github.com/Artic0din/unidl) and the local DRMLAB `vinetrimmer` reference serve as additional audit sources so retained capabilities are chosen deliberately rather than assumed.

## Current status

This repository is at Phase 1 ([`#2`](https://github.com/Artic0din/DownStream/issues/2)): documentation baseline only.
No application runtime has been introduced, and no live service settings have changed.

The existing live stack (`unshackle`, `Unshacklarr`, `Molt`, Sonarr, and Radarr) remains fully operational and untouched until a separately validated cutover phase ([`#20`](https://github.com/Artic0din/DownStream/issues/20)) proves state migration, parity, and rollback.

## Agreed boundaries

- **Single private Docker application:** One container replaces the split engine, scheduler, web UI, and adapter deployment.
- **Importable, hot-reloadable service adapters:** Service adapters load as external modules and reload for subsequent jobs without rebuilding the application ([`#8`](https://github.com/Artic0din/DownStream/issues/8), [`#12`](https://github.com/Artic0din/DownStream/issues/12)).
- **GUI-first, file-backed configuration:** Application and adapter settings persist in configuration files and are edited through a schema-driven web UI backed by the configuration API ([`#6`](https://github.com/Artic0din/DownStream/issues/6), [`#13`](https://github.com/Artic0din/DownStream/issues/13)).
- **Private secret management:** Credentials, cookies, and CDM material are managed through authenticated secret-write endpoints and UI upload controls; normal configuration reads return references and safe metadata, never secret values ([`#7`](https://github.com/Artic0din/DownStream/issues/7)).
- **Public application API:** A documented HTTP API backs the web UI, automation, and external integrations ([`#5`](https://github.com/Artic0din/DownStream/issues/5)).
- **Both grab models:** DownStream supports scheduled missing-media downloads at provider release time ([`#15`](https://github.com/Artic0din/DownStream/issues/15), [`#17`](https://github.com/Artic0din/DownStream/issues/17)) alongside Sonarr- and Radarr-initiated grabs through an indexer and download-client pair ([`#18`](https://github.com/Artic0din/DownStream/issues/18), [`#19`](https://github.com/Artic0din/DownStream/issues/19)).
  Indexer searches describe available releases without creating jobs; download-client grabs create deduplicated jobs with a single import owner ([`#11`](https://github.com/Artic0din/DownStream/issues/11)).
- **Runtime language and upstream divergence:** Runtime language selection belongs to the spike ([`#4`](https://github.com/Artic0din/DownStream/issues/4)) using real adapter checks rather than an upfront decision.
  Upstream divergence from the consolidated repositories is accepted.

## Delivery order and gates

Work proceeds one issue per focused feature branch and pull request, tracked in [`Artic0din/DownStream` issues](https://github.com/Artic0din/DownStream/issues):

1. **Phase 1 — Project initialisation ([`#2`](https://github.com/Artic0din/DownStream/issues/2)):** Establish `LICENSE`, `README.md`, `AGENTS.md`, and `CHANGELOG.md`.
2. **Phase 2 — Full seven-source feature audit ([`#3`](https://github.com/Artic0din/DownStream/issues/3)) [Next gate — hard stop]:** Inventory `unshackle`, `Unshacklarr`, `Molt`, `unidl`, the local DRMLAB `vinetrimmer` reference, Sonarr, and Radarr, including APIs, configuration keys, secret controls, and `*arr` contracts.
   The language spike and all implementation phases remain blocked until Ryan marks every audited feature `keep`, `drop`, or `later` and reconciles downstream issue scopes.
3. **Phase 3 — Runtime language spike ([`#4`](https://github.com/Artic0din/DownStream/issues/4)):** Select the runtime using real adapter checks against the approved audit scope.
4. **Phases 4–18 — Core, pipeline, UI, and `*arr` integration ([`#5–#19`](https://github.com/Artic0din/DownStream/issues)):** Build the Docker spine, file-backed configuration, secret management, adapter loading and hot reload, DRM and media pipeline, deduplicated job queue, API-backed UI, Sonarr/Radarr clients, and indexer/download-client routes.
   Pre-cutover testing uses verified test-only isolation and ships with the scheduler disabled.
5. **Phase 19 — Migration and cutover ([`#20`](https://github.com/Artic0din/DownStream/issues/20)):** Migrate retained state (including complete series settings, cookies, CDMs, and numbering mappings), verify parity, switch live traffic without duplicate grabs, and keep a tested rollback path.

## Preserved drafts

Two earlier drafts exist and are intentionally preserved untouched rather than reset, replaced, or adopted wholesale:

- **Draft PR [`#1`](https://github.com/Artic0din/DownStream/pull/1)** (`copilot/fix-9603319-1459373350-33ef3d98-a865-48b2-ba97-c8f3b08491f0`): contains an empty initial-plan commit with no source files.
- **Local `feat/unify-apps-docker` draft worktree:** contains an uncommitted multi-engine Docker prototype bundling `unshackle`, `Unshacklarr`, `unidl`, `Molt`, and a manual UI.
  Its measured `unshackle`-vs-`unidl` engine notes and arm64 media-tooling build findings (such as `shaka-packager` version constraints and Bento4 `mp4decrypt` source builds) are reference material to verify against primary sources during [`#3`](https://github.com/Artic0din/DownStream/issues/3) and [`#4`](https://github.com/Artic0din/DownStream/issues/4).

## License

DownStream is licensed under the GNU General Public License v3.0.
See [`LICENSE`](LICENSE) for the full text.

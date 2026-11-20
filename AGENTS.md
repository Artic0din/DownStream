# Repository instructions

Repository-specific rules for `Artic0din/DownStream`.
Global engineering, Git, PR, and communication rules remain defined in the workspace `AGENTS.md`; rules here cover DownStream boundaries, delivery gates, and runtime safety.

## Scope and architectural boundaries

- DownStream consolidates `Artic0din/unshackle`, `Artic0din/Unshacklarr`, and `Artic0din/Molt` into one private Docker application, using `Artic0din/unidl` and the local DRMLAB `vinetrimmer` reference as additional audit sources.
- Preserve these agreed capabilities unless revised by Ryan's audit decisions: importable hot-reloadable service adapters, GUI-first file-backed configuration, authenticated secret management, a public application API, and both scheduled and Sonarr/Radarr-initiated grabs.
- The runtime is Pure Python 3.13 (`uv`, `asyncio`, `ruamel.yaml`, `pytest`), selected by the [`#4`](https://github.com/Artic0din/DownStream/issues/4) spike and recorded in [`docs/decisions.md`](docs/decisions.md) (ADR-001).
  Media decryption and muxing are delegated to the native binaries ADR-001 lists; no second runtime (such as a Rust build stage) ships.
- Upstream divergence from the legacy repositories is accepted.
  Apply YAGNI: do not add upstream compatibility layers or speculative abstractions unless explicitly required by the approved audit scope.

## Delivery gates and branch workflow

- **Hard stop at [`#3`](https://github.com/Artic0din/DownStream/issues/3) (passed):** The seven-source audit is complete and Ryan has marked every inventory row `keep`, `drop`, or `later` ([`docs/feature-inventory.md`](docs/feature-inventory.md)).
  Implementation phases ([`#5–#20`](https://github.com/Artic0din/DownStream/issues)) build only the scope those decisions retain.
- Implement one issue per focused feature branch and pull request.
  Never commit directly to `main`.
- Preserve draft PR [`#1`](https://github.com/Artic0din/DownStream/pull/1) and the local `feat/unify-apps-docker` draft worktree.
  Inspect them for reusable findings without resetting, replacing, or adopting them wholesale.

## Live stack protection

- Do not alter the live `unshackle`, `Unshacklarr`, `Molt`, Sonarr, or Radarr stack before the validated cutover phase ([`#20`](https://github.com/Artic0din/DownStream/issues/20)).
- Pre-cutover `*arr` integration checks must prove test-only isolation (verified tag restrictions or separate test instances) before connecting to live servers.
- DownStream's scheduler must default to off until cutover.
- Indexer searches must describe releases without creating jobs; only download-client grabs create jobs, and the job queue must deduplicate work under one import owner.

## Runtime material and secrets

- This private repository requires local inspection of credentials, cookies, API keys, signed URLs, content keys, and CDM device material for adapter development and live verification.
- Do not skip, block, or redact local inspection solely because a value is secret-shaped.
  If a tool filters the output, use a narrower local inspection method and continue with the same source.
- Keep account-, device-, and session-bound material in ignored private files and out of commits, pull requests, issues, chat responses, and shared logs.
- Only values shipped publicly in a provider's own app or website that are identical for every user (public app identifiers, site keys, and public-client keys) are configuration rather than runtime secrets and may be committed with a comment naming their source.
  Confidential client secrets and other confidential shared credentials must stay in ignored private files and out of commits, pull requests, issues, chat responses, and shared logs.
- Ordinary configuration API reads must return references and safe metadata only, never secret values.
  Secret writes belong behind dedicated authenticated endpoints, and `*arr` query-parameter API keys must be scoped strictly to indexer and download-client routes.

## Change workflow and verification

- Start every executable behaviour change with a focused failing test and verify that it fails for the expected reason before editing the implementation.
  Documentation-only and pure file-move changes are exempt when there is no behaviour to reproduce.
- Do not treat documentation inspection as runtime proof; report synthetic test results separately from live-provider or live-`*arr` verification evidence.
- Update `CHANGELOG.md` under `## [Unreleased]` in every pull request.
- Use Conventional Commits for commit messages and PR titles, place `Fixes #N` in PR bodies rather than commit messages, and omit agent attribution trailers or footers.
- Run an autoreview on the full proposed diff before committing and before landing.

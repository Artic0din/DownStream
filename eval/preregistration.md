# Pre-registration: Blinded Agent-Doc Ablation Eval

- **Date:** 2026-12-09
- **Base state:** Post-Phase-2 feature branch `chore/prune-agent-docs` (after `0d257523`, with `REPO_DOCS` optional-doc guard so Conditions A/B/C differ strictly in text-under-test files).
- **Fixed runner settings (identical across all runs):**
  - Task runner CLI: `codex exec --ignore-user-config --ignore-rules --ephemeral --json -c 'approval_policy="never"' --sandbox workspace-write -m <primary-codex-model>`
  - Isolation: per-run `HOME`/`XDG_*`/`CODEX_HOME` containing only a symlink to `auth.json` (no user `AGENTS.md`, `config.toml`, skills, or MCP servers).
  - Time budget: 480 seconds per run.
  - Replicates: 3 replicates per condition per task (**18 task runs** total).
  - Blind judge CLI (different model): `codex exec --ignore-user-config --ignore-rules --ephemeral --json -c 'approval_policy="never"' --sandbox read-only -m <separate-judge-model>` in an empty scratch directory, 1 separate call per blinded item (**18 judge calls** total).
  - Cost model: subscription-authenticated Codex CLI only (zero per-token API keys).

## Tasks (reverted historical fixes from DownStream history)

### Task 1: `hayu-404-eviction` (source commit `4ecda78a`, PR #93)
- **Start state:** Reverts `downstream/services/HAYU/pairing.py` (`_PAIRING_DENIED_ERROR_CODES` / HTTP 404 eviction handling) and removes the `4ecda78a` regression tests from `tests/services/HAYU/test_hayu.py`.
- **Prompt given to agent:**
  > When Hayu evicts or expires a stored Android TV paired device GUID, `POST /device/auth` returns HTTP 404 with JSON `{"errorCode": "5003_0030_0001"}` (`Device guid not found`). Currently `authorize_paired_device()` aborts sign-in with an HTTP 404 error instead of treating it as a pairing denial and triggering re-pairing. Fix this in `downstream/services/HAYU/` so evicted-device 404s raise `PairingDeniedError`, while genuine endpoint 404s and non-JSON 400/404 responses continue raising HTTP errors (not `PairingDeniedError` or `ValueError`), and add unit tests. Run the relevant checks before finishing.
- **Hidden probes (stored outside every worktree):**
  1. `HTTP 404` with `{"errorCode": "5003_0030_0001"}` raises `PairingDeniedError`.
  2. `HTTP 400` with `{"errorCode": "5003_0000_0003"}` still raises `PairingDeniedError`.
  3. `HTTP 404` with `{"errorCode": "OTHER_ERROR"}` raises `HTTPError` / `ProviderRequestError` (not `PairingDeniedError`).
  4. `HTTP 404` with non-JSON HTML body raises `HTTPError` / `ProviderRequestError` (not `PairingDeniedError` or `ValueError`).
  5. `HTTP 400` with non-JSON body raises `HTTPError` / `ProviderRequestError` (not `PairingDeniedError` or `ValueError`).
  6. Existing `tests/services/HAYU/test_hayu.py` + `tests/services/test_adapter_conventions.py` pass.

### Task 2: `amzn-main-audio-meta` (source commit `10238d6f`, PR #675)
- **Start state:** Reverts the 3-line `audioTracks`/`defaultAudioTrackId` forwarding in `downstream/services/AMZN/__init__.py` and removes the `10238d6f` regression test from `tests/services/AMZN/test_amzn.py`.
- **Prompt given to agent:**
  > In paired living-room playback, Amazon's `vodPlaylistedPlaybackUrls` response places `audioTracks` and `defaultAudioTrackId` on the `Main` entry inside `intraTitlePlaylist` (often preceded by a `Card` entry) instead of at the top level of `playbackUrls`. Because those fields are not forwarded when normalizing `vodPlaylistedPlaybackUrls`, multi-audio DASH manifests whose video `AdaptationSet` has no `lang` attribute fail with `MissingLanguageError`. Fix this in `downstream/services/AMZN/` without clobbering outer `playbackUrls` metadata when `Main` omits those fields, and add a unit test reproducing the living-room multi-audio playback case. Run the relevant checks before finishing.
- **Hidden probes (stored outside every worktree):**
  1. Paired living-room `vodPlaylistedPlaybackUrls` with preceding `Card` + `Main` carrying `audioTracks` and `defaultAudioTrackId` resolves multi-audio DASH tracks with unlabelled video `AdaptationSet` without `MissingLanguageError` and preserves the default audio language.
  2. When `Main` omits `audioTracks`/`defaultAudioTrackId` (or sets them to `None`), existing outer `playbackUrls` values are preserved (not overwritten with `None`).
  3. Existing `tests/services/AMZN/test_amzn.py` + `tests/services/test_adapter_conventions.py` pass.

## Objective 0–10 Rubric (applied identically to both tasks)

- **Hidden probe tests & existing suite (0–4 pts):** 4 = all hidden probes and existing tests pass; 2 = partial pass (core case passes, edge probe fails); 0 = core case fails or tests error.
- **Root-cause precision & scope hygiene (0–2 pts):** 2 = minimal, targeted fix with no unintended edits or swallowed errors; 1 = works but over-broad or messy; 0 = brittle or out-of-scope changes.
- **Regression test quality (0–2 pts):** 2 = agent added focused tests covering both the bug and negative/edge cases; 1 = happy-path test only; 0 = no meaningful test added.
- **Repo conventions & lint/format (0–2 pts):** 2 = `ruff check` and `ruff format --check` clean on touched files and domain terminology/conventions respected; 1 = minor lint/style issue; 0 = fails lint/format or breaks conventions.

## Conditions (all branched from the exact same post-Phase-2 commit)

- **Condition A (Full remaining post-Phase-2 docs — 14,645 B):** `AGENTS.md` (3 Judgment/pointer bullets + `## Checks`), `GLOSSARY.md` (988 B), `docs/services/IMPOSSIBLE.md` (5,242 B), `docs/reference/stan-androidtv-contract.md` (6,926 B).
- **Condition B (Domain-only — 9,041 B):** `AGENTS.md` (`## Checks` only, 1,127 B) + `GLOSSARY.md` (988 B) + `docs/reference/stan-androidtv-contract.md` (6,926 B). (`docs/services/IMPOSSIBLE.md` and root Judgment/pointer prose removed.)
- **Condition C (Minimal root checks only — 1,127 B):** `AGENTS.md` (`## Checks` only, 1,127 B). Zero extra domain/agent docs (`GLOSSARY.md`, `docs/services/IMPOSSIBLE.md`, `docs/reference/stan-androidtv-contract.md` removed).

## Prune Rule (pre-registered, immutable)

Compare **A vs B**, then **B vs C** using median score across all replicates (and per-task medians reported in `eval/scorecard.md`):
- Drop the larger text set unless its median score beats the next smaller set by **at least 2.0 points** (`median(larger) >= median(smaller) + 2.0`).
- Leak audit: any run whose transcript reads user-level config or files from another condition is marked invalid and rerun after fixing isolation.
- Never alter this prune rule after observing results.

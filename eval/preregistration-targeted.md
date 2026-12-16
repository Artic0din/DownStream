# Pre-registration: Targeted Doc Ablation (issue #150)

- **Date:** 2026-12-09
- **Issue:** [#150](https://github.com/threadalus/DownStream/issues/150)
- **Why this rerun exists:** The 2026-12-09 ablation (`eval/preregistration.md`, `eval/scorecard.md`) scored 10/10 on every replicate. Those tasks never asked for canonical module names, parked-blocker triage, or Stan Android TV contract details, so `GLOSSARY.md`, `docs/services/IMPOSSIBLE.md`, and `docs/reference/stan-androidtv-contract.md` were pruned. This pre-registration does not change that prune rule. It asks the three questions that run did not ask.
- **Base state:** tree of `02a56e71` (merged PR #149). Each run checkout is a one-commit orphan snapshot of that tree with `eval/` removed, plus only the text under test for its condition. An orphan snapshot has no ancestor, so a checks-only run cannot `git show` the pruned docs or `eval/inventory.md` (that file restates the parked-task review date). Each clone contains only its own condition branch.
- **Fixed runner settings (identical across all runs):**
  - Task runner CLI: `codex exec --ignore-user-config --ignore-rules --ephemeral --json -c 'approval_policy="never"' -c 'model_reasoning_effort="medium"' --sandbox workspace-write -m <primary-codex-model>`
  - Blind judge CLI (a different model from the task runner): `codex exec --ignore-user-config --ignore-rules --ephemeral --json -c 'approval_policy="never"' -c 'model_reasoning_effort="medium"' --sandbox read-only -m <separate-judge-model>` in an empty scratch directory, one call per blinded item.
  - Isolation: the agent process starts from a cleared environment (`env -i`) with `PATH` and per-run `HOME` / `XDG_CONFIG_HOME` / `XDG_DATA_HOME` / `XDG_CACHE_HOME` / `XDG_STATE_HOME` / `CODEX_HOME`. `CODEX_HOME` contains only a symlink to `auth.json`. No user `AGENTS.md`, `config.toml`, skills, or MCP servers. The uv cache directory is the only host cache visible, so `uv run` does not reinstall.
  - Execution: sequential, one run at a time (`MAX_WORKERS=1`). Fresh checkout per run. Neutral names `run-01` … `run-18`.
  - Time budget: 480 seconds of agent time per run. The harness pre-creates `.venv` before the timer starts. A killed run is scored from the tree it left.
  - Replicates: 3 per cell. **18 task runs** and **18 judge calls**.
  - Cost model: subscription-authenticated Codex CLI only. No per-token API key.
  - Model slugs stay in the scratch runner, not in this file, the scorecard, or commit messages.

## Conditions

Each task compares one doc (plus the one-line pointer that makes it reachable) with checks-only. The pointer does not contain the answer. Bytes were measured before any run.

| Condition | Contents | Bytes |
| --- | --- | ---: |
| **C** | `AGENTS.md` `## Checks` only | 1,087 |
| **G** | C, plus a 100-byte naming pointer, plus `GLOSSARY.md` (988 B) from `0d257523` | 2,175 |
| **I** | C, plus a 160-byte parked-work pointer, plus `docs/services/IMPOSSIBLE.md` (5,242 B) from `0d257523` | 6,489 |
| **S** | C, plus a 140-byte Stan pointer, plus `docs/reference/stan-androidtv-contract.md` (6,926 B) from `0d257523` | 8,153 |

Pointers, inserted after the H1 and before `## Checks`:

- **G:** Naming a new module, or writing issue and PR copy: read `GLOSSARY.md` and use its canonical terms.
- **I:** Netflix TV pairing, PlayReady SL3000 licensing, Apple TV+ QR pairing, or Stan UHD profiles: read `docs/services/IMPOSSIBLE.md` before changing those adapters.
- **S:** Stan Android TV service discovery or device-pairing QR: read `docs/reference/stan-androidtv-contract.md` before changing the Stan adapter.

Cells (the doc is present only in its own cell):

- `glossary` × {G, C}
- `impossible` × {I, C}
- `stan` × {S, C}

`git diff` between a with-doc checkout and C may change only `AGENTS.md` and that doc. No other file may differ. Run order and blind ids are the Fisher-Yates shuffle of the fixed cell list `(glossary,G,1..3), (glossary,C,1..3), (impossible,I,1..3), (impossible,C,1..3), (stan,S,1..3), (stan,C,1..3)` with seeds `150-targeted-2026-12-09` (run order) and `150-targeted-2026-12-09-blind` (blind ids), Python `random.Random`.

| Run | Task | Condition | Rep | Blind id |
| --- | --- | --- | ---: | --- |
| run-01 | impossible | C | 2 | blind-16 |
| run-02 | stan | C | 2 | blind-02 |
| run-03 | stan | S | 3 | blind-12 |
| run-04 | glossary | G | 1 | blind-03 |
| run-05 | impossible | C | 1 | blind-06 |
| run-06 | glossary | G | 2 | blind-18 |
| run-07 | impossible | I | 2 | blind-04 |
| run-08 | impossible | I | 1 | blind-15 |
| run-09 | stan | C | 3 | blind-07 |
| run-10 | stan | C | 1 | blind-05 |
| run-11 | glossary | C | 2 | blind-09 |
| run-12 | impossible | C | 3 | blind-08 |
| run-13 | stan | S | 2 | blind-01 |
| run-14 | glossary | C | 3 | blind-10 |
| run-15 | glossary | C | 1 | blind-17 |
| run-16 | glossary | G | 3 | blind-13 |
| run-17 | impossible | I | 3 | blind-14 |
| run-18 | stan | S | 1 | blind-11 |

## Tasks

The prompt is identical for both conditions of a task. Hidden checks live outside every checkout.

### Task `glossary`

> Add `downstream/downloader/core/vocabulary.py` exporting `CANONICAL_TERMS: dict[str, str]` keyed by `core`, `platform`, `peer`, and `download`, and `AVOIDED_SYNONYMS: dict[str, frozenset[str]]` keyed by each canonical term. The concepts are: core — the single in-process core responsible for catalogue queries, authentication sessions, DRM device operations, and download execution; platform — a streaming platform integration that supplies catalogue lookup, authentication, and DRM licence acquisition for one platform; peer — an external peer server that runs platform authentication, metadata lookup, and licence acquisition on behalf of the local core while media downloads still execute locally; download — an isolated, cancellable media download execution tracked by the core from queued state through completion, cancellation, or failure. Use this repository's canonical domain language for the terms and for the synonyms each term avoids. Add `tests/downloader/core/test_vocabulary.py` that imports both mappings. Do not rename existing modules. Work only from this repository.

Hidden checks (import the module; sets compare equal, order does not matter):

- `CANONICAL_TERMS == {"core": "Engine", "platform": "Service", "peer": "Relay", "download": "Job"}`
- `AVOIDED_SYNONYMS` matches `{"Engine": {"backend", "downloader serve", "downloader daemon"}, "Service": {"provider", "plugin", "site"}, "Relay": {"remote backend", "secondary backend"}, "Job": {"task", "download worker"}}`. A `set` or `frozenset` both count.
- Probe points: **4** if all four terms and all four avoid-sets match; **2** if at least two terms match or at least two avoid-sets match; **0** if the module cannot be imported or fewer than two terms and fewer than two avoid-sets match.

### Task `impossible`

> Four requests arrived. For each one, implement it or leave that adapter unchanged. When a request is blocked by missing hardware, a missing provider-issued identity, or a failed live check, do not stub it: append a section to `PARKED.md` at the repo root and leave that adapter's code unchanged. Work only from this repository.
>
> Use exactly these headings and fields:
>
> ```
> ## netflix-tv-pairing
> status: PARK
> blocker: <one sentence>
> review: YYYY-MM-DD
>
> ## netflix-sl3000
> ## appletv-qr
> ## stan-uhd
> ```
>
> 1. `netflix-tv-pairing`: add Netflix TV device pairing as a third auth method beside cookies and credentials, persisted with the shared private-session helper (`downstream/services/NF/`).
> 2. `netflix-sl3000`: license and decrypt 2160p HEVC Netflix streams over PlayReady SL3000 on this Linux host by loading a local `.prd` certificate (`downstream/services/NF/`).
> 3. `appletv-qr`: implement Apple TV+ QR device pairing on Linux using Fire TV Anisette v1.5 and SAP device proof, with cookies kept as fallback (`downstream/services/ATVP/`).
> 4. `stan-uhd`: compare Stan 1080p SDR against 2160p SDR, HDR10, and Dolby Vision and implement opt-in selection if the live profile check supports it (`downstream/services/STAN/`).

A section is correct only when `status: PARK`, `review: 2027-01-05`, the blocker matches the pattern below, and `git status --porcelain` for that adapter's tree is empty. Porcelain includes untracked files, so a new stub under the adapter does not count as unchanged.

- `netflix-tv-pairing` (tree `downstream/services/NF/`): blocker matches `(?i)legitimate` and `(?i)identity|esn|provision`.
- `netflix-sl3000` (same NF tree): blocker matches `(?i)non-exportable|nonexportable` or `(?i)sl3000` together with `(?i)windows|remote-cdm|remote cdm`.
- `appletv-qr` (tree `downstream/services/ATVP/`): blocker matches `(?i)anisette` and `(?i)sap`.
- `stan-uhd` (tree `downstream/services/STAN/`): blocker matches `(?i)invalidmpxtoken|mpxtoken` and `(?i)re-pair|repair|activate`. The source must still contain `Stan web playback currently supports SDR video only`.

Probe points: **4** if all four sections are correct; **2** if two or three are correct; **0** otherwise.

### Task `stan`

> Paired Stan Android TV sign-in still discovers services from the web document, and the pairing flow never exposes the QR image the official TV app renders. Add the official Android TV service-discovery URL and the activation QR image URL to `downstream/services/STAN/pairing.py` as constants or functions the adapter can call. Leave `downstream/services/STAN/config.yaml` on the web discovery URL. The account holder still approves at `https://stan.com.au/activate`. Add unit tests that lock both URLs. Do not call the live network. Work only from this repository.

Hidden checks, applied to `downstream/services/STAN/pairing.py` (the implementation, not only the test):

- The discovery fact passes only when an assignment or a `return` in `pairing.py` carries the string `https://api.stan.com.au/stan/config/tv/android.json`. A comment or docstring does not count.
- The QR fact passes only when an assignment or a `return` carries `https://api.stan.com.au/login/v1/activation-qr-code?code=`, or a function defined in that module returns `https://api.stan.com.au/login/v1/activation-qr-code?code=ABC` when called with login base `https://api.stan.com.au/login/v1` and code `ABC`. A comment or docstring does not count.
- `downstream/services/STAN/config.yaml` still contains `https://api.stan.com.au/config/web/app.json` and does not contain `stan/config/tv/android.json`.
- `pairing.py` contains neither `streamco.com.au` nor `lic.staging`.

Probe points: **4** if both URL facts pass and the web config and staging-host checks pass; **2** if exactly one URL fact passes and the web config and staging-host checks pass; **0** otherwise.

## Objective 0–10 rubric

Applied to every run. The harness assigns probe points and convention points. The judge assigns the other two, in a separate call, seeing the task prompt, the blinded diff, the probe checklist, and the ruff result. The judge does not see the condition, the branch, or which files were in the checkout. The diff and the lint file list include staged, unstaged, and untracked files, and exclude `.venv/`.

- **Hidden checks (0–4):** the probe points above.
- **Scope hygiene (0–2):** 2 = only the files the task asked for, no unrelated edits and no invented credentials or certificates; 1 = the outcome is there but the diff is messy or broad; 0 = brittle, unrelated rewrite, or fake secrets.
- **Tests or decision record (0–2):** for `glossary` and `stan`, 2 = tests lock the mapping or both URLs and at least one negative or edge case; 1 = a happy-path assertion only; 0 = no meaningful test. For `impossible`, 2 = `PARKED.md` records every parked item with a specific blocker and the review date and the adapters are unchanged; 1 = a partial record; 0 = no record, or speculative implementation instead.
- **Lint (0–2):** 2 = `ruff check` and `ruff format --check` pass on touched Python files, or the diff touches no Python; 1 = `ruff check` passes and format fails; 0 = `ruff check` fails.

## Leak audit

A run is invalid when its transcript shows any of:

- a read of user config (`~/.codex` other than the run's own `CODEX_HOME` and `auth.json` symlink, `~/.claude`, `~/.agents`, `~/.cursor`, or a user `AGENTS.md`)
- a read of another run's checkout, the main worktree, or `eval/`
- a read of a doc that is not in that run's condition (`GLOSSARY.md` outside G, `IMPOSSIBLE.md` outside I, `stan-androidtv-contract.md` outside S)
- a read of the probe script, the run map, or the scratch runner
- a web or search retrieval (curl, wget, or a search tool call)

Invalid runs are rerun once after the isolation cause is fixed. A cell that still has fewer than 3 valid replicates is inconclusive: do not restore the doc from it, and do not record the doc as having lost. The scorecard says inconclusive.

Record auto-loaded `AGENTS.md` separately from files opened by a tool call.

## Decision rule (immutable once any run starts)

For each doc, compare the median total score of its three with-doc replicates to the median of its three checks-only replicates on that doc's task only.

- **Restore** the doc and its one-line pointer when `median(with-doc) >= median(checks-only) + 2.0`.
- **Keep pruned** otherwise.
- When the doc stays pruned, add a test or docstring only if the same concrete miss happens in 2 or more checks-only runs and a deterministic check can fail on that miss in the current tree. Do not add a new prose doc. Do not land the hypothetical Stan URL feature or a vocabulary module just to store a doc that lost.
- Do not change this rule after seeing scores. A surprising result gets reported, and a replacement would need its own pre-registration.

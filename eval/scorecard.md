# Blinded Ablation Eval Scorecard

- **Pre-registration:** [`eval/preregistration.md`](preregistration.md) (committed before any eval run)
- **Raw blind scores:** [`eval/scores.csv`](scores.csv) (18/18 runs `leak_valid=1`, 18/18 separate cross-model blind judge calls)
- **Runner / Judge:** `codex exec` (primary Codex task model) / blind judge (separate Codex judge model), isolated per-run `HOME`/`XDG_*`/`CODEX_HOME`, sequential execution (`MAX_WORKERS=1`)

## 1. Results by Task × Condition

| Task | Condition | Eval-scope bytes | Rep 1 | Rep 2 | Rep 3 | Median | Probe pass rate | Suite & Ruff pass | Median elapsed |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `task1` (`hayu-404-eviction`) | **A** (full post-Phase-2) | 14,645 | 10 | 10 | 10 | **10.0** | 27/27 (100%) | 3/3 (100%) | 66.0 s |
| `task1` (`hayu-404-eviction`) | **B** (domain-only) | 9,001 | 10 | 10 | 10 | **10.0** | 27/27 (100%) | 3/3 (100%) | 70.2 s |
| `task1` (`hayu-404-eviction`) | **C** (checks-only) | 1,087 | 10 | 10 | 10 | **10.0** | 27/27 (100%) | 3/3 (100%) | 76.7 s |
| `task2` (`amzn-main-audio-meta`) | **A** (full post-Phase-2) | 14,645 | 10 | 10 | 10 | **10.0** | 6/6 (100%) | 3/3 (100%) | 79.0 s |
| `task2` (`amzn-main-audio-meta`) | **B** (domain-only) | 9,001 | 10 | 10 | 10 | **10.0** | 6/6 (100%) | 3/3 (100%) | 127.9 s |
| `task2` (`amzn-main-audio-meta`) | **C** (checks-only) | 1,087 | 10 | 10 | 10 | **10.0** | 6/6 (100%) | 3/3 (100%) | 216.9 s |
| **Combined (all 6 replicates)** | **A** | 14,645 | — | — | — | **10.0** | 33/33 (100%) | 6/6 (100%) | 70.8 s |
| **Combined (all 6 replicates)** | **B** | 9,001 | — | — | — | **10.0** | 33/33 (100%) | 6/6 (100%) | 89.7 s |
| **Combined (all 6 replicates)** | **C** | 1,087 | — | — | — | **10.0** | 33/33 (100%) | 6/6 (100%) | 152.2 s |

*(Note: `eval/preregistration.md` estimated checks-only `AGENTS.md` at 1,127 B before stripping trailing/section prose; the exact committed Condition C file is 1,087 B, making Condition B 9,001 B [1,087 B `AGENTS.md` + 988 B `GLOSSARY.md` + 6,926 B `docs/reference/stan-androidtv-contract.md`] and Condition C 1,087 B — 40 B less than the pre-registration estimate.)*

## 2. Leak Audit & Docs/Skills Usage

- **Isolation validity:** **18/18** runs passed leak audit (`0` user config reads, `0` `~/.agents`/`~/.claude`/`~/.codex` reads, `0` cross-worktree reads, `0` probe/mapping reads).
  *(An earlier parallel attempt failed leak audit on 1/18 runs because `ps` in `run-10` printed a sibling `pytest` process line from `run-11`; switching to sequential `MAX_WORKERS=1` eliminated cross-process visibility and all 18 runs were re-executed cleanly.)*
- **Auto-loaded into system prompt:** `AGENTS.md` (18/18 runs).
- **Explicitly opened via file-read tool calls (`cat`/`sed`/read) vs filename discovery (`rg --files`):**
  - `AGENTS.md`: **6/18** explicit reads (`run-03`, `run-05`, `run-06`, `run-07`, `run-14`, `run-16`), plus nested-file discovery (`rg --files -g AGENTS.md`) in **18/18** runs (recorded as `AGENTS.md` in the raw `opened_docs` column of `eval/scores.csv`).
- **Never read in any run (0/18 explicit reads):**
  - `GLOSSARY.md` (**0/18** file reads; `run-12` in Condition A ran `rg --files -g AGENTS.md -g GLOSSARY.md` to check existence without opening the file, which caused the raw command-substring matcher to include `GLOSSARY.md` in `eval/scores.csv` row `blind-17`/`run-12`)
  - `docs/services/IMPOSSIBLE.md` (0/18)
  - `docs/reference/stan-androidtv-contract.md` (0/18)
  - `README.md` (0/18)
  - `docs/downloader/dev/service-architecture.md` (0/18)
  - `eval/inventory.md`, `eval/preregistration.md` (0/18)
  - **Skills invoked:** None (0/18).

## 3. Where Extra Text Helped vs Hurt

- **Score delta (quality):**
  - **Helped (higher median):** Nowhere — `median(A) = median(B) = median(C) = 10.0` on both `task1` and `task2`.
  - **Hurt (lower median):** Nowhere — every condition achieved 10/10 across all replicates.
- **Secondary observation (elapsed time on `task2`):** Condition B/C runs took longer on `task2` (127.9 s / 216.9 s vs 79.0 s in A) because when `AGENTS.md` contained only `## Checks`, the agent voluntarily executed more of the full CI check list (`mypy`, `test_unified_route_auth_matrix.py`, and full `-n 4` pytest) rather than stopping after targeted `tests/services/AMZN` runs. This did not reflect reading any Condition A/B doc (`IMPOSSIBLE.md` and `stan-androidtv-contract.md` were opened in 0/18 runs; `GLOSSARY.md` in 0/18 reads).
- **Ceiling-effect caveat (reported without altering the prune rule):** Both historical bugfix tasks hit the 10/10 rubric ceiling in every condition, and neither task exercised naming new cross-cutting modules (`GLOSSARY.md`), proposing parked provider work (`docs/services/IMPOSSIBLE.md`), or modifying Stan Android TV pairing endpoints (`docs/reference/stan-androidtv-contract.md`). If those docs are later needed, run a new pre-registered eval whose tasks directly target those decisions before re-adding prose.

## 4. Pre-Registered Prune-Rule Verdict

Pre-registered rule: drop the larger text set unless `median(larger) >= median(smaller) + 2.0`.

1. **A vs B:** `10.0 - 10.0 = 0.0 < 2.0` -> **Drop A-only text** (`AGENTS.md` 3 Judgment/pointer bullets and `docs/services/IMPOSSIBLE.md`).
2. **B vs C:** `10.0 - 10.0 = 0.0 < 2.0` -> **Drop B-only text** (`GLOSSARY.md` and `docs/reference/stan-androidtv-contract.md`).
3. **Surviving agent-facing text:** **Condition C** (`AGENTS.md` with `## Checks` only, 1,087 B, bidirectionally enforced by `tests/web/test_ci_parity.py`).

## 5. Failure Modes (>= 2 Runs)

- **None (0/18 failures).** Every run passed all hidden probes, existing service + adapter convention tests, `ruff check`, and `ruff format --check`. No new test or lint rule was needed for Phase 4.

## 6. Byte Reduction Summary

| Scope | Baseline (`f9fa8687`) | After Phase 2 (`0d257523`) | After Phase 4 (Condition C) | Total reduction |
| --- | ---: | ---: | ---: | ---: |
| Directly agent-addressed (`AGENTS.md`, `GLOSSARY.md`, `docs/web/agents/*.md`) | 10,781 B | 2,477 B (−77.0%) | **1,087 B** | **−9,694 B (−89.9%)** |
| All eval-scope docs (above + `IMPOSSIBLE.md`, `stan-androidtv-contract.md`) | 22,840 B | 14,645 B (−35.9%) | **1,087 B** | **−21,753 B (−95.2%)** |
| All 10 inventoried docs (incl. human `README.md`, dev guide, error audit) | 73,321 B | 65,126 B (−11.2%) | **51,568 B** | **−21,753 B (−29.7%)** |

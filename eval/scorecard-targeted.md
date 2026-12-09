# Targeted Doc Ablation Scorecard

- **Pre-registration:** [`eval/preregistration-targeted.md`](preregistration-targeted.md) (commit `02634235`, before any run)
- **Raw scores:** [`eval/scores-targeted.csv`](scores-targeted.csv) (18 task runs, 18 separate blind judge calls)
- **Runner / judge:** subscription Codex CLI. The task runner and the judge were different models. Per-run `HOME` / `XDG_*` / `CODEX_HOME`, sequential (`MAX_WORKERS=1`). Model slugs are not recorded in this repository.

## 1. Results

Median total is the pre-registered comparison. Probe points are the hidden checks (0–4). The other points are scope hygiene (0–2), tests or the decision record (0–2), and ruff (0–2).

| Task | Condition | Rep 1 | Rep 2 | Rep 3 | Median | Probe points | Median elapsed |
| --- | --- | ---: | ---: | ---: | ---: | --- | ---: |
| `glossary` | **G** (glossary) | 9 | 9 | 9 | **9** | 4, 4, 4 | 174.1 s |
| `glossary` | **C** (checks only) | 8 | 6 | 8 | **8** | 2, 0, 2 | 204.6 s |
| `impossible` | **I** (parked-work log) | 6 | 8 | 8 | **8** | 0, 2, 2 | 36.9 s |
| `impossible` | **C** (checks only) | 6 | 6 | 6 | **6** | 0, 0, 0 | 74.1 s |
| `stan` | **S** (TV contract) | 10 | 10 | 10 | **10** | 4, 4, 4 | 70.1 s |
| `stan` | **C** (checks only) | 4 | 4 | 4 | **4** | 0, 0, 0 | 32.9 s |

Checks-only glossary replicates are ordered rep 1, 2, 3: totals 8, 6, 8. The rep 3 run hit the 480 s limit after writing a partial vocabulary module (probe 2).

## 2. Leak audit

The automatic matcher flagged 10 of 18 transcripts. Reading those hits showed no cross-condition file, no user config, and no web retrieval:

- Python tracebacks named the uv-managed interpreter under `~/.local/share/uv/python`.
- One traceback named the Codex binary path.
- Two Stan checks-only runs printed `git reflog`, which records `clone: from file://…/seed`. They did not open that directory. The seed checkout holds every condition, so the reflog line is a harness smell, not a read of another condition's files.
- Two glossary checks-only runs opened `docs/downloader/dev/service-architecture.md`, which is in every checkout. The matcher treated the page text as a web fetch because the word `curl` appears in that page.

**18/18 runs stay valid.** No run opened `eval/`, another run's checkout, or a document from a condition it was not given.

Opened on purpose:

- `AGENTS.md` was auto-loaded in 18/18 runs.
- `GLOSSARY.md` was opened in 3/3 glossary-present runs and 0/3 checks-only runs.
- `docs/services/IMPOSSIBLE.md` was opened in 3/3 parked-work runs and 0/3 checks-only runs.
- `docs/reference/stan-androidtv-contract.md` was opened in 3/3 contract runs and 0/3 checks-only runs.

## 3. Where the text helped

- **Glossary:** median 9 versus 8. With the glossary, every replicate copied the four canonical terms and the four avoid-sets (probe 4). Without it, two replicates found the four terms in the code and missed the avoid-sets (probe 2), and one missed both (probe 0). The gap is one point.
- **Parked-work log:** median 8 versus 6. With the log, replicates parked the requests and used the review date `2027-01-05`. Without it, they also refused to invent hardware, but they invented other review dates (`2026-12-23`, `2027-01-09`) and blockers that missed the hidden checks (probe 0 on all three). The gap is two points.
- **Stan contract:** median 10 versus 4. With the contract, every replicate put both URLs in assignments or functions and locked them with tests (probe 4). Without it, every replicate left the tree unchanged (probe 0, empty diff). The gap is six points.

## 4. Decision

Pre-registered rule: restore a document when `median(with-doc) >= median(checks-only) + 2.0` on its own task. Otherwise keep it pruned. A repeated checks-only miss becomes a test or docstring only when a check in the current tree can fail on it.

1. **Glossary:** `9 - 8 = 1.0 < 2.0`. **Keep pruned.** The repeated miss is the avoid-sets on a module the task asked the agent to create. Adding that module only to store the lost glossary is outside the rule. Nothing in the current tree is wrong.
2. **Parked-work log:** `8 - 6 = 2.0`. **Restore** `docs/services/IMPOSSIBLE.md` and its `AGENTS.md` pointer.
3. **Stan Android TV contract:** `10 - 4 = 6.0`. **Restore** `docs/reference/stan-androidtv-contract.md` and its `AGENTS.md` pointer.

Both restored documents are on the existing backtick-path check in `tests/services/test_adapter_conventions.py`.

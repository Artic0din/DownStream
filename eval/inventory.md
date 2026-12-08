# Agent-Facing Documentation Inventory

Baseline commit: `f9fa86875ee93de5347bb3959db2a9389b3571d0`
Baseline total bytes (all 10 scanned docs): **73,321 B**
Baseline directly agent-addressed bytes (`AGENTS.md`, `GLOSSARY.md`, `docs/web/agents/*.md`): **10,781 B**

| Path | File bytes | Claim (short) | Class | Action | Proof / Enforcement target |
| --- | ---: | --- | --- | --- | --- |
| `AGENTS.md:3-6` | 1,433 | Package layout (`downstream/downloader/`, `downstream/services/` 14 tags, `downstream/web/`) and entry points | Restates | Delete | `pyproject.toml:63-65`, `downstream/services/*/__init__.py` |
| `AGENTS.md:8` | (incl.) | Keep `.github/workflows/ci.yml` and `.forgejo/workflows/ci.yml` in parity | Restates | Delete | Already enforced by `tests/web/test_ci_parity.py:62-79` |
| `AGENTS.md:10-22` | (incl.) | `## Checks` list (11 commands; drifted — omitted unified server/container suite at `.github/workflows/ci.yml:100`) | Enforceable | Convert & keep synced | Bidirectional check in `tests/web/test_ci_parity.py:108`; keep `## Checks` synced |
| `GLOSSARY.md:1-21` | 988 | Canonical domain vocabulary (`Engine`, `Service`, `Relay`, `Job`) and avoided synonyms | Judgment | Keep for Phase 3 ablation | No deterministic check enforces prose naming across new modules/issues |
| `docs/web/agents/domain.md:1-51` | 2,042 | Generic instructions to read `GLOSSARY.md` and `docs/adr/` (0 repo refs) | Restates | Delete | Duplicates installed `domain-modeling` / `improve-codebase-architecture` skills |
| `docs/web/agents/issue-tracker.md:5-16,21-50` | 5,261 | `gh` CLI syntax recipes and `/wayfinder` / `/triage` conventions (0 repo refs) | Restates | Delete | `gh issue --help`, `gh pr --help`, external skill definitions |
| `docs/web/agents/issue-tracker.md:17` | (incl.) | False bulk-renamed fork note (`OwnzZzZ/DownStream`) | Restates (stale) | Delete | `git remote -v` (`Artic0din/DownStream` is not a fork of `OwnzZzZ/DownStream`) |
| `docs/web/agents/issue-tracker.md:19,35` | (incl.) | Public repo (`Artic0din/DownStream`): keep security findings in chat rather than public issues | Judgment | Fold 1 line into `AGENTS.md`, test in ablation | Cannot be enforced deterministically before `gh issue create` |
| `docs/web/agents/triage-labels.md:1-15` | 1,057 | 1:1 identity label mapping (`needs-triage` -> `needs-triage`, 0 repo refs) | Restates | Delete | Zero custom overrides |
| `docs/services/IMPOSSIBLE.md:1-68` | 5,133 | 5 parked external hardware/provider-blocked tasks (kill date `2027-01-05`) | Judgment | Keep for Phase 3 ablation | Prevents re-attempting blocked Stan UHD / Netflix SL3000 / Apple TV+ QR tasks |
| `docs/services/IMPOSSIBLE.md:14,27,40,53,66` | (incl.) | Pre-consolidation repo file paths (`STAN/__init__.py`, `NF/__init__.py`, `ATVP/__init__.py`, `docs/netflix-4k.md`) | Enforceable | Convert & fix paths | Extend `REPO_DOCS` and `BACKTICK_PATH_RE` in `tests/services/test_adapter_conventions.py` |
| `docs/reference/stan-androidtv-contract.md:1-138` | 6,926 | Reverse-engineered Stan Android TV 5.24.0 API contract mined from APK | Judgment | Keep in Condition B (domain-only), test in ablation | External provider contract not inferable from repo code |
| `docs/downloader/dev/service-architecture.md:1-619` | 37,874 | `Service` base class, `Title`, `Track`, config developer guide | Restates (human guide) | Leave human doc out of agent context | Typed signatures in `downstream/downloader/core/service.py`, enforced by `mypy` |
| `docs/web/error-message-audit.md:1-75` | 10,476 | Historical error-message rewrite checklist | Restates (historical) | Leave historical doc out of agent context | Enforced by `tests/web/` error-message regression tests |
| `README.md:1-40` | 2,131 | Human overview + 14-service Auth/CDM matrix | Restates (human doc) | Keep human README | Matrix already enforced by `tests/services/test_adapter_conventions.py:193` |

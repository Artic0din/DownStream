# DownStream

Netflix TV pairing, PlayReady SL3000 licensing, Apple TV+ QR pairing, Netflix playback-stop events, or Stan UHD profiles: read `docs/services/IMPOSSIBLE.md` before changing those adapters.

Stan Android TV service discovery or device-pairing QR: read `docs/reference/stan-androidtv-contract.md` before changing the Stan adapter.

## Checks

- `uv run ruff check conftest.py downstream tests tools`
- `uv run ruff format --check --exclude "*.md" conftest.py downstream tests tools`
- `uv run mypy downstream/downloader`
- `uv run bandit -q -c pyproject.toml -r conftest.py downstream tools --exclude '*/tests/*' --severity-level medium --confidence-level medium`
- `uv run python tools/ci/check_zero_residue.py`
- `uv build --wheel`
- `uv run python tools/ci/check_wheel_manifest.py`
- `uv run python tools/ci/verify_wheel_runtime.py`
- `uv run pytest -c pyproject.toml -n auto --dist loadfile tests/downloader tests/web tests/services --ignore=tests/web/beta -m "not live and not slow and not process" -q`
- `uv run pytest -c pyproject.toml tests/test_unified_route_auth_matrix.py tests/test_backup_secret_redaction.py tests/test_unified_in_process_runtime.py tests/test_container_packaging.py -q`
- `uv run pytest -c pyproject.toml tests/downloader -m "process" -q`
- `uv run pytest -c pyproject.toml -p no:asyncio -p no:aiohttp -n 2 --dist loadfile -o "pythonpath=. tests/web/beta" tests/web/beta -q`

## Agent skills

### Issue tracker

GitHub Issues (`Artic0din/DownStream`) via `gh`. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five canonical triage roles (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context (`GLOSSARY.md` and `docs/adr/` at the repo root, created lazily). See `docs/agents/domain.md`.

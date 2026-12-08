# DownStream

- Domain terms (`Engine`, `Service`, `Relay`, `Job`): read `GLOSSARY.md` before naming new modules or writing issue/PR copy.
- Parked provider blockers (Stan UHD, Netflix SL3000/pairing/MSL, Apple TV+ QR): check `docs/services/IMPOSSIBLE.md` before proposing work in those areas.
- Public repository (`Artic0din/DownStream`): report security findings in chat rather than opening public GitHub issues.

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

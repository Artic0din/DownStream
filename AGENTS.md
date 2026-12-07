# DownStream Repository Instructions

DownStream is a single-package Python application combining:
- `downstream/downloader/` — streaming downloader engine & CLI (`downstream-dl`)
- `downstream/services/` — 14 built-in streaming service adapters (`AMZN`, `ATVP`, `AUBC`, `BINGE`, `DSNP`, `HAYU`, `HMAX`, `NF`, `NINE`, `PMTP`, `SBS`, `SEVEN`, `STAN`, `TEN`) + `_common/`
- `downstream/web/` — web UI & Sonarr automation scheduler (`downstream`)

Keep `.github/workflows/ci.yml` and `.forgejo/workflows/ci.yml` in parity whenever changing checks.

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
- `uv run pytest -c pyproject.toml tests/downloader -m "process" -q`
- `uv run pytest -c pyproject.toml -p no:asyncio -p no:aiohttp -n 2 --dist loadfile -o "pythonpath=. tests/web/beta" tests/web/beta -q`

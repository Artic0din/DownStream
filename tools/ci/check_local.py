import shlex
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHECKS = (
    "uv run ruff check conftest.py downstream tests tools",
    'uv run ruff format --check --exclude "*.md" conftest.py downstream tests tools',
    "uv run mypy downstream/downloader",
    "uv run bandit -q -c pyproject.toml -r conftest.py downstream tools --exclude '*/tests/*' "
    "--severity-level medium --confidence-level medium",
    "uv run python tools/ci/check_zero_residue.py",
    "uv build --wheel",
    "uv run python tools/ci/check_wheel_manifest.py",
    "uv run python tools/ci/verify_wheel_runtime.py",
    "uv run --group test pytest -c pyproject.toml -n auto --dist loadfile "
    "tests/downloader tests/web tests/services "
    '--ignore=tests/web/beta -m "not live and not slow and not process" -q',
    "uv run --group test pytest -c pyproject.toml tests/test_unified_route_auth_matrix.py "
    "tests/test_backup_secret_redaction.py tests/test_unified_in_process_runtime.py "
    "tests/test_container_packaging.py -q",
    'uv run --group test pytest -c pyproject.toml tests/downloader -m "process" -q',
    "uv run --group test playwright install --only-shell chromium",
    "uv run --group test pytest -c pyproject.toml -p no:asyncio -p no:aiohttp -n 2 --dist loadfile "
    '-o "pythonpath=. tests/web/beta" tests/web/beta -q',
)


def main() -> None:
    for command in CHECKS:
        print(command, flush=True)
        subprocess.run(shlex.split(command), cwd=ROOT, check=True)


if __name__ == "__main__":
    main()

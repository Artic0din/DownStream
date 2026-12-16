import os
import shlex
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
STATIC_CHECKS = (
    "uv run ruff check conftest.py downstream tests tools",
    'uv run ruff format --check --exclude "*.md" conftest.py downstream tests tools',
    "uv run mypy downstream/downloader",
    "uv run bandit -q -c pyproject.toml -r conftest.py downstream tools --exclude '*/tests/*' "
    "--severity-level medium --confidence-level medium",
    "uv run python tools/ci/check_zero_residue.py",
)
TEST_CHECKS = (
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


def run(command: str, *extra: str) -> None:
    print(command, *extra, flush=True)
    subprocess.run(
        [*shlex.split(command), *extra], cwd=ROOT, check=True, env={**os.environ, "TZ": "Australia/Melbourne"}
    )


def main() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise SystemExit(f"Install FFmpeg and make sure {tool} is on PATH before running local checks.")

    for command in STATIC_CHECKS:
        run(command)
    with TemporaryDirectory(prefix="downstream-build-") as output:
        run("uv build --wheel", "--out-dir", output)
        (wheel,) = Path(output).glob("downstream-*.whl")
        run("uv run python tools/ci/check_wheel_manifest.py", str(wheel))
        run("uv run python tools/ci/verify_wheel_runtime.py", str(wheel))
    for command in TEST_CHECKS:
        run(command)


if __name__ == "__main__":
    main()

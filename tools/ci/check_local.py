from __future__ import annotations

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
    "uv run --group test pytest -c pyproject.toml tests/test_unified_in_process_runtime.py tests/test_container_packaging.py -q",
    'uv run --group test pytest -c pyproject.toml tests/downloader -m "process" -q',
    "uv run --group test playwright install --only-shell chromium",
    "uv run --group test pytest -c pyproject.toml -p no:asyncio -p no:aiohttp -n 2 --dist loadfile "
    '-o "pythonpath=. tests/web/beta" tests/web/beta -q',
)


def run(command: str, *extra: str, tz: str = "Australia/Melbourne", baseline: Path | None = None) -> None:
    env = {**os.environ, "TZ": tz}
    env.pop("DOWNSTREAM_BASELINE_OUT", None)
    if baseline is not None:
        env["DOWNSTREAM_BASELINE_OUT"] = str(baseline)
    print(f"TZ={tz}", command, *extra, flush=True)
    subprocess.run([*shlex.split(command), *extra], cwd=ROOT, check=True, env=env)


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
    run(
        "uv run --group test pytest -c pyproject.toml tests/test_unified_route_auth_matrix.py "
        "tests/test_backup_secret_redaction.py -q"
    )
    with TemporaryDirectory(prefix="downstream-baselines-") as output:
        directories = ("tests/downloader", "tests/web", "tests/services")
        unit_runs = (
            ("Australia/Melbourne", directories, Path(output) / "unit-forward-melbourne.json"),
            ("UTC", directories[::-1], Path(output) / "unit-reverse-utc.json"),
        )
        for tz, ordered_dirs, baseline in unit_runs:
            run(
                "uv run --group test pytest -c pyproject.toml -p tools.ci.baseline_plugin -n auto --dist loadfile "
                f"{' '.join(ordered_dirs)} --ignore=tests/web/beta "
                '-m "not live and not slow and not process" -q',
                tz=tz,
                baseline=baseline,
            )
        run("uv run python tools/ci/check_baseline_parity.py compare", *(str(path) for _, _, path in unit_runs))
    for command in TEST_CHECKS:
        run(command)


if __name__ == "__main__":
    main()

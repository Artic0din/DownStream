#!/usr/bin/env python3
"""Verify the built DownStream wheel contains all required assets and zero leaked dev/test files."""

from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

try:
    from tools.ci.constants import EXPECTED_SERVICES
except ModuleNotFoundError:
    from constants import EXPECTED_SERVICES  # type: ignore[import-not-found,no-redef]

_EXPECTED_SERVICE_SET = frozenset(EXPECTED_SERVICES)

REQUIRED_FILES = (
    "downstream/__init__.py",
    "downstream/downloader/downstream-example.yaml",
    "downstream/web/CHANGELOG.md",
    "downstream/web/static/index.html",
    "downstream/web/static/js/app.js",
    "downstream/web/static/css/app.css",
    "downstream/web/static/js/downloader.js",
    "downstream/web/static/css/downloader.css",
)

FORBIDDEN_PARTS = frozenset({"tests", "reference", "__pycache__", "EXAMPLE", "MUSIC_EXAMPLE", "_repos"})
FORBIDDEN_SUFFIXES = (".wvd", ".prd", ".pyc", ".pyo", ".DS_Store")


def check_wheel(wheel_path: Path) -> list[str]:
    errors: list[str] = []
    if not wheel_path.is_file():
        return [f"Wheel not found: {wheel_path}"]

    with zipfile.ZipFile(wheel_path) as zf:
        names = set(zf.namelist())

    for required in REQUIRED_FILES:
        if required not in names:
            errors.append(f"Missing required file in wheel: {required}")

    for tag in sorted(EXPECTED_SERVICES):
        for rel in (f"downstream/services/{tag}/__init__.py", f"downstream/services/{tag}/config.yaml"):
            if rel not in names:
                errors.append(f"Missing service asset in wheel: {rel}")

    discovered_service_dirs = {
        parts[2]
        for name in names
        if len(parts := name.split("/")) >= 4
        and parts[0] == "downstream"
        and parts[1] == "services"
        and not parts[2].startswith("_")
    }
    if discovered_service_dirs != _EXPECTED_SERVICE_SET:
        errors.append(
            f"Unexpected service directories in wheel: got {sorted(discovered_service_dirs)}, "
            f"expected {sorted(EXPECTED_SERVICES)}"
        )

    static_files = [n for n in names if n.startswith("downstream/web/static/")]
    if len(static_files) < 10:
        errors.append(f"Expected >= 10 files under downstream/web/static/, found {len(static_files)}")

    for name in sorted(names):
        parts = set(name.split("/"))
        bad_parts = parts & FORBIDDEN_PARTS
        if bad_parts:
            errors.append(f"Forbidden path segment {sorted(bad_parts)} in wheel entry: {name}")
        if name.endswith(FORBIDDEN_SUFFIXES) or Path(name).name.startswith(".env"):
            errors.append(f"Forbidden file leaked into wheel: {name}")

    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", nargs="?", help="Path to built .whl file (default: sole wheel in dist/)")
    args = parser.parse_args()

    if args.wheel:
        wheel_path = Path(args.wheel)
    else:
        wheels = sorted(Path("dist").glob("downstream-*.whl"))
        if len(wheels) != 1:
            print(
                f"Expected exactly 1 wheel in dist/, found {len(wheels)}: {[str(w) for w in wheels]}", file=sys.stderr
            )
            return 1
        wheel_path = wheels[0]

    errors = check_wheel(wheel_path)
    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1

    with zipfile.ZipFile(wheel_path) as zf:
        total = len(zf.namelist())
    print(
        f"OK: {wheel_path.name} ({total} files, {len(EXPECTED_SERVICES)} services with config.yaml, "
        "static assets + CHANGELOG.md, 0 leaks)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Verify the built DownStream wheel contains all required assets and zero leaked dev/test files."""

from __future__ import annotations

import argparse
import json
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
    "downstream/web/dist/index.html",
    "downstream/web/dist/manifest.json",
    "downstream/web/dist/THIRD_PARTY_LICENSES.txt",
    "downstream/web/static/wordmark.svg",
    "downstream/web/static/sw.js",
    "downstream/web/static/manifest.webmanifest",
    "downstream/web/static/i18n/en.json",
)

FORBIDDEN_PARTS = frozenset({"tests", "reference", "__pycache__", "EXAMPLE", "MUSIC_EXAMPLE", "_repos", "node_modules"})
FORBIDDEN_SUFFIXES = (".wvd", ".prd", ".pyc", ".pyo", ".DS_Store")


def check_wheel(wheel_path: Path) -> list[str]:
    errors: list[str] = []
    if not wheel_path.is_file():
        return [f"Wheel not found: {wheel_path}"]

    with zipfile.ZipFile(wheel_path) as zf:
        names = set(zf.namelist())
        manifest_raw = (
            zf.read("downstream/web/dist/manifest.json").decode("utf-8")
            if "downstream/web/dist/manifest.json" in names
            else None
        )
        licenses_raw = (
            zf.read("downstream/web/dist/THIRD_PARTY_LICENSES.txt").decode("utf-8")
            if "downstream/web/dist/THIRD_PARTY_LICENSES.txt" in names
            else None
        )

    for required in REQUIRED_FILES:
        if required not in names:
            errors.append(f"Missing required file in wheel: {required}")

    if licenses_raw is not None and not licenses_raw.strip():
        errors.append("Bundled THIRD_PARTY_LICENSES.txt in wheel is empty")

    if manifest_raw is not None:
        try:
            manifest = json.loads(manifest_raw)
        except json.JSONDecodeError as exc:
            errors.append(f"Invalid downstream/web/dist/manifest.json in wheel: {exc}")
            manifest = None
        if isinstance(manifest, dict):
            if "index.html" not in manifest:
                errors.append("downstream/web/dist/manifest.json is missing entry 'index.html'")
            for key, entry in manifest.items():
                if key.startswith("/") or (isinstance(entry, dict) and str(entry.get("src", "")).startswith("/")):
                    errors.append(f"Host-absolute path leaked into manifest.json: {key}")
                if not isinstance(entry, dict):
                    errors.append(f"Non-object manifest entry for {key!r}")
                    continue
                files_to_check: list[str] = []
                if isinstance(entry.get("file"), str):
                    files_to_check.append(entry["file"])
                for field in ("css", "assets"):
                    vals = entry.get(field)
                    if isinstance(vals, list):
                        files_to_check.extend(v for v in vals if isinstance(v, str))
                for rel in files_to_check:
                    member = f"downstream/web/dist/{rel}"
                    if member not in names:
                        errors.append(f"Manifest dependency missing from wheel: {member}")
                for dep_field in ("imports", "dynamicImports"):
                    deps = entry.get(dep_field)
                    if isinstance(deps, list):
                        for dep in deps:
                            if not isinstance(dep, str) or dep not in manifest:
                                errors.append(f"Manifest {dep_field} target missing for {key!r}: {dep!r}")
        elif manifest is not None:
            errors.append("downstream/web/dist/manifest.json must be a JSON object")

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

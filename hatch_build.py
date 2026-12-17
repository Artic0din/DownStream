"""Hatchling build hook for DownStream's Vite frontend bundle."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

_SKIP_DIRS = frozenset({"node_modules", "dist", ".vite", "__pycache__"})
_REQUIRED_DIST_FILES = ("index.html", "manifest.json", "THIRD_PARTY_LICENSES.txt")


def validate_dist(dist_dir: Path) -> None:
    """Verify downstream/web/dist contains index.html, manifest.json, licenses, and full asset closure."""
    for name in _REQUIRED_DIST_FILES:
        target = dist_dir / name
        if not target.is_file() or target.stat().st_size == 0:
            raise RuntimeError(f"Built frontend file {target} is missing or empty. Run: pnpm --dir frontend build")

    manifest_path = dist_dir / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Built frontend manifest {manifest_path} is unreadable ({exc}). Run: pnpm --dir frontend build"
        ) from exc

    if not isinstance(manifest, dict) or "index.html" not in manifest:
        raise RuntimeError(
            f"Built frontend manifest {manifest_path} is missing the index.html entry. Run: pnpm --dir frontend build"
        )

    assets_root = (dist_dir / "assets").resolve()
    referenced_files: set[str] = set()
    for key, entry in manifest.items():
        if not isinstance(entry, dict):
            raise RuntimeError(f"Invalid manifest entry for {key!r} in {manifest_path}")
        file_rel = entry.get("file")
        if isinstance(file_rel, str):
            referenced_files.add(file_rel)
        for field in ("css", "assets"):
            values = entry.get(field)
            if isinstance(values, list):
                for item in values:
                    if isinstance(item, str):
                        referenced_files.add(item)
        for dep_field in ("imports", "dynamicImports"):
            deps = entry.get(dep_field)
            if isinstance(deps, list):
                for dep in deps:
                    if not isinstance(dep, str) or dep not in manifest:
                        raise RuntimeError(
                            f"Built frontend manifest {manifest_path} references missing {dep_field} target {dep!r}"
                        )

    if not referenced_files:
        raise RuntimeError(f"Built frontend manifest {manifest_path} lists no emitted assets.")

    for rel in sorted(referenced_files):
        resolved = (dist_dir / rel).resolve()
        if resolved.parent != assets_root or not resolved.is_file():
            raise RuntimeError(
                f"Built frontend asset {rel} listed in {manifest_path} is missing. Run: pnpm --dir frontend build"
            )


def _source_inputs(root: Path) -> list[Path]:
    inputs: list[Path] = []
    frontend_dir = root / "frontend"
    if frontend_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(frontend_dir):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            dp = Path(dirpath)
            for fname in filenames:
                if fname.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx")):
                    continue
                inputs.append(dp / fname)
    for static_sub in ("js", "css"):
        sub_dir = root / "downstream" / "web" / "static" / static_sub
        if sub_dir.is_dir():
            inputs.extend(p for p in sub_dir.rglob("*") if p.is_file())
    return inputs


def _is_dist_stale(root: Path, dist_dir: Path) -> bool:
    try:
        validate_dist(dist_dir)
    except RuntimeError:
        return True
    manifest_mtime = (dist_dir / "manifest.json").stat().st_mtime_ns
    for src in _source_inputs(root):
        try:
            if src.stat().st_mtime_ns > manifest_mtime:
                return True
        except OSError:
            return True
    return False


class CustomBuildHook(BuildHookInterface):
    """Build or validate Vite frontend assets for sdist and wheel targets."""

    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        if version == "editable":
            return

        root = Path(self.root)
        dist_dir = root / "downstream" / "web" / "dist"
        frontend_dir = root / "frontend"

        # Inside an extracted sdist or Docker builder stage, frontend/ is absent: reuse verified prebuilt dist/.
        if not (frontend_dir / "package.json").is_file():
            validate_dist(dist_dir)
            return

        if os.environ.get("DOWNSTREAM_SKIP_FRONTEND_BUILD") == "1" or not _is_dist_stale(root, dist_dir):
            validate_dist(dist_dir)
            return

        pnpm = shutil.which("pnpm")
        if pnpm is None:
            raise RuntimeError(
                "pnpm is required to build DownStream's frontend from a source checkout. "
                "Install Node 26 and pnpm 12.29.0, then run: "
                "pnpm --dir frontend install --frozen-lockfile && pnpm --dir frontend build"
            )

        if not (frontend_dir / "node_modules").is_dir():
            subprocess.run(
                [pnpm, "--dir", str(frontend_dir), "install", "--frozen-lockfile"],
                cwd=root,
                check=True,
            )
        subprocess.run(
            [pnpm, "--dir", str(frontend_dir), "run", "build"],
            cwd=root,
            check=True,
        )
        validate_dist(dist_dir)

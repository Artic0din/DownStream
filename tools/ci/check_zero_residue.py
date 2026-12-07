#!/usr/bin/env python3
"""CI zero-residue scanner: fail on leftover legacy package/brand identifiers outside the narrow allowlist."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SCAN_EXTENSIONS = frozenset({".py", ".js", ".html", ".css", ".json", ".yaml", ".yml", ".toml"})

# Match legacy project names anywhere (`unshackle`, `unshacklarr`) or `molt` as an identifier/word
# (avoids false positives on English words like "molten").
RESIDUE_PATTERN = re.compile(r"(unshacklarr|unshackle|(?<![A-Za-z0-9])molt(?![A-Za-z0-9]))", re.IGNORECASE)

# Explicit narrow file allowlist (legal, changelogs, reserved migration module, Phase 2 baseline, scanner itself).
ALLOWLISTED_FILES = frozenset(
    {
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
        "CHANGELOG.md",
        "CHANGELOG-downloader.md",
        "OLD-CHANGELOG-downloader.md",
        "CHANGELOG-services.md",
        "downstream/migration.py",
        "tools/ci/phase2-test-baseline.json",
        "tools/ci/check_zero_residue.py",
    }
)

# Narrow line-level allowlist for pinned upstream third-party dependencies that live under github.com/unshackle-dl.
ALLOWLISTED_LINE_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "pyproject.toml": (re.compile(r"github\.com/unshackle-dl/mediaexport"),),
}


def tracked_files() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    paths: list[Path] = []
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode("utf-8")
        path = ROOT / rel
        if path.is_file() and path.suffix.lower() in SCAN_EXTENSIONS:
            paths.append(path)
    # Also scan untracked non-ignored files in case checks run before git add
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    seen = set(paths)
    for raw in untracked.stdout.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode("utf-8")
        path = ROOT / rel
        if path.is_file() and path.suffix.lower() in SCAN_EXTENSIONS and path not in seen:
            paths.append(path)
            seen.add(path)
    return sorted(paths)


def scan() -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for path in tracked_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in ALLOWLISTED_FILES:
            continue
        if RESIDUE_PATTERN.search(rel):
            hits.append((rel, 0, f"filename contains legacy identifier: {rel}"))
        line_allow = ALLOWLISTED_LINE_PATTERNS.get(rel, ())
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if not RESIDUE_PATTERN.search(line):
                continue
            if any(pat.search(line) for pat in line_allow):
                continue
            hits.append((rel, lineno, line.strip()[:140]))
    return hits


def main() -> int:
    hits = scan()
    if hits:
        print(f"FAIL: Found {len(hits)} leftover legacy identifier reference(s):", file=sys.stderr)
        for rel, lineno, snippet in hits[:100]:
            print(f"  {rel}:{lineno}: {snippet}", file=sys.stderr)
        if len(hits) > 100:
            print(f"  ... and {len(hits) - 100} more", file=sys.stderr)
        return 1
    print("OK: Zero leftover legacy identifiers found outside the explicit allowlist.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

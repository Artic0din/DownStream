#!/usr/bin/env python3
"""Promote the smoke-tested digest to one release version or advance latest on main."""

import os
import re
import subprocess
import sys
import time

IMAGETOOLS = ("docker", "buildx", "imagetools")
REVISION = '{{index .Image.Config.Labels "org.opencontainers.image.revision"}}'
ATTEMPTS = 3
TIMEOUT = 60  # seconds for each registry call


def can_advance(latest: str, candidate: str) -> bool:
    try:
        lookup = subprocess.run(
            [*IMAGETOOLS, "inspect", "--format", REVISION, latest], capture_output=True, text=True, timeout=TIMEOUT
        )
    except subprocess.TimeoutExpired:
        sys.exit(f"Cannot inspect {latest}. The registry did not answer in {TIMEOUT} seconds. Rerun the job.")
    if lookup.returncode:
        # Only an absent tag permits the first publish. An unreadable tag might already be newer.
        if lookup.stderr.strip() == f"ERROR: {latest}: not found":
            return True
        sys.exit(f"Cannot inspect {latest}. Check registry access before publishing again.")

    current = lookup.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", current):
        sys.exit(f"Cannot update {latest}. Check its org.opencontainers.image.revision label.")

    # If one commit descends from the other, their merge base is the older commit.
    base = subprocess.run(["git", "merge-base", current, candidate], stdout=subprocess.PIPE, text=True)
    if base.returncode:
        sys.exit(f"Cannot compare {latest} with {candidate}. Check the history of both commits.")
    ancestor = base.stdout.strip()
    if ancestor == current:
        return True
    if ancestor == candidate:
        return False
    sys.exit(f"Cannot advance {latest}. Check why {current} and {candidate} have diverged.")


def promote(image: str, digest: str) -> None:
    if os.environ["CI_MODE"] == "main":
        tag = f"{image}:latest"
        if not can_advance(tag, os.environ["CIRCLE_SHA1"]):
            print(f"Kept {tag} at its newer revision.")
            return
    else:
        tag = f"{image}:{os.environ['CIRCLE_TAG'].removeprefix('v')}"

    source = f"{image}@{digest}"
    for attempt in range(1, ATTEMPTS + 1):
        try:
            subprocess.run(
                [*IMAGETOOLS, "create", "--prefer-index=false", "--tag", tag, source], check=True, timeout=TIMEOUT
            )
            actual = subprocess.check_output(
                [*IMAGETOOLS, "inspect", "--format", "{{.Manifest.Digest}}", tag], text=True, timeout=TIMEOUT
            ).strip()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            print(f"Attempt {attempt} for {tag} failed. {error}", file=sys.stderr)
        else:
            if actual == digest:
                print(f"Published {tag} at {digest}")
                return
            print(f"Digest mismatch for {tag}: expected {digest}, got {actual}", file=sys.stderr)
        if attempt < ATTEMPTS:
            time.sleep(1)
    sys.exit(f"Failed to verify {tag} after {ATTEMPTS} attempts. Check the registry and rerun the job.")


if __name__ == "__main__":
    promote(*sys.argv[1:])

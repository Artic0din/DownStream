"""Create a private Disney+ session file through the device-pairing flow.

Disney+ requires an interactive login (emailed code or device pairing) that
unattended workers cannot complete on every run. This bootstrap performs the
device-pairing login once and stores the resulting account refresh token in a
private 0600 file; the adapter then refreshes it silently on later runs.

Run from the repository root on any machine with a terminal:

    uv run python -m DSNP.bootstrap --output ~/.config/unshackle/dsnp-session.json

A code is shown during pairing; approve it at https://www.disneyplus.com/begin
while signed in. The output file is always written with mode 0600 outside
this repository, and the refresh token inside it is never printed.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def run_pairing(config: dict) -> None:
    """Drive the real adapter through device pairing; it stores the session."""
    import requests
    import yaml

    from . import DSNP

    config_path = Path(__file__).with_name("config.yaml")
    merged = {**yaml.safe_load(config_path.read_text(encoding="utf-8")), **config}
    instance = object.__new__(DSNP)
    instance.config = merged
    instance.session = requests.Session()
    instance._playback = {}
    instance._authorization = ""
    instance._device_authorization = ""
    instance.authenticate()


def main(argv: list[str] | None = None, *, runner=run_pairing) -> int:
    parser = argparse.ArgumentParser(
        prog="dsnp-session-bootstrap",
        description="Create a private Disney+ session file through device pairing.",
    )
    parser.add_argument("--output", required=True, help="destination session_file path, outside this repository")
    parser.add_argument("--force", action="store_true", help="replace an existing session file")
    args = parser.parse_args(argv)

    target = Path(args.output).expanduser()
    if REPOSITORY_ROOT in target.resolve().parents or target.resolve() == REPOSITORY_ROOT:
        raise SystemExit("The session file must live outside this repository")
    if target.is_symlink():
        raise SystemExit("Refusing to write through a symbolic link")
    if target.exists():
        if not args.force:
            raise SystemExit("The session file already exists; pass --force to replace it")
        # A forced bootstrap must pair a fresh account; leaving the file in place
        # would make the adapter refresh the existing session instead of pairing.
        target.unlink()

    runner({"session_file": str(target)})

    if not target.exists():
        raise SystemExit("Pairing finished without storing a session; no file was written")

    print(f"Disney+ session stored at {target} (mode 0600).")
    print("Point services.DSNP.session_file at this path in your private unshackle configuration.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

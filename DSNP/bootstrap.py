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
import json
import logging
import os
import sys
import uuid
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
    # Service.__init__ is bypassed above, so provide the attributes it would
    # set that the pairing path touches: wait_for_approval reads self.log and
    # self._input_bridge.
    instance.log = logging.getLogger(DSNP.__name__)
    instance._input_bridge = None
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

    # The destination's parent may not exist on a first run; the lock file and
    # the temporary pairing target both live there.
    target.parent.mkdir(parents=True, exist_ok=True)
    # Serialize the existence check, pairing, and replacement per output path so
    # concurrent bootstraps (including separate processes) cannot interleave.
    lock_path = target.with_name(target.name + ".lock")
    try:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise SystemExit(f"Another bootstrap holds {lock_path}; if a previous run was interrupted, delete it")
    os.close(lock_fd)
    try:
        if target.exists() and not args.force:
            raise SystemExit("The session file already exists; pass --force to replace it")

        # Pair against a private temporary sibling: a forced bootstrap must not
        # refresh the existing session, and the old session stays usable until a
        # new one is fully stored. The destination is replaced atomically.
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            # The pairing code reaches the user through the adapter's log:
            # core's show_notice is inert without a registered handler, and the
            # root logger defaults to WARNING, so make INFO visible.
            logging.basicConfig(level=logging.INFO, format="%(message)s")
            runner({"session_file": str(temporary)})
            if not temporary.exists():
                raise SystemExit("Pairing finished without storing a session; no file was written")
            if not _valid_session(temporary):
                raise SystemExit("Pairing finished without storing a valid session; keeping the existing one")
            os.chmod(temporary, 0o600)
            os.replace(temporary, target)
        finally:
            if temporary.exists():
                temporary.unlink()
    finally:
        lock_path.unlink(missing_ok=True)

    print(f"Disney+ session stored at {target} (mode 0600).")
    print("Point services.DSNP.session_file at this path in your private unshackle configuration.")
    return 0


def _valid_session(path: Path) -> bool:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(state, dict) and isinstance(state.get("refresh_token"), str) and bool(state["refresh_token"])


if __name__ == "__main__":
    sys.exit(main())

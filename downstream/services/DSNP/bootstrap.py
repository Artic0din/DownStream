"""Create a private Disney+ session file through the device-pairing flow.

Disney+ requires an interactive login (emailed code or device pairing) that
unattended workers cannot complete on every run. This bootstrap performs the
device-pairing login once and stores the resulting account refresh token in a
private 0600 file; the adapter then refreshes it silently on later runs.

Run from the repository root on any machine with a terminal:

    uv run python -m DSNP.bootstrap --output ~/.config/downstream/dsnp-session.json

A code is shown during pairing; approve it at https://www.disneyplus.com/begin
while signed in. The output file is always written with mode 0600 outside
this repository, and the refresh token inside it is never printed.
"""

from __future__ import annotations

import argparse
import logging
import os
import stat
import sys
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from downstream.services._common.session_files import SessionFileBusyError, SessionStore

from .auth import DsnpAuth

# Bounded so a stuck lock holder cannot stall a finished pairing for the shared 31-minute default.
PUBLISH_LOCK_WAIT_SECONDS = 60.0
T = TypeVar("T")


def _wait_for_approval(
    message: str,
    check: Callable[[], T | None],
    *,
    timeout: float,
    interval: float = 3.0,
    url: str | None = None,
    code: str | None = None,
    expires_at: datetime | None = None,
) -> T:
    """Display a transient approval notice in the terminal and poll until approved or timed out."""
    from downstream.downloader.core.approval import ApprovalNotice, format_approval_expiry
    from downstream.downloader.core.console import show_approval

    logging.getLogger("DSNP").info("Waiting for device approval")
    show_approval(ApprovalNotice(message, url, code, format_approval_expiry(expires_at)))
    deadline = time.monotonic() + timeout
    try:
        while True:
            result = check()
            if result is not None:
                return result
            if time.monotonic() + interval >= deadline:
                raise TimeoutError(f"No approval within {timeout:.0f}s")
            time.sleep(interval)
    finally:
        show_approval(None)


def run_pairing(config: dict) -> None:
    """Drive Disney+ device pairing directly through DsnpAuth; it stores the session."""
    import yaml
    from downstream.downloader.core.service import Service

    config_path = Path(__file__).with_name("config.yaml")
    merged = {**yaml.safe_load(config_path.read_text(encoding="utf-8")), **config}
    session_file = merged.get("session_file")
    if not isinstance(session_file, (str, Path)) or not session_file:
        raise ValueError("Configure services.DSNP.session_file before pairing DSNP")
    session = Service.get_session()
    try:
        auth = DsnpAuth(
            session,
            merged,
            SessionStore.for_path(session_file, provider="DSNP", recover_corrupt=True),
            wait_for_approval=_wait_for_approval,
        )
        auth.authenticate()
    finally:
        session.close()


def main(argv: list[str] | None = None, *, runner=run_pairing) -> int:
    parser = argparse.ArgumentParser(
        prog="dsnp-session-bootstrap",
        description="Create a private Disney+ session file through device pairing.",
    )
    parser.add_argument("--output", required=True, help="destination session_file path, outside this repository")
    parser.add_argument("--force", action="store_true", help="replace an existing session file")
    args = parser.parse_args(argv)

    expanded = Path(args.output).expanduser()
    target = expanded if expanded.is_absolute() else Path.cwd() / expanded
    try:
        target_store = SessionStore.for_path(target, provider="DSNP")
    except ValueError as error:
        raise SystemExit(str(error)) from None
    if target.is_symlink():
        raise SystemExit("Refusing to write through a symbolic link")

    _run_bootstrap(target, target_store, args.force, runner)

    print(f"Disney+ session stored at {target} (mode 0600).")
    print("Point services.DSNP.session_file at this path in your private downstream configuration.")
    return 0


def _run_bootstrap(target: Path, target_store: SessionStore, force: bool, runner) -> None:
    """Pair against a temporary sibling, then publish it under the shared path lock."""
    try:
        # Checked before pairing so a refused run wastes no approval, and again
        # under the lock below because another run may create the file meanwhile.
        if target.exists() and not force:
            raise SystemExit("The session file already exists; pass --force to replace it")
        target_store.validate_existing()

        # Pair against a private temporary sibling: a forced bootstrap must not
        # refresh the existing session, and the old session stays usable until a
        # new one is fully stored. The destination is replaced atomically.
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        temporary_lock = temporary.with_name(f"{temporary.name}.lock")
        try:
            # Progress such as "Waiting for device approval" is logged at INFO;
            # the root logger defaults to WARNING, so make INFO visible.
            logging.basicConfig(level=logging.INFO, format="%(message)s")
            runner({"session_file": str(temporary)})
            if not temporary.exists():
                raise SystemExit("Pairing finished without storing a session; no file was written")
            try:
                temporary_stat = temporary.lstat()
                if not stat.S_ISREG(temporary_stat.st_mode) or temporary.is_symlink():
                    raise OSError
                os.chmod(temporary, 0o600, follow_symlinks=False)
            except OSError:
                raise SystemExit("Pairing finished without storing a valid session; keeping the existing one") from None
            state = _read_valid_session(temporary)
            if state is None:
                raise SystemExit("Pairing finished without storing a valid session; keeping the existing one")
            try:
                with target_store.lock(timeout=PUBLISH_LOCK_WAIT_SECONDS):
                    if target.exists() and not force:
                        raise SystemExit("The session file already exists; pass --force to replace it")
                    target_store.write(state, strict=True)
            except SessionFileBusyError:
                raise SystemExit(f"Another bootstrap holds {target}; retry when it finishes") from None
        finally:
            temporary.unlink(missing_ok=True)
            temporary_lock.unlink(missing_ok=True)
    except ValueError as error:
        raise SystemExit(str(error)) from None


def _read_valid_session(path: Path) -> dict[str, object] | None:
    try:
        state = SessionStore.for_path(path, provider="DSNP").read(from_disk=True)
    except (OSError, ValueError):
        return None
    if state is not None and isinstance(state.get("refresh_token"), str) and state["refresh_token"]:
        return state
    return None


if __name__ == "__main__":
    sys.exit(main())

"""Import a captured Binge browser session into a private 0600 session file.

The adapter renews the imported token on every run, so one successful import
seeds a self-sustaining private session. Capture a fresh token shortly before
importing: sign in at https://binge.com.au, open the browser developer tools
network panel, filter for ``indazn``, and copy the ``Authorization`` header
value and the ``x-dazn-device`` header value from any API request.

Run from the repository root:

    uv run python -m BINGE.bootstrap --output ~/.config/unshackle/binge-session.json

The token and device values are prompted for with hidden input, are never
printed, and the output file is always created with mode 0600 outside this
repository.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import stat
import sys
import uuid
import warnings
from pathlib import Path
from typing import Callable

from . import _session_file_lock

REFRESH_ENDPOINT = "https://ott-authz-bff-prod.ar.indazn.com/v5/RefreshAccessToken"
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
# The import runs by hand and prints nothing while it waits, so it stays short.
IMPORT_LOCK_WAIT_SECONDS = 60.0


def _renew_token(session: object, token: str, device_id: str) -> str:
    """Prove the captured pair is live and return a freshly renewed token."""
    response = session.post(
        REFRESH_ENDPOINT,
        json={"DeviceId": device_id},
        headers={
            "Authorization": f"Bearer {token}",
            "X-BRAND": "binge",
            "x-correlation-id": str(uuid.uuid4()),
            "x-dazn-device": device_id,
        },
        timeout=30,
    )
    if response.status_code != 200:
        raise SystemExit("Binge rejected the captured token; capture a fresh one and import it promptly")
    try:
        renewed = response.json()["AuthToken"]["Token"]
    except (TypeError, KeyError, ValueError):
        raise SystemExit("Binge returned an unexpected refresh response") from None
    if not isinstance(renewed, str) or not renewed:
        raise SystemExit("Binge returned an unexpected refresh response")
    return renewed


def _remove_only_if_ours(directory_fd: int, final_name: str, final_fd: int) -> None:
    """Unlink the fallback destination only while it is still the file we created.

    A concurrent ``--force`` import can replace the destination after our write
    fails; comparing device and inode keeps us from deleting its session file.
    """
    try:
        current = os.stat(final_name, dir_fd=directory_fd)
        ours = os.fstat(final_fd)
    except OSError:
        return
    if (current.st_dev, current.st_ino) == (ours.st_dev, ours.st_ino):
        os.unlink(final_name, dir_fd=directory_fd)


def _install_without_clobber(directory_fd: int, temporary_name: str, final_name: str, state: dict) -> None:
    """Atomically install the session file without overwriting an existing one."""
    try:
        os.link(temporary_name, final_name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        return
    except FileExistsError:
        raise SystemExit("The session file already exists; pass --force to replace it") from None
    except OSError:
        # Filesystems without hard-link support (SMB, some FUSE mounts): fall
        # back to an exclusive create, which is also an atomic no-clobber.
        pass
    try:
        final_fd = os.open(final_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd)
    except FileExistsError:
        raise SystemExit("The session file already exists; pass --force to replace it") from None
    try:
        # A restrictive umask can strip the mode bits given at creation time.
        os.fchmod(final_fd, 0o600)
        # One fully buffered write keeps the window where a concurrent reader
        # could observe an empty destination as small as the filesystem allows
        # without rename-without-clobber support.
        payload = json.dumps(state).encode()
        view = memoryview(payload)
        while view:
            written = os.write(final_fd, view)
            view = view[written:]
        os.fsync(final_fd)
    except BaseException:
        _remove_only_if_ours(directory_fd, final_name, final_fd)
        raise
    finally:
        os.close(final_fd)


def _write_session_file(path: Path, *, renew: Callable[[], str], device_id: str, force: bool) -> None:
    # Pin the destination directory and run every step relative to its
    # descriptor: swapping path.parent for a symlink after validation cannot
    # redirect the token into another directory (such as the repository).
    # O_PATH needs only search permission, so use it where the platform has it.
    directory_fd = os.open(path.parent, getattr(os, "O_PATH", os.O_RDONLY) | getattr(os, "O_DIRECTORY", 0))
    # A fixed-length temporary name stays under the 255-byte component limit no
    # matter how long the destination basename is.
    temporary_name = f".session-{uuid.uuid4().hex}.tmp"
    try:
        file_descriptor = os.open(temporary_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd)
        installed = False
        try:
            os.fchmod(file_descriptor, 0o600)
            with os.fdopen(file_descriptor, "w", encoding="utf-8") as temporary_file:
                # Renewal invalidates the captured token, so it runs only once
                # the output is known to be writable.
                state = {"device_id": device_id, "token": renew()}
                json.dump(state, temporary_file)
                # The rotated token exists nowhere else: make it durable before it is installed.
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
            if force:
                os.replace(temporary_name, path.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
                installed = True
            else:
                _install_without_clobber(directory_fd, temporary_name, path.name, state)
        finally:
            if not installed:
                try:
                    os.unlink(temporary_name, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass
    finally:
        os.close(directory_fd)


def _validate_target(target: Path) -> None:
    if REPOSITORY_ROOT in target.resolve().parents or target.resolve() == REPOSITORY_ROOT:
        raise SystemExit("The session file must live outside this repository")
    if target.is_symlink():
        raise SystemExit("Refusing to write through a symbolic link")


def main(
    argv: list[str] | None = None,
    *,
    session: object | None = None,
    prompt: Callable[[str], str] | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="binge-session-import",
        description="Import a captured Binge browser session into a private 0600 session file.",
    )
    parser.add_argument("--output", required=True, help="destination session_file path, outside this repository")
    parser.add_argument("--force", action="store_true", help="replace an existing session file")
    args = parser.parse_args(argv)

    target = Path(args.output).expanduser()
    _validate_target(target)
    if target.exists() and not args.force:
        raise SystemExit("The session file already exists; pass --force to replace it")
    target.parent.mkdir(parents=True, exist_ok=True)

    hidden = prompt or getpass.getpass
    try:
        with warnings.catch_warnings():
            # getpass falls back to echoed input when the terminal cannot hide it;
            # a bearer token must never appear on screen, so treat that as fatal.
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = hidden("Authorization Bearer token (input hidden): ").strip()
            if token.lower().startswith("bearer "):
                token = token[7:].strip()
            device_id = hidden("x-dazn-device value (input hidden): ").strip()
    except getpass.GetPassWarning:
        raise SystemExit("Hidden input is unavailable; aborting session import") from None
    if not token or not device_id:
        raise SystemExit("Both the bearer token and the device value are required")

    # The prompts above take real time; re-validate in case the output directory
    # was swapped for a symlink while input was being entered.
    _validate_target(target)

    if session is None:
        from . import BINGE

        session = BINGE.get_session()
    # A running adapter may be rotating this session file; take its lock.
    lock = _session_file_lock(target)
    if not lock.acquire(timeout=IMPORT_LOCK_WAIT_SECONDS):
        raise SystemExit(f"Another run is using {target.name}; retry when it finishes")
    try:
        _write_session_file(
            target,
            renew=lambda: _renew_token(session, token, device_id),
            device_id=device_id,
            force=args.force,
        )
    finally:
        lock.release()

    mode = stat.S_IMODE(target.stat().st_mode)
    print(f"Binge session imported to {target} (mode {mode:03o}).")
    print("Point services.BINGE.session_file at this path in your private unshackle configuration.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

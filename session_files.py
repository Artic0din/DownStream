from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def exclusive_session_lock(session_path: Path) -> Generator[None, None, None]:
    session_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = session_path.with_name(f"{session_path.name}.lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def write_private_json(session_path: Path, state: Mapping[str, object]) -> None:
    session_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{session_path.name}.", dir=session_path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        session_file = os.fdopen(descriptor, "w", encoding="utf-8")
        descriptor = -1
        with session_file:
            json.dump(state, session_file, separators=(",", ":"), sort_keys=True)
            session_file.write("\n")
            session_file.flush()
            os.fsync(session_file.fileno())
        os.replace(temporary_name, session_path)
        try:
            directory_descriptor = os.open(session_path.parent, os.O_RDONLY | os.O_DIRECTORY)
        except PermissionError:
            # Write-and-search-only directories permit the replace but cannot be opened read-only for fsync.
            return
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except BaseException:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise

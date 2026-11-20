"""Atomic 0600 locked session-file storage outside git, rejecting symlinks and unsafe permissions."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any


class UnsafeSessionFileError(ValueError):
    """Raised when a session file is a symlink, non-regular file, or readable by group/other."""


def _assert_safe_session_file(path: Path) -> None:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise UnsafeSessionFileError(f"Unsafe session file type: {path.name}")
    if st.st_uid != os.geteuid() or bool(stat.S_IMODE(st.st_mode) & 0o077):
        raise UnsafeSessionFileError(f"Unsafe session file permissions: {path.name}")


@contextmanager
def lock_session_file(session_path: Path) -> Iterator[None]:
    """Acquire an exclusive advisory lock alongside `session_path`."""
    session_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = session_path.with_name(f"{session_path.name}.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def read_session_json(session_path: Path) -> dict[str, Any]:
    """Read a validated 0600 regular JSON session file."""
    if not session_path.exists() and not session_path.is_symlink():
        return {}
    _assert_safe_session_file(session_path)
    with lock_session_file(session_path):
        _assert_safe_session_file(session_path)
        data = json.loads(session_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Session JSON must be an object")
        return data


def write_session_json(session_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write a JSON session file with strict 0600 permissions."""
    session_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_session_file(session_path):
        if session_path.exists() or session_path.is_symlink():
            _assert_safe_session_file(session_path)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{session_path.name}.", dir=str(session_path.parent))
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(dict(payload), fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, session_path)
            os.chmod(session_path, 0o600)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

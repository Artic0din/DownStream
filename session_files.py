from __future__ import annotations

import fcntl
import json
import logging
import os
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol, cast


# Existing shared-lock callers can hold the transaction for SBS's 30-minute approval window.
SESSION_LOCK_TIMEOUT_SECONDS = 1_860.0
SESSION_LOCK_POLL_SECONDS = 0.05


class SessionFileBusyError(ValueError):
    """Another process held a private session transaction past its deadline."""


class UnsafeSessionFileError(ValueError):
    """A private session path is a symlink, not a regular file, or not owner-only."""


def _is_unsafe_session_stat(file_stat: os.stat_result) -> bool:
    return (
        not stat.S_ISREG(file_stat.st_mode)
        or file_stat.st_uid != os.geteuid()
        or bool(stat.S_IMODE(file_stat.st_mode) & 0o077)
    )


class _ActivityBridge(Protocol):
    def ensure_active(self) -> None: ...


def ensure_user_active(bridge: _ActivityBridge) -> None:
    """Raise only when an interactive run has been cancelled.

    The API serves list and search requests with NoUserBridge, which raises from
    ensure_active() by design: a request with no user cannot be cancelled, so its
    answer is not a cancellation signal.
    """
    if type(bridge).__name__ == "NoUserBridge":
        return
    bridge.ensure_active()


def ensure_user_present(bridge: _ActivityBridge | None) -> None:
    """Raise the core's no-user error before a pairing step contacts the provider.

    A request served by NoUserBridge cannot show a pairing code, so asking the
    provider for one would only leave an unused device registration behind.
    """
    if bridge is None:
        return
    if type(bridge).__name__ == "NoUserBridge":
        bridge.ensure_active()
    elif getattr(getattr(bridge, "status", None), "name", None) == "AUTHENTICATED":
        # After login the core's bridge refuses a new approval, so a mid-run re-pair cannot be shown.
        raise RuntimeError("Remote session is no longer active")


class _StatusBridge(Protocol):
    @property
    def status(self) -> object: ...

    def ensure_active(self) -> None: ...


def publish_observation_unless_logged_in(
    publish: Callable[..., None], bridge: _StatusBridge | None, observation: object
) -> None:
    """Publish an authentication observation, dropping one the bridge refuses after login.

    shortcut: the core's bridge refuses every observation once authenticate() returns, so services
    that report state while listing titles or recovering a session would crash in a remote session.
    Drop those; the correct fix is for the fork's bridge to accept post-login observations.
    A cancelled or failed session still raises.
    """
    try:
        publish(observation)
    except RuntimeError:
        if bridge is None or getattr(bridge.status, "name", None) != "AUTHENTICATED":
            raise
        bridge.ensure_active()


class SessionFileLockError(OSError):
    """The private session lock could not be opened or acquired."""


def _canonical_session_path(session_path: Path) -> Path:
    path = Path(session_path)
    return path.parent.resolve(strict=False) / path.name


class SessionFileLock:
    """Re-entrant thread and process lock for one private session file."""

    def __init__(self, session_path: Path, lock_suffix: str = ".lock") -> None:
        self._session_path = _canonical_session_path(session_path)
        self._lock_path = self._session_path.with_name(f"{self._session_path.name}{lock_suffix}")
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._descriptor: int | None = None

    def acquire(self, timeout: float = -1, check_active: Callable[[], None] | None = None) -> bool:
        """Acquire the lock, checking cancellation while a competing run holds it."""
        wait = SESSION_LOCK_TIMEOUT_SECONDS if timeout < 0 else max(timeout, 0)
        deadline = time.monotonic() + wait
        if not self._acquire_thread(deadline, check_active):
            if timeout >= 0:
                return False
            raise self._busy_error()
        try:
            if self._depth == 0:
                try:
                    descriptor = self._acquire_process(deadline, check_active)
                except OSError as error:
                    raise SessionFileLockError(
                        f"Could not acquire private session lock for {self._session_path.name}"
                    ) from error
                if descriptor is None:
                    if timeout >= 0:
                        self._thread_lock.release()
                        return False
                    raise self._busy_error()
                self._descriptor = descriptor
            self._depth += 1
            return True
        except BaseException:
            self._thread_lock.release()
            raise

    def release(self) -> None:
        if self._depth <= 0:
            raise RuntimeError("Private session lock is not held")
        self._depth -= 1
        if self._depth == 0 and self._descriptor is not None:
            os.close(self._descriptor)
            self._descriptor = None
        self._thread_lock.release()

    def __enter__(self) -> SessionFileLock:
        self.acquire()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.release()

    def _acquire_thread(self, deadline: float, check_active: Callable[[], None] | None) -> bool:
        while True:
            if check_active is not None:
                check_active()
            remaining = deadline - time.monotonic()
            if self._thread_lock.acquire(timeout=max(0, min(SESSION_LOCK_POLL_SECONDS, remaining))):
                return True
            if remaining <= 0:
                return False

    def _acquire_process(self, deadline: float, check_active: Callable[[], None] | None) -> int | None:
        self._session_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(
            self._lock_path,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            file_stat = os.fstat(descriptor)
            if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_uid != os.geteuid():
                raise ValueError(f"Private session lock must be a regular owner-only file: {self._lock_path}")
            if stat.S_IMODE(file_stat.st_mode) != 0o600:
                os.fchmod(descriptor, 0o600)
            while True:
                if check_active is not None:
                    check_active()
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return descriptor
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        os.close(descriptor)
                        return None
                    time.sleep(min(SESSION_LOCK_POLL_SECONDS, remaining))
        except BaseException:
            os.close(descriptor)
            raise

    def _busy_error(self) -> SessionFileBusyError:
        return SessionFileBusyError(f"Another run is using {self._session_path.name}; retry when it finishes")


_session_locks: dict[tuple[str, str], SessionFileLock] = {}
_session_locks_guard = threading.Lock()


def session_file_lock(session_path: Path, lock_suffix: str = ".lock") -> SessionFileLock:
    """Return the process-local lock coordinating one canonical session path."""
    canonical_path = str(_canonical_session_path(session_path))
    key = (canonical_path, lock_suffix)
    with _session_locks_guard:
        return _session_locks.setdefault(key, SessionFileLock(Path(canonical_path), lock_suffix))


@contextmanager
def exclusive_session_lock(
    session_path: Path,
    timeout: float = -1,
    check_active: Callable[[], None] | None = None,
    lock_suffix: str = ".lock",
) -> Generator[None, None, None]:
    lock = session_file_lock(session_path, lock_suffix)
    if not lock.acquire(timeout=timeout, check_active=check_active):
        raise SessionFileBusyError(f"Another run is using {session_path.name}; retry when it finishes")
    try:
        yield
    finally:
        lock.release()


def read_private_json(session_path: Path) -> dict[str, object] | None:
    """Read one owner-only regular JSON file without following a path race."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        descriptor = os.open(session_path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        # An owner-only file that cannot be opened (for example mode 000) is unreadable, not unsafe.
        try:
            unsafe = _is_unsafe_session_stat(os.lstat(session_path))
        except OSError:
            unsafe = True
        error_type = UnsafeSessionFileError if unsafe else ValueError
        raise error_type(f"Private session must be a regular owner-only file: {session_path}") from error
    try:
        if _is_unsafe_session_stat(os.fstat(descriptor)):
            raise UnsafeSessionFileError(f"Private session must be a regular owner-only file: {session_path}")
        session_file = os.fdopen(descriptor, "r", encoding="utf-8")
        descriptor = -1
        with session_file:
            state = json.load(session_file)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Private session must contain valid JSON: {session_path}") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if not isinstance(state, dict) or not all(isinstance(key, str) for key in state):
        raise ValueError(f"Private session must contain a JSON object: {session_path}")
    return cast(dict[str, object], state)


def write_private_json(session_path: Path, state: Mapping[str, object]) -> None:
    session_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        existing = session_path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(existing.st_mode) or existing.st_uid != os.geteuid():
            raise ValueError(f"Private session must be a regular owner-only file: {session_path}")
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


def write_private_json_or_warn(session_path: Path, state: Mapping[str, object], *, service: str) -> bool:
    """Store a renewed session; a failed write logs one warning and the run continues.

    The renewed token is already in memory, so only a disk error (OSError) is
    downgraded. An unsafe session file (ValueError) still raises.
    A failure after the file was replaced (the directory sync) still reports success:
    callers keep a state they believe is unsaved in memory and skip the file.
    """
    try:
        write_private_json(session_path, state)
    except OSError as error:
        try:
            if read_private_json(session_path) == dict(state):
                return True
        except (OSError, ValueError):
            pass
        logging.getLogger(service).warning(
            "%s session could not be stored; this run continues, and the next run renews the saved session or re-pairs: %s",
            service,
            error,
        )
        return False
    return True


_REPOSITORY_ROOT = Path(__file__).resolve().parent


def ensure_outside_repository(session_path: Path, message: str) -> None:
    """Raise ValueError(message) when the session path resolves inside this repository.

    A token file in the working tree is one `git add -A` away from being committed.
    """
    if session_path.resolve(strict=False).is_relative_to(_REPOSITORY_ROOT):
        raise ValueError(message)

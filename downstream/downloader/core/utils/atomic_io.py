"""Shared atomic file I/O, inode-aware file stamps, and cross-platform re-entrant file locks.

One deep module for durable writes, stat-based cache invalidation, and thread+process locking
across the Engine, web scheduler, and Service adapters.
"""

from __future__ import annotations

import errno
import os
import secrets
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

__all__ = [
    "FSYNC_UNSUPPORTED_ERRNOS",
    "FileStamp",
    "PRIVATE",
    "PosixLockBackend",
    "exclusive_file_lock",
    "file_stamp",
    "fsync_directory",
    "fsync_fd",
    "fsync_file",
    "lock_fd",
    "shared_or_private",
    "unlock_fd",
    "write_atomic",
]

PRIVATE = 0o600  # owner-only permissions for anything holding secrets
FSYNC_UNSUPPORTED_ERRNOS: frozenset[int] = frozenset({errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP})
WINDOWS_LOCK_RETRY_SECONDS = 0.05
WINDOWS_REPLACE_ATTEMPTS = 6
DEFAULT_LOCK_POLL_SECONDS = 0.05

FileStamp = tuple[int, int, int, int]
PosixLockBackend = Literal["lockf", "flock"]


def file_stamp(path: Path | str) -> FileStamp:
    """Cache key for a file on disk: includes inode and device so same-tick atomic replaces invalidate."""
    st = Path(path).stat()
    return (st.st_mtime_ns, st.st_size, st.st_ino, st.st_dev)


def shared_or_private(folder: Path) -> int:
    """For a secret in a folder shared by group (setgid and group-writable, as a Samba share of
    DownStream's config is): its group too, never other users; elsewhere its owner only."""
    return 0o660 if folder.stat().st_mode & 0o2020 == 0o2020 else PRIVATE


def fsync_fd(fd: int, *, ignore_errnos: Collection[int] = FSYNC_UNSUPPORTED_ERRNOS) -> None:
    """Fsync an open file or directory descriptor, excusing filesystems that do not support sync."""
    try:
        os.fsync(fd)
    except OSError as error:
        if error.errno not in ignore_errnos:
            raise


def fsync_directory(directory: Path, *, ignore_errnos: Collection[int] = ()) -> None:
    """Sync a directory entry after an atomic rename on POSIX; no-op on Windows or write-only dirs."""
    if os.name == "nt" or not hasattr(os, "O_DIRECTORY"):
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
    try:
        directory_fd = os.open(directory, flags)
    except PermissionError:
        # Write-and-search-only directories permit the replace but cannot be opened read-only for fsync.
        return
    try:
        fsync_fd(directory_fd, ignore_errnos=ignore_errnos)
    finally:
        os.close(directory_fd)


def fsync_file(
    path: Path,
    *,
    ignore_errnos: Collection[int] = FSYNC_UNSUPPORTED_ERRNOS,
) -> None:
    """Flush a regular file to disk, excusing missing/unopenable paths and unsupported filesystems."""
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            fsync_fd(fd, ignore_errnos=ignore_errnos)
        finally:
            os.close(fd)
    except (FileNotFoundError, PermissionError):
        return


def write_atomic(
    path: Path | str,
    content: bytes | str,
    mode: int | None = None,
    *,
    sync_dir: bool = False,
    opener: Callable[[Path], int] | None = None,
) -> None:
    """Write ``content`` whole or not at all next to ``path``, then swap it in via ``os.replace``.

    ``mode`` sets the exact permissions; ``None`` keeps an existing file's mode or defaults to ``PRIVATE``.
    Set ``sync_dir=True`` to also fsync the parent directory entry after the rename on POSIX.
    ``opener`` creates the temporary file exclusively and returns a read-write descriptor, for
    permissions that must be set at creation (a Windows DACL); ``FileExistsError`` tries another name.
    """
    target = Path(path)
    if mode is None:
        try:
            mode = stat.S_IMODE(target.stat().st_mode)
        except FileNotFoundError:
            mode = PRIVATE
    data = content.encode("utf-8") if isinstance(content, str) else content
    target.parent.mkdir(parents=True, exist_ok=True)
    if opener is None:
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    else:
        fd, tmp = _create_temp(target, opener)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        handle = os.fdopen(fd, "wb")
        fd = -1
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if not hasattr(os, "fchmod"):
            os.chmod(tmp, mode)
        _replace_atomic(tmp, target)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    if sync_dir:
        fsync_directory(target.parent)


def _create_temp(target: Path, opener: Callable[[Path], int]) -> tuple[int, str]:
    for _ in range(100):
        candidate = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
        try:
            return opener(candidate), str(candidate)
        except FileExistsError:
            continue
    raise FileExistsError(errno.EEXIST, "No unused temporary file name", str(target.parent))


def _replace_atomic(src: str, dst: Path) -> None:
    if sys.platform != "win32":
        os.replace(src, dst)
        return
    # Windows rejects os.replace with PermissionError while a concurrent reader holds dst open.
    for attempt in range(WINDOWS_REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == WINDOWS_REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(0.01 * (attempt + 1))


def lock_fd(fd: int, *, blocking: bool = True, posix_backend: PosixLockBackend = "lockf") -> bool:
    """Acquire an exclusive OS lock on ``fd`` (POSIX ``fcntl.lockf`` or ``fcntl.flock``, Windows ``msvcrt``).

    Returns ``True`` once held, or ``False`` when ``blocking=False`` and another process holds it.
    Runtime platform dispatch ensures tests that emulate Windows without ``fcntl`` exercise the
    ``msvcrt`` path without needing to reload this module.
    """
    if sys.platform == "win32":
        import msvcrt

        if blocking:
            while True:
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
                    return True
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EDEADLK):
                        raise
                    time.sleep(WINDOWS_LOCK_RETRY_SECONDS)
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            return True
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EDEADLK):
                return False
            raise

    import fcntl

    lock_fn = fcntl.flock if posix_backend == "flock" else fcntl.lockf
    if blocking:
        lock_fn(fd, fcntl.LOCK_EX)
        return True
    try:
        lock_fn(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as error:
        # POSIX lockf(3) may report contention as either EAGAIN or EACCES (PermissionError in Python).
        if error.errno in (errno.EACCES, errno.EAGAIN):
            return False
        raise


def unlock_fd(fd: int, *, posix_backend: PosixLockBackend = "lockf") -> None:
    """Release an exclusive OS lock on ``fd``."""
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        return

    import fcntl

    lock_fn = fcntl.flock if posix_backend == "flock" else fcntl.lockf
    lock_fn(fd, fcntl.LOCK_UN)


def _canonical_lock_path(lock_path: Path | str) -> Path:
    path = Path(lock_path)
    return path.parent.resolve(strict=False) / path.name


class _ReentrantFileLock:
    """Re-entrant in-process + cross-process exclusive lock for one canonical lock file."""

    def __init__(self, lock_path: Path, posix_backend: PosixLockBackend) -> None:
        self._lock_path = lock_path
        self._posix_backend = posix_backend
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._descriptor: int | None = None

    def acquire(
        self,
        *,
        timeout: float | None,
        poll_interval: float,
        check_active: Callable[[], None] | None,
        mode: int,
        dir_mode: int | None,
        validate_fd: Callable[[int], None] | None,
        on_busy: Callable[[], BaseException] | None,
        on_lock_error: Callable[[OSError], BaseException] | None,
        opener: Callable[[Path], int] | None = None,
    ) -> None:
        deadline = None if timeout is None else time.monotonic() + max(timeout, 0.0)
        if not self._acquire_thread(deadline, poll_interval, check_active):
            raise self._busy_error(on_busy)
        try:
            if self._depth == 0:
                try:
                    descriptor = self._acquire_process(
                        deadline=deadline,
                        poll_interval=poll_interval,
                        check_active=check_active,
                        mode=mode,
                        dir_mode=dir_mode,
                        validate_fd=validate_fd,
                        opener=opener,
                    )
                except OSError as error:
                    if on_lock_error is not None:
                        raise on_lock_error(error) from error
                    raise
                if descriptor is None:
                    raise self._busy_error(on_busy)
                self._descriptor = descriptor
            self._depth += 1
        except BaseException:
            self._thread_lock.release()
            raise

    def release(self) -> None:
        if self._depth <= 0:
            raise RuntimeError("File lock is not held")
        self._depth -= 1
        descriptor: int | None = None
        if self._depth == 0:
            descriptor, self._descriptor = self._descriptor, None
        try:
            if descriptor is not None:
                try:
                    unlock_fd(descriptor, posix_backend=self._posix_backend)
                finally:
                    os.close(descriptor)
        finally:
            self._thread_lock.release()

    def _acquire_thread(
        self,
        deadline: float | None,
        poll_interval: float,
        check_active: Callable[[], None] | None,
    ) -> bool:
        if deadline is None and check_active is None:
            self._thread_lock.acquire()
            return True
        while True:
            if check_active is not None:
                check_active()
            if deadline is None:
                wait = poll_interval
            else:
                remaining = deadline - time.monotonic()
                wait = max(0.0, min(poll_interval, remaining))
            if self._thread_lock.acquire(timeout=wait):
                return True
            if deadline is not None and deadline - time.monotonic() <= 0:
                return False

    def _acquire_process(
        self,
        *,
        deadline: float | None,
        poll_interval: float,
        check_active: Callable[[], None] | None,
        mode: int,
        dir_mode: int | None,
        validate_fd: Callable[[int], None] | None,
        opener: Callable[[Path], int] | None = None,
    ) -> int | None:
        if dir_mode is None:
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        else:
            self._lock_path.parent.mkdir(mode=dir_mode, parents=True, exist_ok=True)
        if opener is None:
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            descriptor = os.open(self._lock_path, flags, mode)
        else:
            descriptor = opener(self._lock_path)
        try:
            if validate_fd is not None:
                validate_fd(descriptor)
            if deadline is None and check_active is None:
                lock_fd(descriptor, blocking=True, posix_backend=self._posix_backend)
                return descriptor
            while True:
                if check_active is not None:
                    check_active()
                if lock_fd(descriptor, blocking=False, posix_backend=self._posix_backend):
                    return descriptor
                if deadline is None:
                    time.sleep(poll_interval)
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    os.close(descriptor)
                    return None
                time.sleep(min(poll_interval, remaining))
        except BaseException:
            os.close(descriptor)
            raise

    def _busy_error(self, on_busy: Callable[[], BaseException] | None) -> BaseException:
        if on_busy is not None:
            return on_busy()
        return TimeoutError(f"Lock is temporarily unavailable: {self._lock_path}")


_LOCKS: dict[tuple[int, PosixLockBackend, Path], _ReentrantFileLock] = {}
_LOCKS_GUARD = threading.Lock()


def _reset_locks_after_fork() -> None:
    global _LOCKS_GUARD
    # Close inherited lock descriptors in the child without calling unlock_fd (which would release
    # a parent's flock lock) so forked children never hold or manipulate the parent's lock fds.
    for lock in list(_LOCKS.values()):
        descriptor = lock._descriptor
        lock._descriptor = None
        lock._depth = 0
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
    _LOCKS.clear()
    _LOCKS_GUARD = threading.Lock()


if sys.platform != "win32" and hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_locks_after_fork)


def _get_lock(lock_path: Path | str, posix_backend: PosixLockBackend) -> _ReentrantFileLock:
    canonical = _canonical_lock_path(lock_path)
    key = (os.getpid(), posix_backend, canonical)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _ReentrantFileLock(canonical, posix_backend)
            _LOCKS[key] = lock
        return lock


@contextmanager
def exclusive_file_lock(
    lock_path: Path | str,
    *,
    timeout: float | None = None,
    poll_interval: float = DEFAULT_LOCK_POLL_SECONDS,
    check_active: Callable[[], None] | None = None,
    mode: int = PRIVATE,
    dir_mode: int | None = None,
    posix_backend: PosixLockBackend = "lockf",
    validate_fd: Callable[[int], None] | None = None,
    on_busy: Callable[[], BaseException] | None = None,
    on_lock_error: Callable[[OSError], BaseException] | None = None,
    opener: Callable[[Path], int] | None = None,
) -> Iterator[None]:
    """Acquire a re-entrant thread + cross-process exclusive lock on ``lock_path``.

    With ``timeout=None`` and ``check_active=None`` this performs a blocking OS lock.
    When either is provided, it polls with non-blocking OS lock attempts so timeouts and
    cancellation checks take effect promptly. ``posix_backend`` selects ``fcntl.lockf``
    (default, per-process/fork-safe) or ``fcntl.flock`` (compatible with BSD-flock sidecars).
    ``opener`` replaces ``os.open`` for the lock file, creating it when missing; ``mode`` is then unused.
    """
    lock = _get_lock(lock_path, posix_backend)
    lock.acquire(
        timeout=timeout,
        poll_interval=poll_interval,
        check_active=check_active,
        mode=mode,
        dir_mode=dir_mode,
        validate_fd=validate_fd,
        on_busy=on_busy,
        on_lock_error=on_lock_error,
        opener=opener,
    )
    try:
        yield
    finally:
        lock.release()

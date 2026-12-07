from __future__ import annotations

import copy
import fcntl
import json
import logging
import os
import stat
import tempfile
import threading
import time
import weakref
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol, cast, overload


__all__ = [
    "ActivityBridge",
    "JsonObject",
    "SESSION_LOCK_TIMEOUT_SECONDS",
    "SessionFileBusyError",
    "SessionFileLockError",
    "SessionStore",
    "SessionStoreDescriptor",
    "UnsafeSessionFileError",
    "ensure_user_present",
]

# Existing shared-lock callers can hold the transaction for SBS's 30-minute approval window.
SESSION_LOCK_TIMEOUT_SECONDS = 1_860.0
SESSION_LOCK_POLL_SECONDS = 0.05

JsonObject = dict[str, object]


class SessionFileBusyError(TimeoutError):
    """Another run held a private lock past its deadline."""


class UnsafeSessionFileError(ValueError):
    """A private session path is a symlink, not a regular file, or not owner-only."""


class SessionFileLockError(OSError):
    """The private lock file could not be opened or acquired."""


def _is_unsafe_session_stat(file_stat: os.stat_result) -> bool:
    return (
        not stat.S_ISREG(file_stat.st_mode)
        or file_stat.st_uid != os.geteuid()
        or bool(stat.S_IMODE(file_stat.st_mode) & 0o077)
    )


class ActivityBridge(Protocol):
    def ensure_active(self) -> None: ...


def _ensure_user_active(bridge: ActivityBridge) -> None:
    """Raise only when an interactive run has been cancelled.

    The API serves list and search requests with NoUserBridge. Older DownStream
    versions raise a no-user error from ensure_active() for these requests.
    """
    if type(bridge).__name__ == "NoUserBridge":
        return
    bridge.ensure_active()


def ensure_user_present(bridge: ActivityBridge | None) -> None:
    """Raise the core's no-user error before a pairing step contacts the provider.

    A request served by NoUserBridge cannot show a pairing code, so asking the
    provider for one would only leave an unused device registration behind.
    """
    if type(bridge).__name__ == "NoUserBridge":
        from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE

        raise RuntimeError(NO_USER_MESSAGE)


def _canonical_session_path(session_path: Path) -> Path:
    path = Path(session_path)
    return path.parent.resolve(strict=False) / path.name


class _SessionFileLock:
    """Re-entrant thread and process lock for one private Session File."""

    def __init__(self, session_path: Path) -> None:
        self._session_path = _canonical_session_path(session_path)
        self._lock_path = self._session_path.with_name(f"{self._session_path.name}.lock")
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._descriptor: int | None = None

    def acquire(
        self,
        timeout: float,
        check_active: Callable[[], None] | None = None,
        *,
        provider: str | None = None,
    ) -> None:
        """Acquire the lock, checking cancellation while a competing run holds it."""
        deadline = time.monotonic() + max(timeout, 0)
        if not self._acquire_thread(deadline, check_active):
            raise self._busy_error(provider)
        try:
            if self._depth == 0:
                try:
                    descriptor = self._acquire_process(deadline, check_active)
                except OSError as error:
                    target = provider or self._session_path.name
                    raise SessionFileLockError(f"Could not acquire the private lock for {target}") from error
                if descriptor is None:
                    raise self._busy_error(provider)
                self._descriptor = descriptor
            self._depth += 1
        except BaseException:
            self._thread_lock.release()
            raise

    def release(self) -> None:
        if self._depth <= 0:
            raise RuntimeError("Private lock is not held")
        self._depth -= 1
        descriptor: int | None = None
        if self._depth == 0:
            descriptor, self._descriptor = self._descriptor, None
        try:
            if descriptor is not None:
                os.close(descriptor)
        finally:
            self._thread_lock.release()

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
                raise UnsafeSessionFileError(f"Private lock must be a regular owner-only file: {self._lock_path}")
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

    @staticmethod
    def _busy_error(provider: str | None) -> SessionFileBusyError:
        if provider:
            return SessionFileBusyError(f"{provider} private lock is temporarily unavailable; another run is active")
        return SessionFileBusyError("Private lock is temporarily unavailable; another run is active")


_session_locks: dict[str, _SessionFileLock] = {}
_session_locks_guard = threading.Lock()


def _session_file_lock(session_path: Path) -> _SessionFileLock:
    """Return the process-local lock coordinating one canonical Session File path."""
    canonical = _canonical_session_path(session_path)
    canonical_path = str(canonical)
    with _session_locks_guard:
        lock = _session_locks.get(canonical_path)
        if lock is None:
            lock = _SessionFileLock(canonical)
            _session_locks[canonical_path] = lock
        return lock


@contextmanager
def _exclusive_session_lock(
    session_path: Path,
    timeout: float,
    check_active: Callable[[], None] | None = None,
    *,
    provider: str | None = None,
) -> Generator[None, None, None]:
    lock = _session_file_lock(session_path)
    lock.acquire(timeout=timeout, check_active=check_active, provider=provider)
    try:
        yield
    finally:
        lock.release()


def _read_private_json(session_path: Path) -> JsonObject | None:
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
    return cast(JsonObject, state)


def _write_private_json(session_path: Path, state: Mapping[str, object]) -> None:
    session_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        existing = session_path.lstat()
    except FileNotFoundError:
        pass
    else:
        if _is_unsafe_session_stat(existing):
            raise UnsafeSessionFileError(f"Private session must be a regular owner-only file: {session_path}")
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


def _write_private_json_or_warn(session_path: Path, state: Mapping[str, object], *, service: str) -> bool:
    """Store a renewed session; a failed write logs one warning and the run continues.

    The renewed token is already in memory, so only a disk error (OSError) is
    downgraded. An unsafe session file (UnsafeSessionFileError) still raises.
    A failure after the file was replaced (the directory sync) still reports success:
    callers keep a state they believe is unsaved in memory and skip the file.
    """
    try:
        _write_private_json(session_path, state)
    except OSError as error:
        try:
            if _read_private_json(session_path) == dict(state):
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


_PACKAGE_ROOT = Path(__file__).resolve().parents[2]
_CHECKOUT_CANDIDATE = Path(__file__).resolve().parents[3]
_REPOSITORY_ROOT = _CHECKOUT_CANDIDATE if (_CHECKOUT_CANDIDATE / "pyproject.toml").is_file() else _PACKAGE_ROOT


def _validate_session_path(raw: Path | str, provider: str) -> Path:
    expanded = Path(raw).expanduser()
    if not expanded.is_absolute():
        raise ValueError(f"{provider} session_file must be an absolute path")
    if not expanded.name or expanded.name in {".", ".."}:
        raise ValueError(f"{provider} session_file must name a regular file outside this repository")
    canonical = expanded.parent.resolve(strict=False) / expanded.name
    message = f"{provider} session_file must be outside this repository"
    for protected in (_REPOSITORY_ROOT, _PACKAGE_ROOT):
        if canonical.is_relative_to(protected) or expanded.resolve(strict=False).is_relative_to(protected):
            raise ValueError(message)
    return canonical


class SessionStoreDescriptor:
    """Lazy per-instance descriptor binding a SessionStore without requiring __init__."""

    def __init__(self, provider: str, *, required: bool = True, recover_corrupt: bool = False) -> None:
        self._provider = provider
        self._required = required
        self._recover_corrupt = recover_corrupt
        self._lock = threading.Lock()
        self._instances: weakref.WeakKeyDictionary[object, SessionStore] = weakref.WeakKeyDictionary()

    @overload
    def __get__(self, instance: None, owner: type[object]) -> SessionStoreDescriptor: ...
    @overload
    def __get__(self, instance: object, owner: type[object]) -> SessionStore: ...

    def __get__(self, instance: object | None, owner: type[object]) -> SessionStoreDescriptor | SessionStore:
        if instance is None:
            return self
        with self._lock:
            store = self._instances.get(instance)
            if store is None:
                store = SessionStore._from_owner(
                    instance,
                    provider=self._provider,
                    required=self._required,
                    recover_corrupt=self._recover_corrupt,
                )
                self._instances[instance] = store
            return store


class SessionStore:
    """Coordinated Session Store for one provider's Session File."""

    def __init__(
        self,
        *,
        provider: str,
        required: bool,
        recover_corrupt: bool,
        path: Path | None = None,
        owner: weakref.ref[object] | None = None,
        bridge: ActivityBridge | None = None,
    ) -> None:
        self._provider = provider
        self._required = required
        self._recover_corrupt = recover_corrupt
        self._static_path = path
        self._owner = owner
        self._static_bridge = bridge
        self._unsaved: tuple[Path, JsonObject] | None = None

    @classmethod
    def from_config(
        cls,
        provider: str,
        *,
        required: bool = True,
        recover_corrupt: bool = False,
    ) -> SessionStoreDescriptor:
        """Declare a class-level Session Store reading instance.config['session_file'] and instance._input_bridge."""
        return SessionStoreDescriptor(provider, required=required, recover_corrupt=recover_corrupt)

    @classmethod
    def for_path(
        cls,
        path: Path | str,
        *,
        provider: str,
        bridge: ActivityBridge | None = None,
        recover_corrupt: bool = False,
    ) -> SessionStore:
        """Construct a Session Store for an explicit Session File path (eagerly validated)."""
        validated = _validate_session_path(path, provider)
        return cls(
            provider=provider,
            required=True,
            recover_corrupt=recover_corrupt,
            path=validated,
            bridge=bridge,
        )

    @classmethod
    def _from_owner(
        cls,
        owner: object,
        *,
        provider: str,
        required: bool,
        recover_corrupt: bool,
    ) -> SessionStore:
        return cls(
            provider=provider,
            required=required,
            recover_corrupt=recover_corrupt,
            owner=weakref.ref(owner),
        )

    def _raw_configured_path(self) -> object:
        if self._static_path is not None:
            return self._static_path
        owner = self._owner() if self._owner is not None else None
        config = getattr(owner, "config", None) if owner is not None else None
        if not isinstance(config, Mapping):
            return None
        return config.get("session_file")

    def _resolve_path(self, *, require_configured: bool) -> Path | None:
        if self._static_path is not None:
            return self._static_path
        raw = self._raw_configured_path()
        if raw is None or raw == "":
            if require_configured:
                raise ValueError(f"Configure services.{self._provider}.session_file before pairing {self._provider}")
            return None
        if not isinstance(raw, (str, Path)):
            raise ValueError(f"Configure services.{self._provider}.session_file as a path string")
        return _validate_session_path(raw, self._provider)

    def _current_bridge(self) -> ActivityBridge | None:
        if self._owner is not None:
            owner = self._owner()
            return cast(ActivityBridge | None, getattr(owner, "_input_bridge", None)) if owner is not None else None
        return self._static_bridge

    def _check_active(self) -> None:
        bridge = self._current_bridge()
        if bridge is not None:
            _ensure_user_active(bridge)

    @property
    def is_configured(self) -> bool:
        if self._static_path is not None:
            return True
        raw = self._raw_configured_path()
        return raw is not None and raw != ""

    @property
    def has_unsaved(self) -> bool:
        if self._unsaved is None:
            return False
        try:
            path = self._resolve_path(require_configured=False)
        except ValueError:
            return False
        return path is not None and self._unsaved[0] == path

    def clear_unsaved(self) -> None:
        """Drop cached unsaved state once the caller adopts a session from disk."""
        self._unsaved = None

    def validate_existing(self) -> None:
        """Reject an existing symlink, non-regular, wrong-owner, or non-private file."""
        path = self._resolve_path(require_configured=True)
        assert path is not None
        try:
            existing = path.lstat()
        except FileNotFoundError:
            return
        if _is_unsafe_session_stat(existing):
            raise UnsafeSessionFileError(f"Private session must be a regular owner-only file: {path}")

    @contextmanager
    def lock(self, *, timeout: float | None = None) -> Generator[Path | None, None, None]:
        """Acquire the re-entrant thread and process '.lock' and yield the validated Path."""
        if timeout is not None and timeout < 0:
            raise ValueError("Lock timeout must not be negative")
        path = self._resolve_path(require_configured=self._required)
        if path is None:
            yield None
            return
        wait = SESSION_LOCK_TIMEOUT_SECONDS if timeout is None else timeout
        with _exclusive_session_lock(
            path,
            timeout=wait,
            check_active=self._check_active,
            provider=self._provider,
        ):
            yield path

    def read(self, *, from_disk: bool = False) -> JsonObject | None:
        """Read the Session File, or cached unsaved state unless from_disk=True."""
        path = self._resolve_path(require_configured=self._required)
        if path is None:
            return None
        if not from_disk and self._unsaved is not None and self._unsaved[0] == path:
            return copy.deepcopy(self._unsaved[1])
        try:
            return _read_private_json(path)
        except UnsafeSessionFileError:
            raise
        except ValueError as error:
            if not self._recover_corrupt:
                raise
            logging.getLogger(self._provider).warning(
                "%s ignored unreadable session file %s: %s",
                self._provider,
                path.name,
                str(error).replace(str(path), path.name),
            )
            return None

    def write(self, state: Mapping[str, object], *, strict: bool = False) -> bool:
        """Atomically write state at 0o600; warn and cache in memory on OSError unless strict=True."""
        path = self._resolve_path(require_configured=True)
        assert path is not None
        if strict:
            _write_private_json(path, state)
            if self._unsaved is not None and self._unsaved[0] == path:
                self._unsaved = None
            return True
        stored = _write_private_json_or_warn(path, state, service=self._provider)
        if stored:
            if self._unsaved is not None and self._unsaved[0] == path:
                self._unsaved = None
            return True
        self._unsaved = (path, copy.deepcopy(dict(state)))
        return False

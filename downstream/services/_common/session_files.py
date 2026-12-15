from __future__ import annotations

import copy
import json
import logging
import os
import stat
import sys
import tempfile
import threading
import weakref
from collections.abc import Callable, Generator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from typing import Protocol, cast, overload

from downstream.downloader.core.utils.atomic_io import (
    PRIVATE,
    _create_temp,
    _replace_atomic,
    exclusive_file_lock,
    fsync_directory,
    write_atomic,
)
from downstream.services._common import windows_files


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
_WINDOWS = sys.platform == "win32"
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)

JsonObject = dict[str, object]


class SessionFileBusyError(TimeoutError):
    """Another run held a private lock past its deadline."""


class UnsafeSessionFileError(ValueError):
    """A private session path is a symlink, not a regular file, or not owner-only."""


class SessionFileLockError(OSError):
    """The private lock file could not be opened or acquired."""


def _is_link_or_special(file_stat: os.stat_result) -> bool:
    return (
        not stat.S_ISREG(file_stat.st_mode)
        or getattr(file_stat, "st_reparse_tag", 0) != 0
        # Windows fstat reports a reparse point opened as itself only through its file attributes.
        or bool(getattr(file_stat, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    )


def _is_unsafe_session_stat(file_stat: os.stat_result) -> bool:
    if _is_link_or_special(file_stat):
        return True
    if hasattr(os, "geteuid"):
        return file_stat.st_uid != os.geteuid() or bool(stat.S_IMODE(file_stat.st_mode) & 0o077)
    return False


def _open_session_file(path: Path) -> int | None:
    """Open an existing session file without following a link; None when it is missing.

    Raises UnsafeSessionFileError for a link, a non-regular file, or one another user owns or can
    read or write, checked on the opened descriptor. Any other open failure stays an OSError.
    """
    try:
        descriptor = windows_files.open_existing(path) if _WINDOWS else os.open(path, _READ_FLAGS)
    except FileNotFoundError:
        return None
    except OSError as error:
        try:
            unsafe = _is_unsafe_session_stat(os.lstat(path))
        except OSError:
            unsafe = True
        if unsafe:
            raise UnsafeSessionFileError(f"Private session must be a regular owner-only file: {path}") from error
        raise
    try:
        if _is_unsafe_session_stat(os.fstat(descriptor)) or (
            _WINDOWS and any(windows_files.foreign_owner_or_access(descriptor))
        ):
            raise UnsafeSessionFileError(f"Private session must be a regular owner-only file: {path}")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _reject_unsafe_existing(path: Path) -> None:
    """Reject an existing session file that is a link, not a regular file, or not owner-only."""
    if _WINDOWS:
        # NTFS owner and DACL are read from a handle opened on the file itself.
        descriptor = _open_session_file(path)
        if descriptor is not None:
            os.close(descriptor)
        return
    try:
        existing = path.lstat()
    except FileNotFoundError:
        return
    if _is_unsafe_session_stat(existing):
        raise UnsafeSessionFileError(f"Private session must be a regular owner-only file: {path}")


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


@contextmanager
def _exclusive_session_lock(
    session_path: Path,
    timeout: float,
    check_active: Callable[[], None] | None = None,
    *,
    provider: str | None = None,
) -> Generator[None, None, None]:
    canonical = _canonical_session_path(session_path)
    lock_path = canonical.with_name(f"{canonical.name}.lock")

    def validate_fd(descriptor: int) -> None:
        file_stat = os.fstat(descriptor)
        foreign_owner, foreign_access = (
            windows_files.foreign_owner_or_access(descriptor)
            if _WINDOWS
            else (hasattr(os, "geteuid") and file_stat.st_uid != os.geteuid(), False)
        )
        if _is_link_or_special(file_stat) or foreign_owner or foreign_access:
            raise UnsafeSessionFileError(f"Private lock must be a regular owner-only file: {lock_path}")
        if hasattr(os, "fchmod") and stat.S_IMODE(file_stat.st_mode) != PRIVATE:
            os.fchmod(descriptor, PRIVATE)

    def make_busy_error() -> SessionFileBusyError:
        if provider:
            return SessionFileBusyError(f"{provider} private lock is temporarily unavailable; another run is active")
        return SessionFileBusyError("Private lock is temporarily unavailable; another run is active")

    def make_lock_error(_error: OSError) -> SessionFileLockError:
        target = provider or canonical.name
        return SessionFileLockError(f"Could not acquire the private lock for {target}")

    with exclusive_file_lock(
        lock_path,
        timeout=timeout,
        poll_interval=SESSION_LOCK_POLL_SECONDS,
        check_active=check_active,
        mode=PRIVATE,
        dir_mode=0o700,
        posix_backend="flock",
        validate_fd=validate_fd,
        on_busy=make_busy_error,
        on_lock_error=make_lock_error,
        opener=windows_files.open_lock if _WINDOWS else None,
    ):
        yield


def _read_private_json(session_path: Path) -> JsonObject | None:
    """Read one owner-only regular JSON file without following a path race."""
    try:
        descriptor = _open_session_file(session_path)
    except UnsafeSessionFileError:
        raise
    except OSError as error:
        # An owner-only file that cannot be opened (for example mode 000) is unreadable, not unsafe.
        raise ValueError(f"Private session must be a regular owner-only file: {session_path}") from error
    if descriptor is None:
        return None
    try:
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


def _publish_private_json(
    session_path: Path,
    state: Mapping[str, object],
    *,
    service: str,
    allow_replace: Callable[[], bool] | None = None,
    before_publish: Callable[[], bool] | None = None,
    publish_lock: AbstractContextManager[object] | None = None,
) -> bool:
    """Atomically publish a private JSON file with no-clobber link and safe optional replace."""
    session_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = (json.dumps(state, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
    if _WINDOWS:
        descriptor, temporary_path = _create_temp(session_path, windows_files.create_new)
    else:
        descriptor, temporary_path = tempfile.mkstemp(dir=session_path.parent)
    published = False
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, PRIVATE)
        handle = os.fdopen(descriptor, "wb")
        descriptor = -1
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if not hasattr(os, "fchmod"):
            os.chmod(temporary_path, PRIVATE)
        with publish_lock if publish_lock is not None else nullcontext():
            if before_publish is not None and not before_publish():
                return False
            try:
                os.link(temporary_path, session_path)
            except OSError:
                if allow_replace is not None and allow_replace():
                    _reject_unsafe_existing(session_path)
                    _replace_atomic(temporary_path, session_path)
                    published = True
            else:
                published = True
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass
    if published:
        try:
            fsync_directory(session_path.parent)
        except OSError as error:
            logging.getLogger(service).warning(
                "%s paired session was stored but its directory could not be synced: %s",
                service,
                error,
            )
    return published


def _write_private_json(session_path: Path, state: Mapping[str, object]) -> None:
    session_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _reject_unsafe_existing(session_path)
    payload = json.dumps(state, separators=(",", ":"), sort_keys=True) + "\n"
    write_atomic(
        session_path,
        payload,
        mode=PRIVATE,
        sync_dir=True,
        opener=windows_files.create_new if _WINDOWS else None,
    )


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
        _reject_unsafe_existing(path)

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

    def publish(
        self,
        state: Mapping[str, object],
        *,
        allow_replace: Callable[[], bool] | None = None,
        before_publish: Callable[[], bool] | None = None,
        publish_lock: AbstractContextManager[object] | None = None,
    ) -> bool:
        """Atomically publish state with no-clobber link, falling back to a safe replace only when allowed."""
        path = self._resolve_path(require_configured=True)
        assert path is not None
        published = _publish_private_json(
            path,
            state,
            service=self._provider,
            allow_replace=allow_replace,
            before_publish=before_publish,
            publish_lock=publish_lock,
        )
        if published and self._unsaved is not None and self._unsaved[0] == path:
            self._unsaved = None
        return published

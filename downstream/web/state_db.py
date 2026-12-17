"""Stdlib SQLite WAL state store foundation for DownStream's web & scheduler subsystem.

Provides a single-file, zero-dependency SQLite store (``<data_dir>/state.db``) shared per resolved
path across threads and ``JobCoordinator`` instances:

- ``StateDBError(OSError)`` wraps all ``sqlite3.Error`` failures so existing ``OSError`` error
  boundaries remain intact on full-disk, read-only, or lock-timeout conditions.
- Atomic ``0o600`` creation before ``sqlite3.connect()`` so ``state.db``, ``-wal``, ``-shm``, and
  any quarantined copies stay owner-only.
- ``PRAGMA journal_mode = WAL`` + ``PRAGMA synchronous = FULL`` on local filesystems, negotiated
  once under ``_write_lock`` with automatic denylist fallback to ``DELETE`` + ``EXTRA`` on known
  network filesystems (NFS/SMB/CIFS/SSHFS/9p).
- Exact corruption quarantine (only ``SQLITE_CORRUPT``, ``SQLITE_NOTADB``, or ``PRAGMA quick_check``
  returning a non-``ok`` row) — never quarantines on ``SQLITE_BUSY`` or transient I/O errors.
- Persisted ``store_revisions`` table bumped inside each write transaction for cross-thread and
  cross-process cache validation (avoiding connection-local ``PRAGMA data_version`` traps).
- Thread-local connection pool with ``check_same_thread=False`` and dead-thread pruning so
  cross-thread ``close()`` checkpoints and releases handles cleanly without leaking ``StateDB``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sqlite3
import stat
import tempfile
import threading
import uuid
import weakref
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple, TypeVar

from downstream.web.files import FSYNC_UNSUPPORTED_ERRNOS, PRIVATE, fsync_directory, fsync_file

log = logging.getLogger("downstream.web.state_db")

SCHEMA_VERSION = 6
DEFAULT_BUSY_TIMEOUT_MS = 10_000
WAL_AUTOCHECKPOINT_PAGES = 1000
AVAILABILITY_STORE = "availability_cache"
RUNS_STORE = "runs"
SERVICE_LISTS_STORE = "service_lists"
TMDB_NETWORKS_STORE = "tmdb_networks"
TMDB_PROVIDERS_STORE = "tmdb_providers"
TMDB_SUGGEST_STORE = "tmdb_suggest"
MOVIES_STORE = "movies"
INBOX_STORE = "inbox"
JOBS_STORE = "jobs"
RUN_OUTCOME_FILTERS = frozenset({"all", "downloaded", "failed", "stopped", "kept", "unavailable"})
_CACHE_KEY_CHUNK = 500
_MAX_SQLITE_INT = (1 << 63) - 1
_MIN_SQLITE_INT = -(1 << 63)

# Network filesystems where SQLite WAL shared-memory locking is unsafe.
NETWORK_FS_TYPES = frozenset(
    {
        "nfs",
        "nfs4",
        "cifs",
        "smb",
        "smb2",
        "smb3",
        "smbfs",
        "fuse.sshfs",
        "sshfs",
        "9p",
        "glusterfs",
        "ceph",
        "afs",
        "ncpfs",
    }
)

_CORRUPT_BASE_CODES = frozenset(
    {
        getattr(sqlite3, "SQLITE_CORRUPT", 11),
        getattr(sqlite3, "SQLITE_NOTADB", 26),
    }
)

_REGISTRY_LOCK = threading.Lock()
_REGISTRY: weakref.WeakValueDictionary[Path, StateDB] = weakref.WeakValueDictionary()

T = TypeVar("T")


class CacheToken(NamedTuple):
    """Cross-thread/cross-process cache key validated inside a read transaction."""

    path: Path
    generation: int
    revision: int


class StateDBError(OSError):
    """Storage error raised by ``StateDB``; subclasses ``OSError`` to preserve caller error boundaries."""

    def __init__(
        self,
        message: str,
        *,
        sqlite_errorcode: int | None = None,
        sqlite_errorname: str | None = None,
    ) -> None:
        super().__init__(message)
        self.sqlite_errorcode = sqlite_errorcode
        self.sqlite_errorname = sqlite_errorname


class LegacyStoreFormatError(StateDBError):
    """Raised when a legacy JSON file cannot be decoded or has an unexpected shape."""


def _base_errorcode(exc: BaseException) -> int | None:
    code = getattr(exc, "sqlite_errorcode", None)
    return (code & 0xFF) if isinstance(code, int) else None


def _is_corruption_error(exc: BaseException) -> bool:
    code = _base_errorcode(exc)
    if code is not None:
        return code in _CORRUPT_BASE_CODES
    if isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        return "not a database" in msg or "malformed" in msg
    return False


def _wrap_sqlite_error(exc: sqlite3.Error, context: str) -> StateDBError:
    return StateDBError(
        f"{context}: {exc}",
        sqlite_errorcode=getattr(exc, "sqlite_errorcode", None),
        sqlite_errorname=getattr(exc, "sqlite_errorname", None),
    )


def _opt_sqlite_int(value: Any) -> int | None:
    if type(value) is int and _MIN_SQLITE_INT <= value <= _MAX_SQLITE_INT:
        return value
    return None


def _run_row_from_card(run_id: str, card: Mapping[str, Any], *, rev: int = 1) -> tuple[Any, ...]:
    ended_raw = card.get("ended")
    outcome_raw = card.get("outcome")
    unconfirmed = card.get("unconfirmed_job")
    return (
        str(run_id),
        int(rev),
        str(card.get("started") or ""),
        str(ended_raw) if ended_raw else None,
        str(outcome_raw) if outcome_raw else None,
        str(card.get("series") or ""),
        _opt_sqlite_int(card.get("tvdbId")),
        str(card.get("sxxeyy") or ""),
        _opt_sqlite_int(card.get("episodeId")),
        str(card.get("instance") or ""),
        str(card.get("service") or ""),
        str(card.get("backend") or ""),
        str(card.get("kind") or ""),
        str(card.get("batch") or ""),
        str(card.get("childId") or ""),
        str(card.get("job_id") or ""),
        1 if isinstance(unconfirmed, Mapping) and bool(unconfirmed) else 0,
        json.dumps(dict(card), separators=(",", ":")),
    )


def _inbox_row_from_item(item: Mapping[str, Any], seen_ids: set[str]) -> tuple[Any, ...]:
    raw_id = item.get("id")
    item_id = str(raw_id) if isinstance(raw_id, str) and raw_id else ""
    if not item_id or item_id in seen_ids:
        item_id = f"inbox-{uuid.uuid4().hex[:12]}"
        while item_id in seen_ids:
            item_id = f"inbox-{uuid.uuid4().hex[:12]}"
    seen_ids.add(item_id)
    dedupe_raw = item.get("key")
    dedupe_key = str(dedupe_raw) if dedupe_raw else None
    action = item.get("action") if isinstance(item.get("action"), Mapping) else None
    action_kind_raw = action.get("kind") if action else None
    action_kind = str(action_kind_raw) if action_kind_raw else None
    action_done = 1 if (action and bool(action.get("done"))) else 0
    return (
        item_id,
        str(item.get("at") or ""),
        str(item.get("level") or ""),
        dedupe_key,
        action_kind,
        action_done,
        json.dumps(dict(item), separators=(",", ":")),
    )


_RUN_UPSERT_SQL = """
INSERT INTO runs(
    id, rev, started, ended, outcome, series, tvdb_id, sxxeyy,
    episode_id, instance, service, backend, kind, batch, child_id,
    job_id, has_unconfirmed_job, payload_json
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(id) DO UPDATE SET
    rev = excluded.rev,
    started = excluded.started,
    ended = excluded.ended,
    outcome = excluded.outcome,
    series = excluded.series,
    tvdb_id = excluded.tvdb_id,
    sxxeyy = excluded.sxxeyy,
    episode_id = excluded.episode_id,
    instance = excluded.instance,
    service = excluded.service,
    backend = excluded.backend,
    kind = excluded.kind,
    batch = excluded.batch,
    child_id = excluded.child_id,
    job_id = excluded.job_id,
    has_unconfirmed_job = excluded.has_unconfirmed_job,
    payload_json = excluded.payload_json
"""

_RUN_INSERT_SQL = """
INSERT INTO runs(
    id, rev, started, ended, outcome, series, tvdb_id, sxxeyy,
    episode_id, instance, service, backend, kind, batch, child_id,
    job_id, has_unconfirmed_job, payload_json
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _chmod_private(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        current = stat.S_IMODE(path.stat().st_mode)
        if current & 0o077:
            os.chmod(path, PRIVATE)
    except OSError:
        pass


def _ensure_private_file(path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StateDBError(f"Cannot create directory for {path}: {exc}") from exc
    if os.name == "nt":
        return
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags, PRIVATE)
    except FileExistsError:
        _chmod_private(path)
        return
    except OSError as exc:
        raise StateDBError(f"Cannot create private database file {path}: {exc}") from exc
    os.close(fd)
    _chmod_private(path)


def _detect_filesystem_type(path: Path) -> str | None:
    """Return the active mounted filesystem type for ``path`` on Linux via ``/proc/mounts``, or ``None``."""
    mounts = Path("/proc/mounts")
    if not mounts.is_file():
        return None
    try:
        target = str(path.resolve(strict=False))
        best_len = -1
        best_type: str | None = None
        for raw_line in mounts.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = raw_line.split()
            if len(parts) < 3:
                continue
            mount_point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), parts[1])
            fstype = parts[2].lower()
            if target == mount_point or target.startswith(mount_point.rstrip("/") + "/"):
                # Linux /proc/mounts lists mounts chronologically; >= picks the active overmount.
                if len(mount_point) >= best_len:
                    best_len = len(mount_point)
                    best_type = fstype
        return best_type
    except OSError:
        return None


def _network_fs_match(fstype: str | None) -> str | None:
    if not fstype:
        return None
    lower = fstype.lower()
    if lower in NETWORK_FS_TYPES or lower.startswith(("nfs", "smb", "cifs")):
        return lower
    return None


def _tighten_sidecars(db_path: Path) -> None:
    _chmod_private(db_path)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            _chmod_private(sidecar)
    with contextlib.suppress(OSError):
        for corrupt in db_path.parent.glob(f"{db_path.name}.corrupt-*"):
            _chmod_private(corrupt)


def _close_connections(conns: Sequence[sqlite3.Connection]) -> None:
    for conn in conns:
        with contextlib.suppress(sqlite3.Error, OSError):
            conn.close()


@dataclass
class _PoolConfig:
    """Mutable connection settings decoupled from ``StateDB`` so ``weakref.finalize`` holds no ref to ``self``."""

    path: Path
    busy_timeout_ms: int
    journal_mode: str = "wal"


def _open_configured_connection(cfg: _PoolConfig) -> sqlite3.Connection:
    _ensure_private_file(cfg.path)
    timeout_sec = max(0.05, cfg.busy_timeout_ms / 1000.0)
    try:
        conn = sqlite3.connect(
            cfg.path,
            timeout=timeout_sec,
            isolation_level=None,
            check_same_thread=False,
        )
    except sqlite3.Error as exc:
        raise _wrap_sqlite_error(exc, f"Cannot open state database {cfg.path}") from exc

    try:
        conn.execute(f"PRAGMA busy_timeout = {int(cfg.busy_timeout_ms)}")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA mmap_size = 0")
        if cfg.journal_mode == "wal":
            conn.execute("PRAGMA synchronous = FULL")
            conn.execute(f"PRAGMA wal_autocheckpoint = {WAL_AUTOCHECKPOINT_PAGES}")
        else:
            conn.execute("PRAGMA synchronous = EXTRA")
        return conn
    except sqlite3.Error as exc:
        _close_connections((conn,))
        raise _wrap_sqlite_error(exc, f"Cannot configure state database {cfg.path}") from exc


def _checkpoint_and_close_pool(pool: _ConnectionPool, write_lock: threading.Lock, cfg: _PoolConfig) -> None:
    """Close pooled handles under ``write_lock``, then run a best-effort WAL TRUNCATE on a local handle."""
    with write_lock:
        pool.close_all()
        if cfg.journal_mode == "wal" and cfg.path.exists() and Path(f"{cfg.path}-wal").exists():
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(cfg.path, timeout=0.5, isolation_level=None)
                conn.execute("PRAGMA busy_timeout = 500")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except (sqlite3.Error, OSError):
                pass
            finally:
                if conn is not None:
                    _close_connections((conn,))


class _ConnectionPool:
    """Per-thread SQLite connection pool with dead-thread pruning and cross-thread close().

    Mirrors ``downstream.downloader.vaults.SQLite.ConnectionFactory`` with ``isolation_level=None``
    for explicit transaction control, without holding a back-reference to ``StateDB``.
    """

    def __init__(self, cfg: _PoolConfig) -> None:
        self._cfg = cfg
        self._local = threading.local()
        self._lock = threading.Lock()
        self._connections: dict[int, tuple[weakref.ref[threading.Thread], sqlite3.Connection]] = {}
        self._in_use: dict[int, int] = {}
        self._generation = 0

    def _prune_dead_locked(self) -> list[sqlite3.Connection]:
        stale: list[sqlite3.Connection] = []
        for tid in list(self._connections):
            thread_ref, conn = self._connections[tid]
            thread = thread_ref()
            if thread is None or not thread.is_alive():
                del self._connections[tid]
                self._in_use.pop(tid, None)
                stale.append(conn)
        return stale

    @contextmanager
    def checkout(self) -> Iterator[sqlite3.Connection]:
        """Borrow the calling thread's pooled connection without letting ``close_all()`` pull it mid-query."""
        tid = threading.get_ident()
        current = threading.current_thread()
        conn: sqlite3.Connection | None = None
        conn_generation = -1

        for _ in range(5):
            with self._lock:
                generation = self._generation
                stale = self._prune_dead_locked()
                existing = self._connections.get(tid)
                if (
                    existing is not None
                    and getattr(self._local, "generation", None) == generation
                    and getattr(self._local, "conn", None) is existing[1]
                ):
                    conn = existing[1]
                    conn_generation = generation
                    self._in_use[tid] = self._in_use.get(tid, 0) + 1
            _close_connections(stale)
            if conn is not None:
                break

            opened = _open_configured_connection(self._cfg)
            replaced: sqlite3.Connection | None = None
            aborted: sqlite3.Connection | None = None
            with self._lock:
                if self._generation != generation:
                    aborted = opened
                else:
                    prev = self._connections.get(tid)
                    if prev is not None and prev[1] is not opened:
                        replaced = prev[1]
                    self._connections[tid] = (weakref.ref(current), opened)
                    self._in_use[tid] = self._in_use.get(tid, 0) + 1
                    conn = opened
                    conn_generation = generation
            if aborted is not None:
                _close_connections((aborted,))
                continue
            if replaced is not None:
                _close_connections((replaced,))
            self._local.conn = conn
            self._local.generation = conn_generation
            break

        if conn is None:
            raise StateDBError(f"State database {self._cfg.path} was repeatedly closed while opening a connection")

        try:
            yield conn
        finally:
            to_close: sqlite3.Connection | None = None
            with self._lock:
                depth = self._in_use.get(tid, 0) - 1
                if depth <= 0:
                    self._in_use.pop(tid, None)
                    still_pooled = self._connections.get(tid)
                    if self._generation != conn_generation or still_pooled is None or still_pooled[1] is not conn:
                        to_close = conn
                else:
                    self._in_use[tid] = depth
            if to_close is not None:
                if getattr(self._local, "conn", None) is to_close:
                    self._local.conn = None
                    self._local.generation = None
                _close_connections((to_close,))

    def open_count(self) -> int:
        with self._lock:
            stale = self._prune_dead_locked()
            count = len(self._connections)
        _close_connections(stale)
        return count

    def close_all(self) -> None:
        with self._lock:
            self._generation += 1
            conns = [conn for tid, (_, conn) in self._connections.items() if self._in_use.get(tid, 0) == 0]
            self._connections.clear()
        _close_connections(conns)


class StateDB:
    """Shared SQLite WAL state database scoped to one resolved ``state.db`` path."""

    def __init__(self, path: Path, *, busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS) -> None:
        self.path = path.resolve(strict=False)
        self._cfg = _PoolConfig(path=self.path, busy_timeout_ms=busy_timeout_ms)
        self._write_lock = threading.Lock()
        self._pool = _ConnectionPool(self._cfg)
        self._initialized = False
        self._generation = 0
        self._active_users = 0
        self._warned_network_fs = False
        self.recovered_from_corruption = False
        self.quarantined_path: Path | None = None
        self._migrators: list[tuple[str, Callable[[StateDB], Any]]] = []
        self._corruption_handlers: list[Callable[[Path], None]] = []
        self._migrated_stores_lock = threading.Lock()
        self._migrated_stores: set[str] = set()
        self._availability_membership_seen: dict[tuple[str, str], tuple[int, list[str]]] = {}
        # Pass only decoupled objects so _finalizer never holds a strong reference back to self.
        self._finalizer = weakref.finalize(self, _checkpoint_and_close_pool, self._pool, self._write_lock, self._cfg)

    @classmethod
    def for_path(cls, path: Path) -> StateDB:
        """Return the process-shared ``StateDB`` for ``path.resolve()``."""
        resolved = path.resolve(strict=False)
        with _REGISTRY_LOCK:
            existing = _REGISTRY.get(resolved)
            if existing is not None:
                return existing
            created = cls(resolved)
            _REGISTRY[resolved] = created
            return created

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def journal_mode(self) -> str:
        self.ensure_ready()
        return self._cfg.journal_mode

    def open_connection_count(self) -> int:
        return self._pool.open_count()

    def register_migrator(self, name: str, fn: Callable[[StateDB], Any]) -> None:
        """Register an idempotent store migrator invoked by ``migrate_all()``."""
        with self._write_lock:
            if any(existing_name == name for existing_name, _ in self._migrators):
                return
            self._migrators.append((name, fn))

    def register_corruption_handler(self, fn: Callable[[Path], None]) -> None:
        """Register a callback run immediately after corruption quarantine recreates the DB."""
        with self._write_lock:
            if fn not in self._corruption_handlers:
                self._corruption_handlers.append(fn)

    def acquire_lifecycle(self) -> None:
        """Increment reference count for an aiohttp app lifecycle sharing this ``StateDB``."""
        with self._write_lock:
            self._active_users += 1

    def release_lifecycle(self) -> bool:
        """Decrement lifecycle refcount; checkpoint and close atomically when the last user exits."""
        with self._write_lock:
            self._active_users = max(0, self._active_users - 1)
            if self._active_users > 0:
                return False
            self._close_locked()
            return True

    def close_if_unused(self) -> bool:
        """Close under ``_write_lock`` only when no active aiohttp lifecycle holds a reference."""
        with self._write_lock:
            if self._active_users > 0:
                return False
            self._close_locked()
            return True

    def _negotiate_journal_mode_locked(self, conn: sqlite3.Connection) -> None:
        """Negotiate persistent journal mode once per open lifecycle under ``_write_lock``."""
        net_fs = _network_fs_match(_detect_filesystem_type(self.path))
        if net_fs is not None:
            if not self._warned_network_fs:
                log.warning(
                    "Detected network filesystem (%s) for %s; falling back to DELETE journal mode + EXTRA sync",
                    net_fs,
                    self.path,
                )
                self._warned_network_fs = True
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.execute("PRAGMA synchronous = EXTRA")
            self._cfg.journal_mode = "delete"
        else:
            mode_row = conn.execute("PRAGMA journal_mode = WAL").fetchone()
            actual_mode = str(mode_row[0]).lower() if mode_row else ""
            if actual_mode == "wal":
                conn.execute("PRAGMA synchronous = FULL")
                conn.execute(f"PRAGMA wal_autocheckpoint = {WAL_AUTOCHECKPOINT_PAGES}")
                self._cfg.journal_mode = "wal"
            else:
                log.warning(
                    "Filesystem refused WAL mode for %s (got %r); falling back to DELETE + EXTRA sync",
                    self.path,
                    actual_mode,
                )
                conn.execute("PRAGMA journal_mode = DELETE")
                conn.execute("PRAGMA synchronous = EXTRA")
                self._cfg.journal_mode = "delete"
        _tighten_sidecars(self.path)

    def _quarantine_corrupt_locked(self) -> Path:
        self._pool.close_all()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        quarantine_base = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")
        for suffix in ("", "-wal", "-shm", "-journal"):
            src = Path(f"{self.path}{suffix}")
            if src.exists():
                dst = Path(f"{quarantine_base}{suffix}")
                os.replace(src, dst)
                _chmod_private(dst)
        fsync_directory(self.path.parent, ignore_errnos=FSYNC_UNSUPPORTED_ERRNOS)
        with self._migrated_stores_lock:
            self._generation += 1
            self._migrated_stores.clear()
        self.recovered_from_corruption = True
        self.quarantined_path = quarantine_base
        self._availability_membership_seen.clear()
        log.error(
            "Quarantined corrupt SQLite state database %s to %s and recreated a clean database",
            self.path,
            quarantine_base,
        )
        return quarantine_base

    def _init_schema_locked(self, conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ver_row = conn.execute("PRAGMA user_version").fetchone()
            current_ver = int(ver_row[0]) if ver_row else 0
            if current_ver < 1:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        store TEXT PRIMARY KEY NOT NULL,
                        source_path TEXT NOT NULL,
                        migrated_at TEXT NOT NULL,
                        row_count INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS store_revisions (
                        store TEXT PRIMARY KEY NOT NULL,
                        rev INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
            if current_ver < 2:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS cache_entries (
                        store TEXT NOT NULL,
                        key TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (store, key)
                    )
                    """
                )
            if current_ver < 3:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS runs (
                        id TEXT PRIMARY KEY NOT NULL,
                        rev INTEGER NOT NULL DEFAULT 1,
                        started TEXT NOT NULL DEFAULT '',
                        ended TEXT,
                        outcome TEXT,
                        series TEXT NOT NULL DEFAULT '',
                        tvdb_id INTEGER,
                        sxxeyy TEXT NOT NULL DEFAULT '',
                        episode_id INTEGER,
                        instance TEXT NOT NULL DEFAULT '',
                        service TEXT NOT NULL DEFAULT '',
                        backend TEXT NOT NULL DEFAULT '',
                        kind TEXT NOT NULL DEFAULT '',
                        batch TEXT NOT NULL DEFAULT '',
                        child_id TEXT NOT NULL DEFAULT '',
                        job_id TEXT NOT NULL DEFAULT '',
                        has_unconfirmed_job INTEGER NOT NULL DEFAULT 0,
                        payload_json TEXT NOT NULL
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_tvdb_ep_inst ON runs(tvdb_id, sxxeyy, instance)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_batch ON runs(batch)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_episode_inst ON runs(episode_id, instance)")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_runs_unconfirmed ON runs(has_unconfirmed_job) "
                    "WHERE has_unconfirmed_job = 1"
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_open ON runs(ended) WHERE ended IS NULL")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_job_id ON runs(job_id) WHERE job_id != ''")
            if current_ver < 4:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS movies_state (
                        tmdb_id TEXT PRIMARY KEY NOT NULL,
                        payload_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
            if current_ver < 5:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS inbox_meta (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        read_at TEXT
                    )
                    """
                )
                conn.execute("INSERT OR IGNORE INTO inbox_meta(id, read_at) VALUES (1, NULL)")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS inbox_items (
                        seq INTEGER PRIMARY KEY AUTOINCREMENT,
                        id TEXT NOT NULL UNIQUE,
                        at TEXT NOT NULL,
                        level TEXT NOT NULL,
                        dedupe_key TEXT,
                        action_kind TEXT,
                        action_done INTEGER NOT NULL DEFAULT 0,
                        payload_json TEXT NOT NULL
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_inbox_at_seq ON inbox_items(at DESC, seq DESC)")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_inbox_dedupe_key ON inbox_items(dedupe_key) "
                    "WHERE dedupe_key IS NOT NULL"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_inbox_audio_pending ON inbox_items(action_kind, action_done) "
                    "WHERE action_kind = 'confirm-audio' AND action_done = 0"
                )
            if current_ver < 6:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS jobs_meta (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        schema_version INTEGER NOT NULL,
                        paused_all INTEGER NOT NULL DEFAULT 0,
                        paused_job_ids_json TEXT NOT NULL DEFAULT '[]',
                        staged_job_ids_json TEXT NOT NULL DEFAULT '[]',
                        staged_baselines_json TEXT NOT NULL DEFAULT '{}',
                        legacy_migrated INTEGER NOT NULL DEFAULT 0,
                        revision INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS jobs (
                        id TEXT PRIMARY KEY NOT NULL,
                        seq INTEGER NOT NULL,
                        state TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_seq ON jobs(seq ASC)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state, seq ASC)")
            if current_ver < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise

    def _ensure_ready_locked(self) -> tuple[Path | None, tuple[Callable[[Path], None], ...]]:
        """Initialize under ``_write_lock``; returns ``(quarantined_path, handlers)`` to invoke outside lock."""
        if self._initialized:
            return None, ()
        try:
            with self._pool.checkout() as conn:
                rows = conn.execute("PRAGMA quick_check(1)").fetchall()
                if rows != [("ok",)]:
                    raise StateDBError(
                        f"Integrity check failed for {self.path}: {rows!r}",
                        sqlite_errorcode=getattr(sqlite3, "SQLITE_CORRUPT", 11),
                    )
                self._negotiate_journal_mode_locked(conn)
                self._init_schema_locked(conn)
                _tighten_sidecars(self.path)
                self._initialized = True
                return None, ()
        except (StateDBError, sqlite3.Error) as exc:
            cause = exc.__cause__ if isinstance(exc, StateDBError) and exc.__cause__ is not None else exc
            if not (_is_corruption_error(exc) or _is_corruption_error(cause)):
                if isinstance(exc, StateDBError):
                    raise
                raise _wrap_sqlite_error(exc, f"Cannot initialize state database {self.path}") from exc
            quarantined = self._quarantine_corrupt_locked()
            try:
                with self._pool.checkout() as conn:
                    self._negotiate_journal_mode_locked(conn)
                    self._init_schema_locked(conn)
                    _tighten_sidecars(self.path)
                    self._initialized = True
            except sqlite3.Error as recreate_exc:
                raise _wrap_sqlite_error(
                    recreate_exc, f"Cannot recreate state database {self.path} after quarantine"
                ) from recreate_exc
            return quarantined, tuple(self._corruption_handlers)

    def ensure_ready(self) -> None:
        """Open, integrity-check, negotiate journal mode, and initialize schema once per open lifecycle."""
        if self._initialized:
            return
        with self._write_lock:
            quarantined, handlers = self._ensure_ready_locked()
        if quarantined is not None:
            for handler in handlers:
                handler(quarantined)

    @contextmanager
    def _transaction(self, conn: sqlite3.Connection, begin_sql: str, label: str) -> Iterator[sqlite3.Connection]:
        try:
            conn.execute(begin_sql)
        except sqlite3.Error as exc:
            raise _wrap_sqlite_error(exc, f"Cannot begin {label} transaction on {self.path}") from exc
        try:
            yield conn
        except sqlite3.Error as exc:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise _wrap_sqlite_error(exc, f"{label.capitalize()} failed on {self.path}") from exc
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise
        else:
            try:
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise _wrap_sqlite_error(exc, f"Commit failed on {self.path}") from exc

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """Execute a consistent multi-statement read snapshot inside an explicit ``BEGIN`` transaction."""
        self.ensure_ready()
        with self._pool.checkout() as conn:
            with self._transaction(conn, "BEGIN", "read") as tx_conn:
                yield tx_conn

    @contextmanager
    def write(self, *, on_commit: Callable[[], None] | None = None) -> Iterator[sqlite3.Connection]:
        """Execute an exclusive write transaction under non-reentrant ``_write_lock`` + ``BEGIN IMMEDIATE``.

        If ``on_commit`` is supplied, it runs while still holding ``_write_lock`` immediately after
        ``COMMIT`` succeeds (and never runs if the transaction rolls back).
        """
        while True:
            with self._write_lock:
                quarantined, handlers = self._ensure_ready_locked()
                if quarantined is None:
                    with self._pool.checkout() as conn:
                        with self._transaction(conn, "BEGIN IMMEDIATE", "write") as tx_conn:
                            yield tx_conn
                    if on_commit is not None:
                        on_commit()
                    return
            for handler in handlers:
                handler(quarantined)

    def read_revision(self, conn: sqlite3.Connection, store: str) -> int:
        row = conn.execute("SELECT rev FROM store_revisions WHERE store = ?", (store,)).fetchone()
        return int(row[0]) if row else 0

    def bump_revision(self, conn: sqlite3.Connection, store: str) -> int:
        conn.execute(
            """
            INSERT INTO store_revisions(store, rev) VALUES (?, 1)
            ON CONFLICT(store) DO UPDATE SET rev = rev + 1
            """,
            (store,),
        )
        return self.read_revision(conn, store)

    def cache_token(self, conn: sqlite3.Connection, store: str) -> CacheToken:
        """Cross-thread/cross-process cache key validated inside the caller's read transaction."""
        return CacheToken(self.path, self._generation, self.read_revision(conn, store))

    def _migration_row_count(self, store: str) -> int | None:
        with self.read() as conn:
            row = conn.execute("SELECT row_count FROM schema_migrations WHERE store = ?", (store,)).fetchone()
            return int(row[0]) if row is not None else None

    def is_migrated(self, store: str) -> bool:
        return self._migration_row_count(store) is not None

    def ensure_store_migrated(self, store: str, migrator: Callable[[StateDB], Any]) -> None:
        """Run ``migrator`` once per open lifecycle until ``store`` is recorded in ``schema_migrations``."""
        with self._migrated_stores_lock:
            if store in self._migrated_stores:
                return
            gen = self._generation
        migrator(self)
        if self.is_migrated(store):
            with self._migrated_stores_lock:
                if self._generation == gen:
                    self._migrated_stores.add(store)

    def get_cache_entry_in(self, conn: sqlite3.Connection, store: str, key: str) -> Any | None:
        row = conn.execute(
            "SELECT payload_json FROM cache_entries WHERE store = ? AND key = ?",
            (store, str(key)),
        ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row[0])
        except (ValueError, RecursionError):
            log.warning("Ignoring corrupt JSON payload in cache_entries(%r, %r)", store, key)
            return None

    def get_cache_entries_in(
        self,
        conn: sqlite3.Connection,
        store: str,
        keys: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        results: dict[str, Any] = {}
        if keys is None:
            rows = conn.execute("SELECT key, payload_json FROM cache_entries WHERE store = ?", (store,)).fetchall()
            for row_key, raw in rows:
                try:
                    results[str(row_key)] = json.loads(raw)
                except (ValueError, RecursionError):
                    log.warning("Ignoring corrupt JSON payload in cache_entries(%r, %r)", store, row_key)
            return results
        unique_keys = list(dict.fromkeys(str(k) for k in keys))
        if not unique_keys:
            return results
        for start in range(0, len(unique_keys), _CACHE_KEY_CHUNK):
            chunk = unique_keys[start : start + _CACHE_KEY_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT key, payload_json FROM cache_entries WHERE store = ? AND key IN ({placeholders})",
                (store, *chunk),
            ).fetchall()
            for row_key, raw in rows:
                try:
                    results[str(row_key)] = json.loads(raw)
                except (ValueError, RecursionError):
                    log.warning("Ignoring corrupt JSON payload in cache_entries(%r, %r)", store, row_key)
        return results

    def upsert_cache_entries_in(
        self,
        conn: sqlite3.Connection,
        store: str,
        items: Mapping[str, Any],
        *,
        updated_at: str | None = None,
        updated_at_fn: Callable[[Any], str] | None = None,
    ) -> int:
        if not items:
            return 0
        default_ts = updated_at or datetime.now(timezone.utc).isoformat()
        rows = [
            (
                store,
                str(key),
                json.dumps(value, separators=(",", ":")),
                (updated_at_fn(value) if updated_at_fn is not None else "") or default_ts,
            )
            for key, value in items.items()
        ]
        conn.executemany(
            """
            INSERT INTO cache_entries(store, key, payload_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(store, key) DO UPDATE SET
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            rows,
        )
        self.bump_revision(conn, store)
        return len(rows)

    def get_cache_entry(self, store: str, key: str) -> Any | None:
        with self.read() as conn:
            return self.get_cache_entry_in(conn, store, key)

    def get_cache_entries(self, store: str, keys: Sequence[str] | None = None) -> dict[str, Any]:
        with self.read() as conn:
            return self.get_cache_entries_in(conn, store, keys)

    def set_cache_entry(self, store: str, key: str, value: Any, *, updated_at: str | None = None) -> None:
        with self.write() as conn:
            self.upsert_cache_entries_in(conn, store, {str(key): value}, updated_at=updated_at)

    def set_cache_entries(
        self,
        store: str,
        items: Mapping[str, Any],
        *,
        updated_at: str | None = None,
        updated_at_fn: Callable[[Any], str] | None = None,
    ) -> int:
        if not items:
            return 0
        with self.write() as conn:
            return self.upsert_cache_entries_in(
                conn,
                store,
                items,
                updated_at=updated_at,
                updated_at_fn=updated_at_fn,
            )

    def delete_cache_entry(self, store: str, key: str) -> bool:
        with self.write() as conn:
            cur = conn.execute("DELETE FROM cache_entries WHERE store = ? AND key = ?", (store, str(key)))
            if cur.rowcount:
                self.bump_revision(conn, store)
                return True
            return False

    def clear_cache_store(self, store: str) -> int:
        with self.write() as conn:
            cur = conn.execute("DELETE FROM cache_entries WHERE store = ?", (store,))
            if cur.rowcount:
                self.bump_revision(conn, store)
            return int(cur.rowcount)

    def migrate_json_dict_cache(
        self,
        store: str,
        source_path: Path,
        *,
        updated_at_fn: Callable[[Any], str] | None = None,
        value_filter: Callable[[Any], bool] | None = None,
    ) -> bool:
        """One-time idempotent migration from a flat JSON object file into ``cache_entries``."""

        def _load_rows(path: Path) -> list[tuple[str, str, str, str]]:
            try:
                raw = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                raise
            except UnicodeDecodeError as exc:
                raise LegacyStoreFormatError(f"Invalid UTF-8 in {path}") from exc
            except OSError as exc:
                raise StateDBError(f"Cannot read legacy cache {path}: {exc}") from exc
            try:
                parsed = json.loads(raw)
            except (ValueError, RecursionError) as exc:
                raise LegacyStoreFormatError(f"Invalid JSON in {path}") from exc
            if not isinstance(parsed, dict):
                raise LegacyStoreFormatError(f"Invalid JSON in {path}: expected object")
            now_iso = datetime.now(timezone.utc).isoformat()
            rows: list[tuple[str, str, str, str]] = []
            for key, value in parsed.items():
                if value_filter is not None and not value_filter(value):
                    continue
                ts = (updated_at_fn(value) if updated_at_fn is not None else "") or now_iso
                rows.append((store, str(key), json.dumps(value, separators=(",", ":")), ts))
            return rows

        def _insert_rows(conn: sqlite3.Connection, rows: Sequence[tuple[str, str, str, str]]) -> int:
            if not rows:
                return 0
            cur = conn.executemany(
                "INSERT INTO cache_entries(store, key, payload_json, updated_at) VALUES (?, ?, ?, ?)",
                rows,
            )
            return int(cur.rowcount)

        return self.migrate_store(store, source_path, _load_rows, _insert_rows)

    @staticmethod
    def _decode_movie_payload(tmdb_id: str, raw: str, *, strict: bool = False) -> dict[str, Any] | None:
        try:
            parsed = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            if strict:
                raise StateDBError(f"Corrupt JSON payload in movies_state({tmdb_id!r}): {exc}") from exc
            log.warning("Ignoring corrupt JSON payload in movies_state(%r)", tmdb_id)
            return None
        if not isinstance(parsed, dict):
            if strict:
                raise StateDBError(f"Expected JSON object in movies_state({tmdb_id!r}), got {type(parsed).__name__}")
            log.warning("Ignoring non-object payload in movies_state(%r)", tmdb_id)
            return None
        return parsed

    def get_movie_in(
        self,
        conn: sqlite3.Connection,
        tmdb_id: int | str,
        *,
        strict: bool = False,
    ) -> dict[str, Any] | None:
        key = str(tmdb_id)
        row = conn.execute("SELECT payload_json FROM movies_state WHERE tmdb_id = ?", (key,)).fetchone()
        if row is None:
            return None
        return self._decode_movie_payload(key, row[0], strict=strict)

    def get_movie(self, tmdb_id: int | str, *, strict: bool = False) -> dict[str, Any] | None:
        with self.read() as conn:
            return self.get_movie_in(conn, tmdb_id, strict=strict)

    def get_movies_in(
        self,
        conn: sqlite3.Connection,
        tmdb_ids: Sequence[int | str],
        *,
        strict: bool = False,
    ) -> dict[str, dict[str, Any]]:
        unique_keys = list(dict.fromkeys(str(k) for k in tmdb_ids))
        out: dict[str, dict[str, Any]] = {}
        for start in range(0, len(unique_keys), _CACHE_KEY_CHUNK):
            chunk = unique_keys[start : start + _CACHE_KEY_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT tmdb_id, payload_json FROM movies_state WHERE tmdb_id IN ({placeholders})",
                chunk,
            ).fetchall()
            for key, raw in rows:
                decoded = self._decode_movie_payload(str(key), raw, strict=strict)
                if decoded is not None:
                    out[str(key)] = decoded
        return out

    def get_all_movies_in(self, conn: sqlite3.Connection, *, strict: bool = False) -> dict[str, dict[str, Any]]:
        rows = conn.execute("SELECT tmdb_id, payload_json FROM movies_state").fetchall()
        out: dict[str, dict[str, Any]] = {}
        for key, raw in rows:
            decoded = self._decode_movie_payload(str(key), raw, strict=strict)
            if decoded is not None:
                out[str(key)] = decoded
        return out

    def get_all_movies(self, *, strict: bool = False) -> dict[str, dict[str, Any]]:
        with self.read() as conn:
            return self.get_all_movies_in(conn, strict=strict)

    def read_movies_cached(
        self,
        cached: tuple[CacheToken, dict[str, dict[str, Any]]] | None,
    ) -> tuple[CacheToken, dict[str, dict[str, Any]]]:
        """Validate ``cached`` against ``store_revisions['movies']`` and read all rows in one snapshot."""
        with self.read() as conn:
            token = self.cache_token(conn, MOVIES_STORE)
            if cached is not None and cached[0] == token:
                return cached
            return token, self.get_all_movies_in(conn)

    def upsert_movies_in(
        self,
        conn: sqlite3.Connection,
        items: Mapping[str, Mapping[str, Any]],
        *,
        updated_at: str | None = None,
    ) -> int:
        if not items:
            return 0
        ts = updated_at or datetime.now(timezone.utc).isoformat()
        rows = [(str(key), json.dumps(dict(value), separators=(",", ":")), ts) for key, value in items.items()]
        conn.executemany(
            """
            INSERT INTO movies_state(tmdb_id, payload_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(tmdb_id) DO UPDATE SET
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            rows,
        )
        self.bump_revision(conn, MOVIES_STORE)
        return len(rows)

    def migrate_movies_file(self, source_path: Path) -> bool:
        """One-time idempotent migration from ``movies.json`` into ``movies_state``.

        Fails closed with ``LegacyStoreFormatError`` on corrupt/non-UTF-8/invalid-shape JSON so
        durable movie replacement/pending-import records are never silently dropped.
        """

        def _load_rows(src: Path) -> list[tuple[str, str, str]]:
            try:
                raw_text = src.read_text(encoding="utf-8")
            except FileNotFoundError:
                raise
            except UnicodeDecodeError as exc:
                raise LegacyStoreFormatError(f"Non-UTF-8 bytes in {src}: {exc}") from exc
            except OSError as exc:
                raise StateDBError(f"Cannot read legacy {src}: {exc}") from exc
            try:
                parsed = json.loads(raw_text)
            except (ValueError, RecursionError) as exc:
                raise LegacyStoreFormatError(f"Invalid JSON in {src}: {exc}") from exc
            if not isinstance(parsed, dict):
                raise LegacyStoreFormatError(f"Expected JSON object in {src}, got {type(parsed).__name__}")
            now_iso = datetime.now(timezone.utc).isoformat()
            rows: list[tuple[str, str, str]] = []
            for key, value in parsed.items():
                if not isinstance(value, dict):
                    raise LegacyStoreFormatError(
                        f"Expected JSON object for movie {key!r} in {src}, got {type(value).__name__}"
                    )
                rows.append((str(key), json.dumps(value, separators=(",", ":")), now_iso))
            return rows

        def _insert_rows(conn: sqlite3.Connection, rows: Sequence[tuple[str, str, str]]) -> int:
            if not rows:
                return 0
            cur = conn.executemany(
                "INSERT INTO movies_state(tmdb_id, payload_json, updated_at) VALUES (?, ?, ?)",
                rows,
            )
            return int(cur.rowcount)

        return self.migrate_store(MOVIES_STORE, source_path, _load_rows, _insert_rows)

    @staticmethod
    def _decode_inbox_payload(raw: str, *, strict: bool = False) -> dict[str, Any] | None:
        try:
            parsed = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            if strict:
                raise StateDBError(f"Corrupt JSON payload in inbox_items: {exc}") from exc
            log.warning("Ignoring corrupt JSON payload in inbox_items")
            return None
        if not isinstance(parsed, dict):
            if strict:
                raise StateDBError(f"Expected JSON object in inbox_items, got {type(parsed).__name__}")
            log.warning("Ignoring non-object payload in inbox_items")
            return None
        return parsed

    def read_inbox_in(self, conn: sqlite3.Connection, *, strict: bool = False) -> dict[str, Any]:
        meta = conn.execute("SELECT read_at FROM inbox_meta WHERE id = 1").fetchone()
        read_at = meta[0] if meta is not None else None
        rows = conn.execute("SELECT payload_json FROM inbox_items ORDER BY seq DESC").fetchall()
        items: list[dict[str, Any]] = []
        for (raw,) in rows:
            decoded = self._decode_inbox_payload(raw, strict=strict)
            if decoded is not None:
                items.append(decoded)
        return {"read_at": read_at, "items": items}

    def read_inbox(self, *, strict: bool = False) -> dict[str, Any]:
        with self.read() as conn:
            return self.read_inbox_in(conn, strict=strict)

    def list_inbox_rows_with_seq(self) -> tuple[str | None, list[tuple[int, dict[str, Any]]]]:
        with self.read() as conn:
            meta = conn.execute("SELECT read_at FROM inbox_meta WHERE id = 1").fetchone()
            read_at = meta[0] if meta is not None else None
            rows = conn.execute("SELECT seq, payload_json FROM inbox_items ORDER BY seq DESC").fetchall()
            out: list[tuple[int, dict[str, Any]]] = []
            for seq, raw in rows:
                decoded = self._decode_inbox_payload(raw, strict=False)
                if decoded is not None:
                    out.append((int(seq), decoded))
            return read_at, out

    def inbox_counts(self) -> tuple[int, int]:
        """Return ``(pending_audio_questions, unread_count)`` in one indexed read transaction."""
        with self.read() as conn:
            questions_row = conn.execute(
                "SELECT COUNT(*) FROM inbox_items WHERE action_kind = 'confirm-audio' AND action_done = 0"
            ).fetchone()
            unread_row = conn.execute(
                "SELECT COUNT(*) FROM inbox_items "
                "WHERE at > COALESCE((SELECT read_at FROM inbox_meta WHERE id = 1), '')"
            ).fetchone()
            return (
                int(questions_row[0]) if questions_row else 0,
                int(unread_row[0]) if unread_row else 0,
            )

    def inbox_audio_question_count(self) -> int:
        with self.read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM inbox_items WHERE action_kind = 'confirm-audio' AND action_done = 0"
            ).fetchone()
            return int(row[0]) if row else 0

    def inbox_unread_count(self) -> int:
        with self.read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM inbox_items "
                "WHERE at > COALESCE((SELECT read_at FROM inbox_meta WHERE id = 1), '')"
            ).fetchone()
            return int(row[0]) if row else 0

    def replace_inbox_in(
        self,
        conn: sqlite3.Connection,
        read_at: str | None,
        items: Sequence[Mapping[str, Any]],
    ) -> None:
        conn.execute(
            """
            INSERT INTO inbox_meta(id, read_at) VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET read_at = excluded.read_at
            """,
            (str(read_at) if read_at else None,),
        )
        conn.execute("DELETE FROM inbox_items")
        seen_ids: set[str] = set()
        rows = [_inbox_row_from_item(item, seen_ids) for item in reversed(items) if isinstance(item, Mapping)]
        if rows:
            conn.executemany(
                """
                INSERT INTO inbox_items(id, at, level, dedupe_key, action_kind, action_done, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        self.bump_revision(conn, INBOX_STORE)

    def _prune_inbox_in(self, conn: sqlite3.Connection, *, too_old: str, keep: int) -> None:
        conn.execute("DELETE FROM inbox_items WHERE at < ?", (too_old,))
        conn.execute(
            "DELETE FROM inbox_items WHERE seq NOT IN (SELECT seq FROM inbox_items ORDER BY seq DESC LIMIT ?)",
            (int(keep),),
        )

    def inbox_add_item(self, item: Mapping[str, Any], *, too_old: str, keep: int) -> None:
        with self.write() as conn:
            dedupe_raw = item.get("key")
            if dedupe_raw:
                conn.execute("DELETE FROM inbox_items WHERE dedupe_key = ?", (str(dedupe_raw),))
            existing_id = str(item.get("id") or "")
            seen_ids: set[str] = set()
            if existing_id:
                if conn.execute("SELECT 1 FROM inbox_items WHERE id = ?", (existing_id,)).fetchone() is not None:
                    seen_ids.add(existing_id)
            row = _inbox_row_from_item(item, seen_ids)
            conn.execute(
                """
                INSERT INTO inbox_items(id, at, level, dedupe_key, action_kind, action_done, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                row,
            )
            self._prune_inbox_in(conn, too_old=too_old, keep=keep)
            self.bump_revision(conn, INBOX_STORE)

    def inbox_resolve_key(self, key: str, *, too_old: str, keep: int) -> int:
        with self.write() as conn:
            updated = 0
            if key:
                rows = conn.execute("SELECT seq, payload_json FROM inbox_items WHERE action_done = 0").fetchall()
                updates: list[tuple[str, int]] = []
                for seq, raw in rows:
                    item = self._decode_inbox_payload(raw, strict=True)
                    if item is None:
                        continue
                    action = item.get("action")
                    if isinstance(action, dict) and key in (action.get("code"), action.get("id")):
                        action["done"] = True
                        updates.append((json.dumps(item, separators=(",", ":")), int(seq)))
                if updates:
                    conn.executemany(
                        "UPDATE inbox_items SET action_done = 1, payload_json = ? WHERE seq = ?",
                        updates,
                    )
                    updated = len(updates)
            self._prune_inbox_in(conn, too_old=too_old, keep=keep)
            self.bump_revision(conn, INBOX_STORE)
            return updated

    def update_inbox_items_by_seq(self, updates: Sequence[tuple[int, Mapping[str, Any]]]) -> int:
        if not updates:
            return 0
        with self.write() as conn:
            rows = []
            for seq, item in updates:
                action = item.get("action") if isinstance(item.get("action"), Mapping) else None
                action_kind_raw = action.get("kind") if action else None
                action_kind = str(action_kind_raw) if action_kind_raw else None
                action_done = 1 if (action and bool(action.get("done"))) else 0
                rows.append(
                    (
                        str(item.get("at") or ""),
                        str(item.get("level") or ""),
                        str(item["key"]) if item.get("key") else None,
                        action_kind,
                        action_done,
                        json.dumps(dict(item), separators=(",", ":")),
                        int(seq),
                    )
                )
            conn.executemany(
                """
                UPDATE inbox_items
                SET at = ?, level = ?, dedupe_key = ?, action_kind = ?, action_done = ?, payload_json = ?
                WHERE seq = ?
                """,
                rows,
            )
            self.bump_revision(conn, INBOX_STORE)
            return len(rows)

    def delete_inbox_items_by_seq(self, seqs: Sequence[int]) -> int:
        unique_seqs = list(dict.fromkeys(int(s) for s in seqs))
        if not unique_seqs:
            return 0
        with self.write() as conn:
            deleted = 0
            for start in range(0, len(unique_seqs), _CACHE_KEY_CHUNK):
                chunk = unique_seqs[start : start + _CACHE_KEY_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(f"DELETE FROM inbox_items WHERE seq IN ({placeholders})", chunk)
                deleted += int(cur.rowcount)
            if deleted:
                self.bump_revision(conn, INBOX_STORE)
            return deleted

    def migrate_inbox_file(self, source_path: Path) -> bool:
        """One-time idempotent migration from ``inbox.json`` into ``inbox_meta`` and ``inbox_items``."""
        loaded_read_at: list[str | None] = [None]

        def _load_rows(src: Path) -> list[tuple[Any, ...]]:
            try:
                raw_text = src.read_text(encoding="utf-8")
            except FileNotFoundError:
                raise
            except UnicodeDecodeError as exc:
                raise LegacyStoreFormatError(f"Non-UTF-8 bytes in {src}: {exc}") from exc
            except OSError as exc:
                raise StateDBError(f"Cannot read legacy {src}: {exc}") from exc
            try:
                parsed = json.loads(raw_text)
            except (ValueError, RecursionError) as exc:
                raise LegacyStoreFormatError(f"Invalid JSON in {src}: {exc}") from exc
            if not isinstance(parsed, dict):
                raise LegacyStoreFormatError(f"Expected JSON object in {src}, got {type(parsed).__name__}")
            read_at_raw = parsed.get("read_at")
            loaded_read_at[0] = str(read_at_raw) if read_at_raw else None
            raw_items = parsed.get("items")
            if raw_items is None:
                items: list[Any] = []
            elif isinstance(raw_items, list):
                items = raw_items
            else:
                raise LegacyStoreFormatError(f"Expected list for 'items' in {src}, got {type(raw_items).__name__}")
            seen_ids: set[str] = set()
            rows: list[tuple[Any, ...]] = []
            for item in reversed(items):
                if not isinstance(item, Mapping):
                    raise LegacyStoreFormatError(
                        f"Expected JSON object for inbox item in {src}, got {type(item).__name__}"
                    )
                rows.append(_inbox_row_from_item(item, seen_ids))
            return rows

        def _insert_rows(conn: sqlite3.Connection, rows: Sequence[tuple[Any, ...]]) -> int:
            conn.execute(
                """
                INSERT INTO inbox_meta(id, read_at) VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET read_at = excluded.read_at
                """,
                (loaded_read_at[0],),
            )
            if not rows:
                return 0
            cur = conn.executemany(
                """
                INSERT INTO inbox_items(id, at, level, dedupe_key, action_kind, action_done, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            return int(cur.rowcount)

        return self.migrate_store(INBOX_STORE, source_path, _load_rows, _insert_rows)

    def record_availability_membership_locked(
        self,
        store: str,
        tvdb_key: str,
        started_ns: int,
        current_tags: Sequence[str],
    ) -> None:
        """Record observed service membership; caller must hold ``self._write_lock``."""
        tags = sorted({str(t).strip() for t in current_tags if isinstance(t, str) and t.strip()})
        key = (store, str(tvdb_key))
        prev = self._availability_membership_seen.get(key)
        if prev is None or started_ns >= prev[0]:
            self._availability_membership_seen[key] = (started_ns, tags)

    def get_availability_membership_locked(self, store: str, tvdb_key: str) -> tuple[int, list[str]] | None:
        """Read observed service membership; caller must hold ``self._write_lock``."""
        found = self._availability_membership_seen.get((store, str(tvdb_key)))
        return (found[0], list(found[1])) if found is not None else None

    def record_availability_membership(
        self,
        store: str,
        tvdb_key: str,
        started_ns: int,
        current_tags: Sequence[str],
    ) -> None:
        with self._write_lock:
            self.record_availability_membership_locked(store, tvdb_key, started_ns, current_tags)

    def get_availability_membership(self, store: str, tvdb_key: str) -> tuple[int, list[str]] | None:
        with self._write_lock:
            return self.get_availability_membership_locked(store, tvdb_key)

    @staticmethod
    def _decode_run_payload(
        run_id: str,
        raw: str,
        *,
        loads: Callable[[str], Any] = json.loads,
    ) -> dict[str, Any] | None:
        try:
            parsed = loads(raw)
        except (ValueError, RecursionError):
            log.warning("Ignoring corrupt JSON payload in runs(%r)", run_id)
            return None
        return parsed if isinstance(parsed, dict) else None

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute("SELECT payload_json FROM runs WHERE id = ?", (str(run_id),)).fetchone()
            if row is None:
                return None
            return self._decode_run_payload(str(run_id), row[0])

    def run_exists(self, run_id: str) -> bool:
        with self.read() as conn:
            return conn.execute("SELECT 1 FROM runs WHERE id = ? LIMIT 1", (str(run_id),)).fetchone() is not None

    def run_is_ended(self, run_id: str) -> bool:
        with self.read() as conn:
            row = conn.execute("SELECT ended FROM runs WHERE id = ? LIMIT 1", (str(run_id),)).fetchone()
            return bool(row and row[0])

    def upsert_run(self, run_id: str, card: Mapping[str, Any]) -> None:
        with self.write() as conn:
            rev = self.bump_revision(conn, RUNS_STORE)
            conn.execute(_RUN_UPSERT_SQL, _run_row_from_card(run_id, card, rev=rev))

    def upsert_runs(self, items: Sequence[tuple[str, Mapping[str, Any]]]) -> int:
        if not items:
            return 0
        with self.write() as conn:
            rev = self.bump_revision(conn, RUNS_STORE)
            rows = [_run_row_from_card(run_id, card, rev=rev) for run_id, card in items]
            conn.executemany(_RUN_UPSERT_SQL, rows)
        return len(rows)

    def delete_runs(self, run_ids: Sequence[str]) -> int:
        unique_ids = list(dict.fromkeys(str(rid) for rid in run_ids if rid))
        if not unique_ids:
            return 0
        deleted = 0
        with self.write() as conn:
            for start in range(0, len(unique_ids), _CACHE_KEY_CHUNK):
                chunk = unique_ids[start : start + _CACHE_KEY_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(f"DELETE FROM runs WHERE id IN ({placeholders})", chunk)
                deleted += int(cur.rowcount)
            if deleted:
                self.bump_revision(conn, RUNS_STORE)
        return deleted

    def read_runs_incremental(
        self,
        cached_token: CacheToken | None,
        cached_entries: dict[str, tuple[int, dict[str, Any]]],
        *,
        loads: Callable[[str], Any] = json.loads,
    ) -> tuple[CacheToken, list[dict[str, Any]], bool]:
        """Read all run cards newest-first inside one snapshot, parsing only changed/new rows."""
        with self.read() as conn:
            token = self.cache_token(conn, RUNS_STORE)
            if cached_token is not None and token == cached_token:
                return token, [], False
            if (
                cached_token is None
                or cached_token.path != token.path
                or cached_token.generation != token.generation
                or token.revision < cached_token.revision
            ):
                cached_entries.clear()
            revs = conn.execute("SELECT id, rev FROM runs ORDER BY id DESC").fetchall()
            ordered_ids = [str(row[0]) for row in revs]
            dirty_ids = [
                str(run_id)
                for run_id, rev in revs
                if (hit := cached_entries.get(str(run_id))) is None or hit[0] != int(rev)
            ]
            if dirty_ids:
                for start in range(0, len(dirty_ids), _CACHE_KEY_CHUNK):
                    chunk = dirty_ids[start : start + _CACHE_KEY_CHUNK]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT id, rev, payload_json FROM runs WHERE id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    for run_id, rev, raw in rows:
                        key = str(run_id)
                        parsed = self._decode_run_payload(key, raw, loads=loads)
                        if parsed is not None:
                            cached_entries[key] = (int(rev), parsed)
                        else:
                            cached_entries.pop(key, None)
            seen = set(ordered_ids)
            if len(cached_entries) > len(seen):
                for stale in list(cached_entries):
                    if stale not in seen:
                        cached_entries.pop(stale, None)
            cards = [cached_entries[run_id][1] for run_id in ordered_ids if run_id in cached_entries]
            return token, cards, True

    def list_run_ids_desc(self) -> list[str]:
        with self.read() as conn:
            return [str(row[0]) for row in conn.execute("SELECT id FROM runs ORDER BY id DESC").fetchall()]

    def list_all_runs_with_ids(self) -> list[tuple[str, dict[str, Any]]]:
        results: list[tuple[str, dict[str, Any]]] = []
        with self.read() as conn:
            rows = conn.execute("SELECT id, payload_json FROM runs ORDER BY id DESC").fetchall()
            for run_id, raw in rows:
                parsed = self._decode_run_payload(str(run_id), raw)
                if parsed is not None:
                    results.append((str(run_id), parsed))
        return results

    def list_recent_runs(self, limit: int) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        results: list[dict[str, Any]] = []
        with self.read() as conn:
            rows = conn.execute("SELECT id, payload_json FROM runs ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
            for run_id, raw in rows:
                parsed = self._decode_run_payload(str(run_id), raw)
                if parsed is not None:
                    results.append(parsed)
        return results

    def list_runs_by_episode_with_ids(
        self,
        tvdb_id: int,
        sxxeyy: str,
        instance: str = "",
        *,
        ascending: bool = True,
    ) -> list[tuple[str, dict[str, Any]]]:
        bounded = _opt_sqlite_int(tvdb_id)
        if bounded is None:
            return []
        order = "ASC" if ascending else "DESC"
        results: list[tuple[str, dict[str, Any]]] = []
        with self.read() as conn:
            rows = conn.execute(
                f"SELECT id, payload_json FROM runs WHERE tvdb_id = ? AND sxxeyy = ? AND instance = ? ORDER BY id {order}",
                (bounded, str(sxxeyy), str(instance or "")),
            ).fetchall()
            for run_id, raw in rows:
                parsed = self._decode_run_payload(str(run_id), raw)
                if parsed is not None:
                    results.append((str(run_id), parsed))
        return results

    def list_runs_by_episode(
        self,
        tvdb_id: int,
        sxxeyy: str,
        instance: str = "",
        *,
        ascending: bool = True,
    ) -> list[dict[str, Any]]:
        return [
            card
            for _, card in self.list_runs_by_episode_with_ids(
                tvdb_id,
                sxxeyy,
                instance,
                ascending=ascending,
            )
        ]

    def list_runs_by_batches(self, batches: Sequence[str]) -> list[dict[str, Any]]:
        unique_batches = list(dict.fromkeys(str(b) for b in batches if b))
        if not unique_batches:
            return []
        matched: list[tuple[str, dict[str, Any]]] = []
        with self.read() as conn:
            for start in range(0, len(unique_batches), _CACHE_KEY_CHUNK):
                chunk = unique_batches[start : start + _CACHE_KEY_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT id, payload_json FROM runs WHERE batch IN ({placeholders}) ORDER BY id DESC",
                    chunk,
                ).fetchall()
                for run_id, raw in rows:
                    parsed = self._decode_run_payload(str(run_id), raw)
                    if parsed is not None:
                        matched.append((str(run_id), parsed))
        matched.sort(key=lambda item: item[0], reverse=True)
        return [card for _, card in matched]

    def query_runs_paginated(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
        outcome: str = "all",
        run_id: str | None = None,
        active_runs: Collection[str] = (),
        queued_cards: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        """Query paginated, filtered run history plus counts, paused progress, and batch failures in one snapshot."""
        if outcome not in RUN_OUTCOME_FILTERS:
            raise ValueError(f"Unsupported outcome filter: {outcome!r}")
        active_set = frozenset(str(r) for r in active_runs if r)
        active_list = sorted(active_set)

        def _normalize(rid: str, ended_val: str | None, parsed: dict[str, Any]) -> dict[str, Any]:
            if ended_val:
                return parsed
            return {**parsed, "outcome": "running" if rid in active_set else "interrupted"}

        with self.read() as conn:
            if active_list:
                active_ph = ",".join("?" for _ in active_list)
                v_expr = (
                    f"CASE WHEN (ended IS NOT NULL AND ended != '') THEN COALESCE(outcome, '') "
                    f"WHEN id IN ({active_ph}) THEN 'running' ELSE 'interrupted' END"
                )
                v_params: tuple[Any, ...] = tuple(active_list)
            else:
                v_expr = (
                    "CASE WHEN (ended IS NOT NULL AND ended != '') THEN COALESCE(outcome, '') ELSE 'interrupted' END"
                )
                v_params = ()

            count_row = conn.execute(
                f"""
                SELECT
                    COUNT(*),
                    COALESCE(SUM(CASE WHEN v = 'downloaded' THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN v = 'failed' THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN v IN ('stopped', 'cancelled', 'interrupted') THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN v IN ('kept', 'import') THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN v = 'unavailable' THEN 1 ELSE 0 END), 0)
                FROM (SELECT {v_expr} AS v FROM runs)
                WHERE v != 'running'
                """,
                v_params,
            ).fetchone()
            counts = {
                "all": int(count_row[0]) if count_row else 0,
                "downloaded": int(count_row[1]) if count_row else 0,
                "failed": int(count_row[2]) if count_row else 0,
                "stopped": int(count_row[3]) if count_row else 0,
                "kept": int(count_row[4]) if count_row else 0,
                "unavailable": int(count_row[5]) if count_row else 0,
            }
            total = counts[outcome]

            where_sql = {
                "all": f"({v_expr}) != 'running'",
                "downloaded": f"({v_expr}) = 'downloaded'",
                "failed": f"({v_expr}) = 'failed'",
                "stopped": f"({v_expr}) IN ('stopped', 'cancelled', 'interrupted')",
                "kept": f"({v_expr}) IN ('kept', 'import')",
                "unavailable": f"({v_expr}) = 'unavailable'",
            }[outcome]
            page_rows = conn.execute(
                f"SELECT id, ended, payload_json FROM runs WHERE {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
                (*v_params, int(limit), int(offset)),
            ).fetchall()
            items: list[dict[str, Any]] = []
            for rid, ended_val, raw in page_rows:
                parsed = self._decode_run_payload(str(rid), raw)
                if parsed is not None:
                    items.append(_normalize(str(rid), ended_val, parsed))

            selected: dict[str, Any] | None = None
            if (
                run_id
                and not any(c.get("id") == run_id for c in items)
                and not any(c.get("id") == run_id for c in queued_cards)
            ):
                sel_row = conn.execute("SELECT id, ended, payload_json FROM runs WHERE id = ?", (run_id,)).fetchone()
                if sel_row is not None:
                    parsed = self._decode_run_payload(str(sel_row[0]), sel_row[2])
                    if parsed is not None:
                        selected = _normalize(str(sel_row[0]), sel_row[1], parsed)

            # Paused job progress ("X of Y done") across queued + all history rows for each paused batch.
            queued_by_batch: dict[str, int] = {}
            paused_batches: list[str] = []
            for card in queued_cards:
                batch_val = card.get("batch")
                if not batch_val:
                    continue
                b = str(batch_val)
                queued_by_batch[b] = queued_by_batch.get(b, 0) + 1
                if card.get("paused") and b not in paused_batches:
                    paused_batches.append(b)

            batch_progress: dict[str, dict[str, int]] = {}
            if paused_batches:
                db_counts: dict[str, tuple[int, int]] = {}
                for start in range(0, len(paused_batches), _CACHE_KEY_CHUNK):
                    chunk = paused_batches[start : start + _CACHE_KEY_CHUNK]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"""
                        SELECT
                            batch,
                            COUNT(*),
                            COALESCE(SUM(CASE WHEN ({v_expr}) = 'downloaded' THEN 1 ELSE 0 END), 0)
                        FROM runs
                        WHERE batch IN ({placeholders})
                        GROUP BY batch
                        """,
                        (*v_params, *chunk),
                    ).fetchall()
                    for b_val, b_total, b_done in rows:
                        db_counts[str(b_val)] = (int(b_done), int(b_total))
                for b in paused_batches:
                    done_count, db_total = db_counts.get(b, (0, 0))
                    batch_progress[b] = {"done": done_count, "total": db_total + queued_by_batch.get(b, 0)}

            # Batch failures (newest run per episode in each batch visible on the page) for "Retry N Failed With Options".
            page_batches = list(
                dict.fromkeys(
                    str(c["batch"]) for c in (*items, *([selected] if selected is not None else [])) if c.get("batch")
                )
            )
            batch_failures: dict[str, list[int]] = {}
            if page_batches:
                active_ep_keys: set[tuple[str, Any, str]] = {
                    (str(c.get("instance") or ""), c.get("tvdbId"), str(c.get("sxxeyy") or "")) for c in queued_cards
                }
                if active_list:
                    for start in range(0, len(active_list), _CACHE_KEY_CHUNK):
                        chunk = active_list[start : start + _CACHE_KEY_CHUNK]
                        placeholders = ",".join("?" for _ in chunk)
                        for inst, tvdb_id, sxxeyy in conn.execute(
                            f"SELECT instance, tvdb_id, sxxeyy FROM runs WHERE id IN ({placeholders})",
                            chunk,
                        ).fetchall():
                            active_ep_keys.add((str(inst or ""), tvdb_id, str(sxxeyy or "")))
                queued_batch_eps = {
                    (str(c["batch"]), int(c["episodeId"]))
                    for c in queued_cards
                    if c.get("batch") and type(c.get("episodeId")) is int
                }
                batch_rows: list[tuple[str, str, str | None, str | None, int, Any, str, str]] = []
                for start in range(0, len(page_batches), _CACHE_KEY_CHUNK):
                    chunk = page_batches[start : start + _CACHE_KEY_CHUNK]
                    placeholders = ",".join("?" for _ in chunk)
                    for row in conn.execute(
                        f"""
                        SELECT batch, id, ended, outcome, episode_id, tvdb_id, sxxeyy, instance
                        FROM runs
                        WHERE batch IN ({placeholders}) AND episode_id IS NOT NULL
                        ORDER BY id DESC
                        """,
                        chunk,
                    ).fetchall():
                        batch_rows.append(
                            (
                                str(row[0]),
                                str(row[1]),
                                row[2],
                                row[3],
                                int(row[4]),
                                row[5],
                                str(row[6] or ""),
                                str(row[7] or ""),
                            )
                        )
                batch_rows.sort(key=lambda r: r[1], reverse=True)
                seen_ep: set[tuple[str, int]] = set()
                for b_val, rid, ended_val, row_out, ep_id, tvdb_id, sxxeyy, inst in batch_rows:
                    ep_pair = (b_val, ep_id)
                    if ep_pair in seen_ep:
                        continue
                    seen_ep.add(ep_pair)
                    if ep_pair in queued_batch_eps:
                        continue
                    v_out = (row_out or "") if ended_val else ("running" if rid in active_set else "interrupted")
                    if v_out == "failed" and (inst, tvdb_id, sxxeyy) not in active_ep_keys:
                        batch_failures.setdefault(b_val, []).append(ep_id)

        return {
            "items": items,
            "selected": selected,
            "counts": counts,
            "batch_progress": batch_progress,
            "batch_failures": batch_failures,
            "total": total,
            "has_more": (int(offset) + len(items)) < total,
        }

    def list_claimed_run_jobs(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        with self.read() as conn:
            rows = conn.execute(
                """
                SELECT id, payload_json FROM runs WHERE job_id != ''
                UNION
                SELECT id, payload_json FROM runs WHERE has_unconfirmed_job = 1
                ORDER BY id DESC
                """
            ).fetchall()
            for run_id, raw in rows:
                parsed = self._decode_run_payload(str(run_id), raw)
                if parsed is not None:
                    results.append(parsed)
        return results

    def has_unconfirmed_runs(self) -> bool:
        with self.read() as conn:
            return conn.execute("SELECT 1 FROM runs WHERE has_unconfirmed_job = 1 LIMIT 1").fetchone() is not None

    def latest_run_for_episode(self, episode_id: int, instance: str = "") -> dict[str, Any] | None:
        bounded = _opt_sqlite_int(episode_id)
        if bounded is None:
            return None
        with self.read() as conn:
            row = conn.execute(
                "SELECT id, payload_json FROM runs WHERE episode_id = ? AND instance = ? ORDER BY id DESC LIMIT 1",
                (bounded, str(instance or "")),
            ).fetchone()
            if row is None:
                return None
            return self._decode_run_payload(str(row[0]), row[1])

    def latest_runs_for_episodes(
        self,
        episode_ids: Sequence[int],
        instance: str = "",
    ) -> dict[int, dict[str, Any]]:
        bounded = list(dict.fromkeys(v for eid in episode_ids if (v := _opt_sqlite_int(eid)) is not None))
        if not bounded:
            return {}
        latest: dict[int, tuple[str, dict[str, Any]]] = {}
        inst = str(instance or "")
        with self.read() as conn:
            for start in range(0, len(bounded), _CACHE_KEY_CHUNK):
                chunk = bounded[start : start + _CACHE_KEY_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT id, episode_id, payload_json FROM runs "
                    f"WHERE instance = ? AND episode_id IN ({placeholders}) ORDER BY id DESC",
                    (inst, *chunk),
                ).fetchall()
                for run_id, ep_id, raw in rows:
                    ep_int = int(ep_id)
                    rid = str(run_id)
                    prev = latest.get(ep_int)
                    if prev is not None and prev[0] >= rid:
                        continue
                    parsed = self._decode_run_payload(rid, raw)
                    if parsed is not None:
                        latest[ep_int] = (rid, parsed)
        return {ep_id: pair[1] for ep_id, pair in latest.items()}

    def find_run_backend_by_job_id(self, job_id: str) -> str | None:
        if not job_id:
            return None
        with self.read() as conn:
            row = conn.execute(
                "SELECT backend FROM runs WHERE job_id = ? AND job_id != '' ORDER BY id DESC LIMIT 1",
                (str(job_id),),
            ).fetchone()
            return str(row[0]) if row is not None and row[0] is not None else None

    def migrate_runs_dir(self, runs_dir: Path) -> bool:
        """One-time idempotent migration from ``runs/*.json`` into ``runs`` table.

        Leaves ``*.log`` and ``publish-journals/*.json`` untouched, skips single corrupt JSON files
        (leaving them in place), and moves imported JSON files into ``runs/.migrated-json/`` after
        commit. Finishes interrupted post-commit archives on restart.
        """
        archive_dir = runs_dir / ".migrated-json"

        def _archive_files(paths: Sequence[Path]) -> None:
            if not paths:
                return
            try:
                archive_dir.mkdir(parents=True, exist_ok=True)
                moved = False
                for src in paths:
                    try:
                        os.replace(src, archive_dir / src.name)
                        moved = True
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        log.warning(
                            "Could not archive migrated run card %s to %s: %s",
                            src.name,
                            archive_dir,
                            exc,
                        )
                if moved:
                    fsync_directory(archive_dir, ignore_errnos=FSYNC_UNSUPPORTED_ERRNOS)
                    fsync_directory(runs_dir, ignore_errnos=FSYNC_UNSUPPORTED_ERRNOS)
            except OSError as exc:
                log.warning("Could not finish archiving migrated run cards in %s: %s", runs_dir, exc)

        def _scan_json_files() -> list[Path] | None:
            try:
                st = os.stat(runs_dir)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise StateDBError(f"Cannot inspect legacy runs directory {runs_dir}: {exc}") from exc
            if not stat.S_ISDIR(st.st_mode):
                raise StateDBError(f"Legacy runs path {runs_dir} is not a directory")
            found: list[Path] = []
            try:
                with os.scandir(runs_dir) as entries:
                    for entry in entries:
                        if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False):
                            found.append(Path(entry.path))
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise StateDBError(f"Cannot scan legacy runs directory {runs_dir}: {exc}") from exc
            found.sort(key=lambda p: p.name)
            return found

        migrated_count = self._migration_row_count(RUNS_STORE)
        if migrated_count is not None:
            stragglers = _scan_json_files()
            if stragglers:
                stems = [p.stem for p in stragglers]
                existing_ids: set[str] = set()
                with self.read() as conn:
                    for start in range(0, len(stems), _CACHE_KEY_CHUNK):
                        chunk = stems[start : start + _CACHE_KEY_CHUNK]
                        placeholders = ",".join("?" for _ in chunk)
                        rows = conn.execute(
                            f"SELECT id FROM runs WHERE id IN ({placeholders})",
                            chunk,
                        ).fetchall()
                        existing_ids.update(str(row[0]) for row in rows)
                to_archive = [
                    p
                    for p in stragglers
                    if migrated_count > 0 and p.stem in existing_ids and not (archive_dir / p.name).exists()
                ]
                to_archive_set = set(to_archive)
                unexpected = [p for p in stragglers if p not in to_archive_set]
                if to_archive:
                    with self._write_lock:
                        _archive_files(to_archive)
                if unexpected:
                    log.warning(
                        "Ignoring %d legacy run JSON file(s) in %s after runs store was already migrated to %s",
                        len(unexpected),
                        runs_dir,
                        self.path,
                    )
            return False

        json_files = _scan_json_files()
        if json_files is None:
            now_iso = datetime.now(timezone.utc).isoformat()
            with self.write() as conn:
                if conn.execute("SELECT 1 FROM schema_migrations WHERE store = ?", (RUNS_STORE,)).fetchone():
                    return False
                conn.execute(
                    "INSERT INTO schema_migrations(store, source_path, migrated_at, row_count) VALUES (?, ?, ?, 0)",
                    (RUNS_STORE, str(runs_dir), now_iso),
                )
            return False

        parsed_cards: list[tuple[str, dict[str, Any]]] = []
        imported_paths: list[Path] = []
        for path in json_files:
            try:
                raw = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                continue
            except UnicodeDecodeError as exc:
                log.warning("Skipping corrupt legacy run card %s during SQLite migration: %s", path.name, exc)
                continue
            except OSError as exc:
                raise StateDBError(f"Cannot read legacy run card {path}: {exc}") from exc
            try:
                parsed = json.loads(raw)
            except (ValueError, RecursionError) as exc:
                log.warning("Skipping corrupt legacy run card %s during SQLite migration: %s", path.name, exc)
                continue
            if not isinstance(parsed, dict):
                log.warning("Skipping non-object legacy run card %s during SQLite migration", path.name)
                continue
            parsed_cards.append((path.stem, parsed))
            imported_paths.append(path)

        now_iso = datetime.now(timezone.utc).isoformat()
        with self.write() as conn:
            if conn.execute("SELECT 1 FROM schema_migrations WHERE store = ?", (RUNS_STORE,)).fetchone():
                return False
            inserted = 0
            if parsed_cards:
                rev = self.bump_revision(conn, RUNS_STORE)
                rows_to_insert = [_run_row_from_card(run_id, card, rev=rev) for run_id, card in parsed_cards]
                cur = conn.executemany(_RUN_INSERT_SQL, rows_to_insert)
                inserted = int(cur.rowcount)
                if inserted != len(rows_to_insert):
                    raise StateDBError(
                        f"Migration for {RUNS_STORE!r} inserted {inserted} rows, expected {len(rows_to_insert)}"
                    )
            conn.execute(
                "INSERT INTO schema_migrations(store, source_path, migrated_at, row_count) VALUES (?, ?, ?, ?)",
                (RUNS_STORE, str(runs_dir), now_iso, inserted),
            )

        if imported_paths:
            with self._write_lock:
                _archive_files(imported_paths)
        return bool(parsed_cards)

    def migrate_store(
        self,
        store: str,
        source_path: Path,
        load_rows: Callable[[Path], Sequence[T]],
        insert_rows: Callable[[sqlite3.Connection, Sequence[T]], int],
        *,
        archive_source: Callable[[Path], None] | None = None,
        archive_path: Path | None = None,
    ) -> bool:
        """Idempotently migrate one legacy JSON store into SQLite.

        Uses plain ``INSERT`` with exact row-count verification inside ``BEGIN IMMEDIATE``, then
        archives ``source_path`` to ``<name>.migrated`` after commit. Finishes interrupted
        post-commit renames (when ``row_count > 0``) and warns if a legacy file unexpectedly
        reappears after migration or fresh install.
        """
        archived = archive_path or source_path.with_name(f"{source_path.name}.migrated")

        def _archive_safely(src: Path) -> None:
            if archive_source is not None:
                try:
                    archive_source(src)
                except FileNotFoundError:
                    return
                except OSError as exc:
                    log.warning("Migrated %r into %s but could not archive %s: %s", store, self.path, src, exc)
                return
            was_private = False
            if os.name != "nt":
                with contextlib.suppress(OSError):
                    was_private = (stat.S_IMODE(src.stat().st_mode) & 0o077) == 0
            try:
                os.replace(src, archived)
            except FileNotFoundError:
                return
            except OSError as exc:
                log.warning("Migrated %r into %s but could not archive %s: %s", store, self.path, src, exc)
                return
            if was_private:
                _chmod_private(archived)
            fsync_directory(archived.parent, ignore_errnos=FSYNC_UNSUPPORTED_ERRNOS)

        def _source_exists(path: Path) -> bool:
            try:
                os.stat(path)
                return True
            except FileNotFoundError:
                return False
            except OSError as exc:
                raise StateDBError(f"Cannot inspect legacy file {path}: {exc}") from exc

        migrated_count = self._migration_row_count(store)
        if migrated_count is not None:
            if _source_exists(source_path):
                if migrated_count == 0 or archived.exists():
                    log.warning(
                        "Legacy file %s reappeared after store %r was already migrated to %s; ignoring legacy file",
                        source_path,
                        store,
                        self.path,
                    )
                else:
                    with self._write_lock:
                        if _source_exists(source_path) and not archived.exists():
                            _archive_safely(source_path)
            return False

        if not _source_exists(source_path):
            now_iso = datetime.now(timezone.utc).isoformat()
            with self.write() as conn:
                if conn.execute("SELECT 1 FROM schema_migrations WHERE store = ?", (store,)).fetchone():
                    return False
                conn.execute(
                    "INSERT INTO schema_migrations(store, source_path, migrated_at, row_count) VALUES (?, ?, ?, 0)",
                    (store, str(source_path), now_iso),
                )
            return False

        try:
            rows = load_rows(source_path)
        except FileNotFoundError:
            if self.is_migrated(store):
                return False
            raise
        expected = len(rows)
        now_iso = datetime.now(timezone.utc).isoformat()

        with self.write() as conn:
            if conn.execute("SELECT 1 FROM schema_migrations WHERE store = ?", (store,)).fetchone():
                return False
            inserted = insert_rows(conn, rows)
            if inserted != expected:
                raise StateDBError(f"Migration for {store!r} inserted {inserted} rows, expected {expected}")
            conn.execute(
                "INSERT INTO schema_migrations(store, source_path, migrated_at, row_count) VALUES (?, ?, ?, ?)",
                (store, str(source_path), now_iso, inserted),
            )
            self.bump_revision(conn, store)

        with self._write_lock:
            if source_path.exists():
                _archive_safely(source_path)
        return True

    def migrate_all(self) -> None:
        """Ensure DB is initialized and execute all registered store migrators idempotently."""
        self.ensure_ready()
        with self._write_lock:
            migrators = tuple(self._migrators)
        for _name, fn in migrators:
            fn(self)

    def backup_to(self, dest_path: Path) -> Path:
        """Create a consistent, owner-only (``0o600``) online SQLite snapshot at ``dest_path``."""
        self.ensure_ready()
        if dest_path.resolve(strict=False) == self.path:
            raise StateDBError(f"Backup destination {dest_path} must not overwrite the live state database")
        try:
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=f".{dest_path.name}.", suffix=".tmp", dir=dest_path.parent)
            os.close(fd)
        except OSError as exc:
            raise StateDBError(f"Cannot prepare backup destination {dest_path}: {exc}") from exc
        tmp = Path(tmp_name)
        _chmod_private(tmp)
        dst_conn: sqlite3.Connection | None = None
        try:
            dst_conn = sqlite3.connect(tmp, isolation_level=None)
            with self.read() as src_conn:
                src_conn.backup(dst_conn)
            dst_conn.close()
            dst_conn = None
            _chmod_private(tmp)
            fsync_file(tmp)
            os.replace(tmp, dest_path)
            _chmod_private(dest_path)
            fsync_directory(dest_path.parent, ignore_errnos=FSYNC_UNSUPPORTED_ERRNOS)
            return dest_path
        except sqlite3.Error as exc:
            raise _wrap_sqlite_error(exc, f"Backup of {self.path} to {dest_path} failed") from exc
        finally:
            if dst_conn is not None:
                _close_connections((dst_conn,))
            if tmp.exists():
                with contextlib.suppress(OSError):
                    tmp.unlink()

    def _close_locked(self) -> None:
        self._pool.close_all()
        if self._cfg.journal_mode == "wal" and self.path.exists() and Path(f"{self.path}-wal").exists():
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(self.path, timeout=0.5, isolation_level=None)
                conn.execute("PRAGMA busy_timeout = 500")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except (sqlite3.Error, OSError):
                pass
            finally:
                if conn is not None:
                    _close_connections((conn,))
        self._initialized = False
        self._availability_membership_seen.clear()
        with self._migrated_stores_lock:
            self._generation += 1
            self._migrated_stores.clear()

    def close(self) -> None:
        """Close every tracked connection and run a best-effort WAL TRUNCATE checkpoint under ``_write_lock``."""
        with self._write_lock:
            self._close_locked()

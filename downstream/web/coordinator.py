"""Deep JobCoordinator and LoopSupervisor modules for DownStream's web scheduler.

Consolidates mutable scheduler state, lock ordering, capacity reservations, download slot
fairness, durable ``JobStore`` reconciliation, audio-pass tracking, and background loop
orchestration behind an instantiable command/query interface.

Lock ordering (strictly outer -> inner, never inverted):
1. ``upgrades_lock``
2. ``jobs_lock``
3. ``capacity_lock``
4. ``slots`` (``threading.Condition``)
5. ``state_db._write_lock`` (leaf lock; never acquires coordinator locks or runs network/config I/O)

``config_store.lock`` is independent of the job locks above and never acquires them.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import itertools
import logging
import threading
import time
import uuid
from collections.abc import Callable, Collection, Coroutine, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from downstream.downloader.core.engine import (
    APIErrorCode,
    Engine,
    EngineError,
    RemoteWorkerEngine,
    SyncEngine,
    get_default_engine,
    get_default_loop_bridge,
)
from downstream.web import jobs, recheck, state_db
from downstream.web.config_store import ConfigStore, SettingsSnapshot
from downstream.web.files import no_credentials
from downstream.web.push import Push
from downstream.web.sonarr import HttpSonarrClient, SonarrClient, SonarrTarget

log = logging.getLogger("downstream.web.coordinator")


def _register_default_migrators(db: state_db.StateDB, *, runs_dir: Path | None = None) -> None:
    def _make_checked_cache_migrator(store: str, filename: str) -> Callable[[state_db.StateDB], None]:
        def _migrate(target: state_db.StateDB) -> None:
            try:
                target.migrate_json_dict_cache(
                    store,
                    target.path.parent / filename,
                    updated_at_fn=lambda v: str(v.get("checked") or "") if isinstance(v, Mapping) else "",
                    value_filter=lambda v: isinstance(v, dict),
                )
            except state_db.LegacyStoreFormatError as exc:
                log.warning("Skipping malformed legacy %s: %s", filename, exc)

        return _migrate

    db.register_migrator(
        state_db.AVAILABILITY_STORE,
        _make_checked_cache_migrator(state_db.AVAILABILITY_STORE, "availability_cache.json"),
    )
    db.register_migrator(
        state_db.RUNS_STORE,
        lambda target: target.migrate_runs_dir(runs_dir if runs_dir is not None else target.path.parent / "runs"),
    )
    db.register_migrator(
        state_db.SERVICE_LISTS_STORE,
        _make_checked_cache_migrator(state_db.SERVICE_LISTS_STORE, "service_lists.json"),
    )
    db.register_migrator(
        state_db.TMDB_NETWORKS_STORE,
        _make_checked_cache_migrator(state_db.TMDB_NETWORKS_STORE, "tmdb_networks.json"),
    )

    def _migrate_movies(target: state_db.StateDB) -> None:
        try:
            target.migrate_movies_file(target.path.parent / "movies.json")
        except state_db.LegacyStoreFormatError as exc:
            log.error(
                "Legacy movies.json is malformed (%s); leaving it intact and failing movie writes closed until repaired",
                exc,
            )

    db.register_migrator(state_db.MOVIES_STORE, _migrate_movies)

    def _migrate_inbox(target: state_db.StateDB) -> None:
        try:
            target.migrate_inbox_file(target.path.parent / "inbox.json")
        except state_db.LegacyStoreFormatError as exc:
            log.warning("Skipping malformed legacy inbox.json: %s", exc)

    db.register_migrator(state_db.INBOX_STORE, _migrate_inbox)

    def _migrate_jobs(target: state_db.StateDB) -> None:
        try:
            jobs.migrate_jobs_file(target, target.path.parent / "jobs.json")
        except jobs.JobStoreError as exc:
            log.error(
                "Legacy jobs.json is malformed (%s); leaving it intact and failing job store operations closed until repaired",
                exc,
            )

    db.register_migrator(state_db.JOBS_STORE, _migrate_jobs)
    jobs.register_jobs_corruption_handler(db)


RETRY_FIRST = 10**9  # Retries take negative order numbers so they run before queued manual picks.
DEFAULT_ASKED_AT_ONCE = 20


class SlotCancelledError(RuntimeError):
    """Raised when a run is stopped while waiting for a download slot."""

    def __init__(self, message: str = "Stopped before it started", outcome: str = "cancelled") -> None:
        super().__init__(message)
        self.outcome = outcome


class StartReservation:
    """Scoped start-slot reservation held until a worker adopts it or the context exits."""

    def __init__(self, coordinator: JobCoordinator, batch: str) -> None:
        self._coordinator = coordinator
        self.batch = batch
        self._active = True

    def release(self) -> None:
        with self._coordinator.capacity_lock:
            if not self._active:
                return
            self._active = False
            if self._coordinator._active_reservations.get(self.batch) is self:
                self._coordinator._active_reservations.pop(self.batch, None)
                self._coordinator.reserved_starts.discard(self.batch)
                self._coordinator.release_slot(self.batch, keep_place=True)  # handed over by an audio pass

    def __enter__(self) -> StartReservation:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


class AudioPass:
    """Tracks one batch's background audio-track addition pass and whole-episode fallbacks."""

    def __init__(self, work: Callable[[], None]) -> None:
        self.pending: collections.deque[tuple[int, str, bool]] = collections.deque()
        self.whole: dict[int, str] = {}
        self.marker: dict[str, Any] = {"episodes": [], "stubs": {}, "closed": True}
        self.thread = threading.Thread(target=work, daemon=True)


@dataclass(frozen=True)
class QueueSnapshot:
    """Point-in-time read-only view of coordinator queue & execution state."""

    running_batches: frozenset[str]
    reserved_batches: frozenset[str]
    paused_batches: frozenset[str]
    pause_all_active: bool
    waiting_count: int
    audio_pass_batches: frozenset[str]
    active_slot_batches: frozenset[str]


class LoopRun:
    """Handle for one started set of supervised background loop tasks."""

    def __init__(self, tasks: dict[str, asyncio.Task[Any]]) -> None:
        self._tasks = tasks

    @property
    def tasks(self) -> dict[str, asyncio.Task[Any]]:
        return dict(self._tasks)

    def is_running(self, name: str) -> bool:
        task = self._tasks.get(name)
        return task is not None and not task.done()

    async def stop(self, *, timeout: float = 2.0) -> None:
        """Cancel all tasks in this run and await clean shutdown up to ``timeout`` seconds."""
        pending = [task for task in self._tasks.values() if not task.done()]
        if not pending:
            return
        for task in pending:
            task.cancel()
        done, still_pending = await asyncio.wait(pending, timeout=timeout)
        for task in done:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                task.result()
        for task in still_pending:
            task.cancel()


class LoopSupervisor:
    """Named registry and lifecycle supervisor for async background scheduler loops.

    Supports concurrent runs (for example, multiple aiohttp ``TestServer`` instances sharing one
    ``Application``) by tracking each startup in an isolated :class:`LoopRun`.
    """

    def __init__(self) -> None:
        self._specs: dict[str, Callable[[], Coroutine[Any, Any, Any]]] = {}
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._default_run: LoopRun | None = None

    def register(self, name: str, factory: Callable[[], Coroutine[Any, Any, Any]]) -> None:
        """Register or replace a named background loop coroutine factory."""
        self._specs[name] = factory

    def unregister(self, name: str) -> None:
        self._specs.pop(name, None)

    def names(self) -> tuple[str, ...]:
        return tuple(self._specs)

    def start_run(self) -> LoopRun:
        """Start all registered loops on the current running event loop and return a run handle."""
        tasks: dict[str, asyncio.Task[Any]] = {}
        for name, factory in self._specs.items():
            task = asyncio.create_task(factory(), name=f"downstream-loop:{name}")
            self._active_tasks.add(task)
            task.add_done_callback(self._active_tasks.discard)
            tasks[name] = task
        return LoopRun(tasks)

    async def start(self) -> LoopRun:
        """Start the default single-run instance (idempotent while active)."""
        if self._default_run is not None and any(not t.done() for t in self._default_run.tasks.values()):
            return self._default_run
        self._default_run = self.start_run()
        return self._default_run

    async def stop(self, *, timeout: float = 2.0) -> None:
        """Stop the default single-run instance if active."""
        if self._default_run is not None:
            run = self._default_run
            self._default_run = None
            await run.stop(timeout=timeout)

    def active_count(self) -> int:
        return sum(1 for task in self._active_tasks if not task.done())

    def aiohttp_cleanup_ctx(self, *, stop_timeout: float = 2.0):
        """Return an aiohttp ``cleanup_ctx`` async generator managing all registered loops.

        Each ``AppRunner`` / ``TestServer`` should use its own ``Application`` (via ``build_app()``)
        so aiohttp's per-application cleanup stack stops only that server's ``LoopRun``.
        """

        async def _context(_app: Any):
            run = self.start_run()
            try:
                yield
            finally:
                await run.stop(timeout=stop_timeout)

        return _context


@dataclass(frozen=True)
class RunSummary:
    """Derived history for one disk snapshot, set of running downloads and service catalogue."""

    disk: list[dict]
    active: frozenset
    health: dict
    auth_key: tuple | None
    authentication: dict
    validated_services: set[str]


class JobCoordinator:
    """Deep module owning web scheduler queue state, locks, config snapshots, and loop orchestration.

    Accepts explicit collaborators (data directory, config store, Engine adapter, clock/timezone,
    Sonarr/TMDB collaborators) so tests can instantiate isolated coordinators without touching
    module globals.
    """

    def __init__(
        self,
        *,
        data_dir: Path | Callable[[], Path],
        config_store: ConfigStore | None = None,
        engine: Engine | SyncEngine | None = None,
        clock: Callable[[], datetime] | None = None,
        timezone_provider: Callable[[], ZoneInfo] | None = None,
        sonarr: SonarrClient | None = None,
        sonarr_client_adapter: Callable[[SonarrClient], SonarrClient] | None = None,
        tmdb: Any = None,
        runs_dir: Path | Callable[[], Path] | None = None,
        jobs_file: Path | Callable[[], Path] | None = None,
        queue_file: Path | Callable[[], Path] | None = None,
        upgrades_file: Path | Callable[[], Path] | None = None,
        job_store_factory: Callable[[], jobs.JobStore] | None = None,
        pause_all_hook: tuple[Callable[[], bool], Callable[[bool], None]] | None = None,
        engine_hook: tuple[Callable[[], SyncEngine], Callable[[SyncEngine], None]] | None = None,
        settings_provider: Callable[[], SettingsSnapshot] | None = None,
        active_runs_provider: Callable[[], set[str]] | None = None,
        active_runs_setter: Callable[[set[str]], None] | None = None,
        waiting_provider: Callable[[], dict[Any, Any]] | None = None,
        waiting_setter: Callable[[dict[Any, Any]], None] | None = None,
        capacity_limit: int = DEFAULT_ASKED_AT_ONCE,
    ) -> None:
        self._data_dir = data_dir
        self._runs_dir = runs_dir
        self._jobs_file = jobs_file
        self._queue_file = queue_file
        self._upgrades_file = upgrades_file
        self._job_store_factory = job_store_factory
        self._job_store_lock = threading.Lock()
        self._cached_job_store: tuple[Path, jobs.JobStore] | None = None
        self._state_db_lock = threading.Lock()
        self._cached_state_db: tuple[Path, state_db.StateDB] | None = None
        self._pause_all_hook = pause_all_hook
        self._engine_hook = engine_hook
        self._settings_provider = settings_provider
        self._active_runs_provider = active_runs_provider
        self._active_runs_setter = active_runs_setter
        self._waiting_provider = waiting_provider
        self._waiting_setter = waiting_setter
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._timezone_provider = timezone_provider
        self._sonarr_lock = threading.Lock()
        self._sonarr: SonarrClient = sonarr if sonarr is not None else HttpSonarrClient()
        self._sonarr_client_adapter = sonarr_client_adapter
        self.tmdb = tmdb
        self.capacity_limit = capacity_limit

        self.config_store: ConfigStore = (
            config_store
            if config_store is not None
            else ConfigStore(
                lambda: self.data_dir() / "config.yaml",
                data_dir=self.data_dir,
            )
        )

        self._engine_lock = threading.Lock()
        self._engine: SyncEngine | None = None
        self._worker_engines: dict[str, tuple[tuple[str, str], SyncEngine]] = {}
        self._worker_downloads: dict[str, str] = {}
        self._worker_overrides: dict[str, SyncEngine] = {}
        self._attempt_bindings: dict[str, tuple[str, SyncEngine, str]] = {}
        self._retired_engines: list[SyncEngine] = []
        if engine is not None:
            self.set_engine(engine)

        # Strict lock ordering: upgrades_lock -> jobs_lock -> capacity_lock -> slots -> state_db._write_lock.
        self.upgrades_lock = threading.Lock()
        self.jobs_lock = threading.Lock()
        self.capacity_lock = threading.Lock()
        self.slots = threading.Condition()

        # Queue & worker execution tables (guarded by jobs_lock / capacity_lock).
        self._waiting: dict[Any, Any] = {}
        self.unqueued: set[tuple[str | None, str]] = set()
        self.running_jobs: dict[str, dict[str, Any]] = {}
        self.batch_jobs: dict[str, list[dict[str, Any]]] = {}
        self.reserved_starts: set[str] = set()
        self._active_reservations: dict[str, StartReservation] = {}
        self._chains: dict[str, dict[str, Any]] = {}
        self.paused_jobs: set[str] = set()
        self._pause_all_active: bool = False
        self.job_options: dict[str, dict[str, Any]] = {}
        self.audio_passes: dict[str, AudioPass] = {}
        self.sync_threads: list[threading.Thread] = []
        self.whole_syncs: list[threading.Thread] = []
        self.last_sync: datetime | None = None
        self.health: dict[str, Any] = {"downloader": {"ok": None}, "sonarr": {"ok": None}, "radarr": {"ok": None}}

        # Per-coordinator active EpisodeRun tracking and sweep isolation.
        self._active_runs: set[str] = set()
        self.active_run_cards: dict[str, dict] = {}
        self._approvals: dict[str, dict[str, str]] = {}
        self._approval_lock = threading.Lock()
        self._authentications: dict[str, dict[str, Any]] = {}
        self._authentication_lock = threading.Lock()
        self.sweep_lock = threading.Lock()
        self.sync_failure: str | None = None
        self.imported_at: dict[int, float] = {}
        self.title_matches: dict[tuple[Any, ...], tuple[float, float | None, dict[str, Any] | None]] = {}
        self.root_folders_cache: tuple[SonarrTarget, float, list[dict[str, Any]]] | None = None
        self.broadcast_episodes_cache: dict[int, tuple[float, list[dict[str, Any]]]] = {}
        self.held_state: dict[str, Any] = {"pushed": None, "failures": 0, "tried": None}
        self.auth_cleanup_state: dict[str, Any] = {"retry_at": 0.0, "retry_index": 0, "retry_owners": ()}
        self.busy_episodes: set[str] = set()
        self.busy_lock = threading.Condition()
        self._movies_cache: tuple[state_db.CacheToken, dict[str, dict[str, Any]]] | None = None
        self._public_config_cache: tuple[tuple, Mapping, dict] | None = None
        self._backups_cache: tuple[tuple, dict] | None = None
        self._run_summary_cache: RunSummary | None = None
        self._series_entries: tuple[list[dict], list[dict]] | None = None
        self._used_services: tuple[Mapping, list[str]] | None = None
        self._config_response: tuple[dict, dict, tuple, bytes] | None = None
        self._runs_response: tuple[list[dict], frozenset, list[dict], dict, bytes] | None = None
        self._cards_lock = threading.Lock()
        self._cards_cache: tuple[state_db.CacheToken | int, list[dict[str, Any]]] = (0, [])
        self._cards_entries: dict[str, tuple[int, dict[str, Any]]] = {}
        self._cards_dir: Path | None = None
        self._push_lock = threading.Lock()
        self._push: Push | None = None
        # Browser sign-in state: sessions revoked before their end (logged_out.json) and wrong passwords per address.
        self.logged_out_lock = threading.Lock()
        self.failed_logins: dict[str, list[float]] = {}

        # Per-server download slot fairness state (guarded by slots Condition).
        self.slot_jobs: dict[str, list[str]] = {}
        self.slot_line: dict[str, list[str]] = {}
        self.stop_waiting: set[str] = set()
        self.slot_active: dict[str, int] = {}
        self.lent: dict[str, str] = {}
        self.job_order: dict[str, int] = {}
        self._job_numbers = itertools.count()

        # Named background loop supervisor.
        self.loops = LoopSupervisor()
        self.managed_refresh = asyncio.Event()
        self.series_availability: Callable[[str], dict | None] | None = None
        self.discover_due: Callable[[dict, dict], None] | None = None
        self.rechecks = {library: recheck.Runner(self, library) for library in recheck.LIBRARIES}

    # ---- Paths, clock, config, and Engine seams ----

    def data_dir(self) -> Path:
        return self._data_dir() if callable(self._data_dir) else self._data_dir

    def data_path(self, filename: str) -> Path:
        return self.data_dir() / filename

    def state_db_path(self) -> Path:
        return self.data_path("state.db")

    def runs_state_db(self, runs_dir: Path | None = None) -> tuple[state_db.StateDB, Path]:
        """Return ``(StateDB, resolved_runs_dir)`` isolating overrides when tests patch ``RUNS_DIR`` alone."""
        target_runs = (runs_dir if runs_dir is not None else self.runs_dir()).resolve(strict=False)
        default_runs = (self.data_dir() / "runs").resolve(strict=False)
        if target_runs == default_runs:
            return self.state_db(), target_runs
        db_root = target_runs.parent if target_runs.name == "runs" else target_runs
        db = state_db.StateDB.for_path(db_root / "state.db")
        _register_default_migrators(db, runs_dir=target_runs)
        return db, target_runs

    def state_db(self) -> state_db.StateDB:
        """Return the ``StateDB`` for the current ``data_dir()``, tracking dynamic path changes."""
        target = self.state_db_path().resolve(strict=False)
        previous: state_db.StateDB | None = None
        with self._state_db_lock:
            cached = self._cached_state_db
            if cached is not None and cached[0] == target:
                return cached[1]
            if cached is not None:
                previous = cached[1]
            db = state_db.StateDB.for_path(target)
            _register_default_migrators(db)
            self._cached_state_db = (target, db)
        if previous is not None:
            previous.close_if_unused()
        return db

    def close_state_db(self) -> None:
        """Release the cached ``StateDB`` if no active aiohttp lifecycle still uses it."""
        with self._state_db_lock:
            cached = self._cached_state_db
            self._cached_state_db = None
        if cached is not None:
            cached[1].close_if_unused()

    def state_db_cleanup_ctx(self):
        """Reference-counted aiohttp ``cleanup_ctx`` opening ``state_db`` early and closing it last."""

        async def _context(_app: Any):
            db = self.state_db()
            db.acquire_lifecycle()
            try:
                await asyncio.to_thread(db.migrate_all)
                yield
            finally:
                await asyncio.to_thread(db.release_lifecycle)
                with self._state_db_lock:
                    current = self._cached_state_db[1] if self._cached_state_db is not None else None
                if current is not None and current is not db:
                    await asyncio.to_thread(current.close_if_unused)

        return _context

    @property
    def active_runs(self) -> set[str]:
        if self._active_runs_provider is not None:
            return self._active_runs_provider()
        return self._active_runs

    @active_runs.setter
    def active_runs(self, value: set[str]) -> None:
        if self._active_runs_setter is not None:
            self._active_runs_setter(value)
            return
        if self._active_runs_provider is not None:
            raise AttributeError("active_runs is provider-backed; mutate the returned set in place")
        self._active_runs = value

    @property
    def waiting(self) -> dict[Any, Any]:
        if self._waiting_provider is not None:
            return self._waiting_provider()
        return self._waiting

    @waiting.setter
    def waiting(self, value: dict[Any, Any]) -> None:
        if self._waiting_setter is not None:
            self._waiting_setter(value)
            return
        if self._waiting_provider is not None:
            raise AttributeError("waiting is provider-backed; mutate the returned dict in place")
        self._waiting = value

    def runs_dir(self) -> Path:
        if self._runs_dir is not None:
            return self._runs_dir() if callable(self._runs_dir) else self._runs_dir
        return self.data_dir() / "runs"

    def jobs_file(self) -> Path:
        if self._jobs_file is not None:
            return self._jobs_file() if callable(self._jobs_file) else self._jobs_file
        return self.data_dir() / "jobs.json"

    def queue_file(self) -> Path:
        if self._queue_file is not None:
            return self._queue_file() if callable(self._queue_file) else self._queue_file
        return self.data_dir() / "queue.json"

    def upgrades_file(self) -> Path:
        if self._upgrades_file is not None:
            return self._upgrades_file() if callable(self._upgrades_file) else self._upgrades_file
        return self.data_dir() / "upgrades.json"

    def logged_out_file(self) -> Path:
        return self.data_dir() / "logged_out.json"

    def now(self) -> datetime:
        """Return current UTC timestamp from the injected clock."""
        return self._clock()

    def local_timezone(self) -> ZoneInfo:
        """Return active local timezone (explicit provider or current ConfigStore settings)."""
        if self._timezone_provider is not None:
            return self._timezone_provider()
        return self.config_store.settings_snapshot().timezone

    def settings_snapshot(self) -> SettingsSnapshot:
        if self._settings_provider is not None:
            return self._settings_provider()
        return self.config_store.settings_snapshot()

    def settings(self) -> Mapping[str, Any]:
        return self.settings_snapshot().values

    def downloads_dir(self) -> Path:
        return self.settings_snapshot().downloads

    def auto_days(self) -> float:
        return self.settings_snapshot().auto_days

    def push(self) -> Push:
        """Return this coordinator's scoped web-push subscription store."""
        with self._push_lock:
            if self._push is None:
                self._push = Push(self.data_dir())
            return self._push

    @property
    def sonarr(self) -> SonarrClient:
        with self._sonarr_lock:
            return self._sonarr

    def sonarr_client(self) -> SonarrClient:
        """Return the active SonarrClient, applying any coordinator-scoped adapter."""
        client = self.sonarr
        return self._sonarr_client_adapter(client) if self._sonarr_client_adapter is not None else client

    def set_sonarr(self, client: SonarrClient) -> SonarrClient:
        """Bind the active SonarrClient adapter (HttpSonarrClient or test FakeSonarr)."""
        with self._sonarr_lock:
            previous = self._sonarr
            self._sonarr = client
        return previous

    def sonarr_target(self) -> SonarrTarget:
        snap = self.settings_snapshot()
        return SonarrTarget(
            url=snap.sonarr_url,
            api_key=str(snap.sonarr_headers.get("X-Api-Key", "")),
        )

    @property
    def engine(self) -> SyncEngine:
        if self._engine_hook is not None:
            return self._engine_hook[0]()
        with self._engine_lock:
            if self._engine is None:
                self._engine = SyncEngine(get_default_engine(), bridge=get_default_loop_bridge())
            return self._engine

    @property
    def async_engine(self) -> Engine:
        return self.engine.async_engine

    def set_engine(self, engine: Engine | SyncEngine) -> SyncEngine:
        """Bind the active Engine adapter (live EmbeddedEngine or test FakeEngine)."""
        wrapped = engine if isinstance(engine, SyncEngine) else SyncEngine(engine, bridge=get_default_loop_bridge())
        if self._engine_hook is not None:
            previous = self._engine_hook[0]()
            self._engine_hook[1](wrapped)
            with self._engine_lock:
                self._engine = wrapped
            return previous
        with self._engine_lock:
            previous = self._engine
            self._engine = wrapped
        return previous if previous is not None else wrapped

    @staticmethod
    def _close_async_engine(client: Engine | None) -> None:
        if client is None or not hasattr(client, "close"):
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None:
            running.create_task(client.close())
            return
        with contextlib.suppress(Exception):
            get_default_loop_bridge().run(client.close(), timeout=2.0)

    def worker_configs(self) -> dict[str, dict[str, Any]]:
        """Return all configured remote worker entries keyed by stripped name."""
        raw = self.settings_snapshot().values.get("workers") or ()
        configs: dict[str, dict[str, Any]] = {}
        for entry in raw:
            if isinstance(entry, Mapping):
                worker_name = str(entry.get("name") or "").strip()
                if worker_name:
                    configs[worker_name] = dict(entry)
        return configs

    def worker_config(
        self,
        name: str,
        *,
        workers: Sequence[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Return a copy of configured worker entry ``name``, or None when absent."""
        wanted = str(name or "").strip()
        if not wanted:
            return None
        if isinstance(workers, Mapping):
            if wanted in workers:
                return dict(workers[wanted])
            lowered = wanted.lower()
            for key, entry in workers.items():
                if str(key).strip().lower() == lowered:
                    return dict(entry)
            return None
        entries = workers if workers is not None else (self.settings_snapshot().values.get("workers") or ())
        for entry in entries:
            if isinstance(entry, Mapping) and str(entry.get("name") or "").strip() == wanted:
                return dict(entry)
        lowered = wanted.lower()
        for entry in entries:
            if isinstance(entry, Mapping) and str(entry.get("name") or "").strip().lower() == lowered:
                return dict(entry)
        return None

    def has_cached_worker_engine(self, name: str) -> bool:
        """Return whether ``name`` has an explicit override or cached HTTP engine."""
        worker_name = str(name or "").strip()
        if not worker_name:
            return False
        cache_key = worker_name.lower()
        with self._engine_lock:
            return (
                cache_key in self._worker_engines
                or worker_name in self._worker_overrides
                or any(k.lower() == cache_key for k in self._worker_overrides)
            )

    def is_builtin_backend(self, backend_name: str = "") -> bool:
        """Return whether ``backend_name`` targets this coordinator's built-in engine."""
        name = str(backend_name or "").strip()
        if not name:
            return True
        if self.has_cached_worker_engine(name):
            return False
        return name == "serve" and self.worker_config(name) is None

    def resolve_engine(
        self,
        backend_name: str = "",
        *,
        job_id: str | None = None,
        allow_cached: bool = False,
        worker_cfg: Mapping[str, Any] | None = None,
    ) -> SyncEngine:
        """Resolve the SyncEngine for ``backend_name`` (attempt binding -> override -> configured/cached -> built-in)."""
        if job_id and (bound := self.attempt_engine(job_id)) is not None:
            return bound
        name = str(backend_name or "").strip()
        if not name:
            return self.engine
        if worker_cfg is None and self.is_builtin_backend(name):
            return self.engine
        return self.worker_engine(name, worker_cfg=worker_cfg, allow_cached=allow_cached)

    def resolve_async_engine(
        self,
        backend_name: str = "",
        *,
        job_id: str | None = None,
        allow_cached: bool = False,
        worker_cfg: Mapping[str, Any] | None = None,
        fallback_engine: Engine | None = None,
    ) -> Engine:
        """Resolve the async Engine for ``backend_name`` using the same rules as :meth:`resolve_engine`."""
        resolved = self.resolve_engine(
            backend_name,
            job_id=job_id,
            allow_cached=allow_cached,
            worker_cfg=worker_cfg,
        )
        if fallback_engine is not None and resolved is self.engine:
            return fallback_engine
        return resolved.async_engine

    def cached_worker_downloads(self, name: str) -> str | None:
        """Return the last seen worker-local downloads path for ``name``, or None if uncached."""
        worker_name = str(name or "").strip().lower()
        if not worker_name:
            return None
        with self._engine_lock:
            return self._worker_downloads.get(worker_name)

    def bind_attempt(self, job_id: str, worker_name: str, engine: SyncEngine, downloads: str = "") -> None:
        """Pin an active attempt ``job_id`` to its original worker engine and downloads mount."""
        jid = str(job_id or "").strip()
        if not jid:
            return
        with self._engine_lock:
            self._attempt_bindings[jid] = (str(worker_name or "").strip().lower(), engine, str(downloads or "").strip())

    def unbind_attempt(self, job_id: str) -> None:
        """Release an attempt binding and close any retired engine no longer referenced."""
        jid = str(job_id or "").strip()
        if not jid:
            return
        to_close: list[Engine] = []
        with self._engine_lock:
            self._attempt_bindings.pop(jid, None)
            if self._retired_engines:
                in_use = {eng for _, eng, _ in self._attempt_bindings.values()}
                still_retired: list[SyncEngine] = []
                for eng in self._retired_engines:
                    if eng in in_use:
                        still_retired.append(eng)
                    else:
                        to_close.append(eng.async_engine)
                self._retired_engines = still_retired
        for client in to_close:
            self._close_async_engine(client)

    def attempt_engine(self, job_id: str | None) -> SyncEngine | None:
        """Return the original SyncEngine bound to ``job_id``, if any."""
        jid = str(job_id or "").strip()
        if not jid:
            return None
        with self._engine_lock:
            binding = self._attempt_bindings.get(jid)
            return binding[1] if binding is not None else None

    def attempt_downloads(self, job_id: str | None) -> str | None:
        """Return the original worker downloads path bound to ``job_id``, if any."""
        jid = str(job_id or "").strip()
        if not jid:
            return None
        with self._engine_lock:
            binding = self._attempt_bindings.get(jid)
            return binding[2] if binding is not None else None

    def worker_engine(
        self,
        name: str,
        *,
        worker_cfg: Mapping[str, Any] | None = None,
        allow_cached: bool = False,
    ) -> SyncEngine:
        """Return a cached SyncEngine for named worker ``name``, recreating if url/key changed."""
        worker_name = str(name or "").strip()
        if not worker_name:
            return self.engine
        cache_key = worker_name.lower()
        retired: Engine | None = None
        with self._engine_lock:
            override = self._worker_overrides.get(worker_name)
            if override is None:
                override = next((eng for k, eng in self._worker_overrides.items() if k.lower() == cache_key), None)
            if override is not None:
                if worker_cfg is not None:
                    self._worker_downloads[cache_key] = str(worker_cfg.get("downloads") or "").strip()
                return override
            cfg = worker_cfg if worker_cfg is not None else self.worker_config(worker_name)
            if cfg is None:
                if allow_cached and (cached_only := self._worker_engines.get(cache_key)) is not None:
                    return cached_only[1]
                if worker_name == "serve":
                    return self.engine
                raise EngineError(
                    APIErrorCode.SERVICE_UNAVAILABLE if allow_cached else APIErrorCode.NOT_FOUND,
                    f"Worker {worker_name!r} is not configured",
                    retryable=False,
                )
            self._worker_downloads[cache_key] = str(cfg.get("downloads") or "").strip()
            url = str(cfg.get("url") or "").strip().rstrip("/")
            api_key = str(cfg.get("api_key") or "")
            key = (url, api_key)
            cached = self._worker_engines.get(cache_key)
            if cached is not None and cached[0] == key:
                return cached[1]
            if cached is not None:
                if any(eng is cached[1] for _, eng, _ in self._attempt_bindings.values()):
                    self._retired_engines.append(cached[1])
                else:
                    retired = cached[1].async_engine
            client = RemoteWorkerEngine(name=worker_name, url=url, api_key=api_key)
            wrapped = SyncEngine(client, bridge=get_default_loop_bridge())
            self._worker_engines[cache_key] = (key, wrapped)
        if retired is not None:
            self._close_async_engine(retired)
        return wrapped

    def set_worker_engine(self, name: str, engine: Engine | SyncEngine | None) -> None:
        """Register or clear an explicit SyncEngine/Engine override for worker ``name`` (testing seam)."""
        worker_name = str(name or "").strip()
        with self._engine_lock:
            if engine is None:
                self._worker_overrides.pop(worker_name, None)
            else:
                wrapped = (
                    engine if isinstance(engine, SyncEngine) else SyncEngine(engine, bridge=get_default_loop_bridge())
                )
                self._worker_overrides[worker_name] = wrapped

    def close_workers(self) -> None:
        """Close and clear all cached worker HTTP engines."""
        with self._engine_lock:
            cached = [sync_eng for _, sync_eng in self._worker_engines.values()]
            cached.extend(self._retired_engines)
            self._worker_engines.clear()
            self._worker_downloads.clear()
            self._attempt_bindings.clear()
            self._retired_engines.clear()
        seen: set[int] = set()
        for sync_eng in cached:
            if id(sync_eng) not in seen:
                seen.add(id(sync_eng))
                self._close_async_engine(sync_eng.async_engine)

    async def aclose_workers(self) -> None:
        """Asynchronously close and clear all cached worker HTTP engines on app shutdown."""
        with self._engine_lock:
            cached = [sync_eng for _, sync_eng in self._worker_engines.values()]
            cached.extend(self._retired_engines)
            self._worker_engines.clear()
            self._worker_downloads.clear()
            self._attempt_bindings.clear()
            self._retired_engines.clear()
        seen: set[int] = set()
        for sync_eng in cached:
            if id(sync_eng) in seen:
                continue
            seen.add(id(sync_eng))
            client = sync_eng.async_engine
            if hasattr(client, "close"):
                with contextlib.suppress(Exception):
                    await client.close()

    def worker_concurrency_limit(self, name: str, *, worker_cfg: Mapping[str, Any] | None = None) -> int:
        """Return effective concurrent download limit for worker ``name`` (fallback: downloads_at_once)."""
        worker_name = str(name or "").strip()
        if worker_name:
            cfg = worker_cfg if worker_cfg is not None else self.worker_config(worker_name)
            if isinstance(cfg, Mapping):
                limit = int(cfg.get("max_concurrent") or 0)
                if limit > 0:
                    return limit
        return int(self.settings_snapshot().values.get("downloads_at_once") or 0)

    @property
    def pause_all_active(self) -> bool:
        if self._pause_all_hook is not None:
            return bool(self._pause_all_hook[0]())
        return self._pause_all_active

    @pause_all_active.setter
    def pause_all_active(self, value: bool) -> None:
        flag = bool(value)
        self._pause_all_active = flag
        if self._pause_all_hook is not None:
            self._pause_all_hook[1](flag)

    # ---- Durable JobStore operations ----

    def _terminal_job_limit(self) -> int:
        raw_keep = self.settings_snapshot().values.get("history_keep")
        try:
            keep = int(raw_keep) if raw_keep is not None else 0
        except (TypeError, ValueError):
            keep = 0
        return max(jobs.DEFAULT_MAX_TERMINAL_JOBS, keep)

    def job_store_for_path(self, path: Path) -> jobs.JobStore:
        """Return a persistent JobStore cached for ``path`` so snapshot reads avoid reparsing disk."""
        with self._job_store_lock:
            cached = self._cached_job_store
            if cached is not None and cached[0] == path:
                return cached[1]
            store = jobs.JobStore(path, max_terminal_jobs=self._terminal_job_limit)
            self._cached_job_store = (path, store)
            return store

    def job_store(self) -> jobs.JobStore:
        if self._job_store_factory is not None:
            return self._job_store_factory()
        return self.job_store_for_path(self.jobs_file())

    def ensure_migrated(self, store: jobs.JobStore | None = None) -> tuple[jobs.DownstreamJob, ...]:
        active_store = store or self.job_store()
        return active_store.migrate_legacy_queue(self.queue_file())

    def durable_child(
        self,
        batch: str | None,
        episode_id: int | None,
    ) -> jobs.JobChild | None:
        if not batch or episode_id is None:
            return None
        job = self.job_store().get_job(batch)
        if job is None:
            return None
        item_id = jobs.episode_item(episode_id).id
        return next((child for child in job.children if child.request.id == item_id), None)

    def live_attempts(self) -> dict[str, str]:
        """The ID of each item that holds an attempt, and that attempt's ID."""
        return {
            child.id: child.attempt_job_id
            for job in self.job_store().load()
            if job.state in jobs.ACTIVE_JOB_STATES
            for child in job.children
            if child.attempt_job_id
        }

    def durable_work_pending(self, batch: str | None, episode_id: int) -> bool:
        child = self.durable_child(batch, episode_id)
        return child is not None and child.state in jobs.ACTIVE_CHILD_STATES

    def save_queue(self, last: str | None = None) -> str:
        """Sync in-memory pause/options overrides into the durable JobStore."""
        store = self.job_store()
        records = self.ensure_migrated(store)
        with self.jobs_lock:
            if self.paused_jobs or self.job_options:
                pause_all = self.pause_all_active
                for job in records:
                    if job.state not in jobs.ACTIVE_JOB_STATES:
                        continue
                    if not pause_all and job.id in self.paused_jobs and job.state == "waiting":
                        store.set_job_paused(job.id, True)
                    if job.id in self.job_options:
                        override = self.job_options[job.id]
                        if job.request.runtime_options().get("options") != override:
                            store.set_job_options(job.id, override)
        if (token := store.revision_token()) is not None:
            return token
        return last or ""

    def reconcile_startup(
        self,
        probe: Callable[[jobs.DownstreamJob, jobs.JobChild], jobs.AttemptObservation],
    ) -> tuple[jobs.DownstreamJob, ...]:
        """Migrate legacy queue, reconcile active in-flight attempts, and restore pause flags."""
        store = self.job_store()
        records = self.ensure_migrated(store)
        if any(
            child.attempt_job_id or child.submission or child.state in ("queued", "downloading", "interrupted")
            for record in records
            if record.state in jobs.ACTIVE_JOB_STATES
            for child in record.children
        ):
            records = store.reconcile_startup(probe)
        if store.prune_terminal_jobs():
            records = store.load()
        paused_all, held = store.pause_state()
        with self.jobs_lock:
            self.pause_all_active = paused_all
            self.paused_jobs.update(held)
        return records

    # ---- Capacity & start reservations ----

    def _matches_reservation_locked(self, batch: str, reservation: StartReservation) -> bool:
        """Whether ``reservation`` still owns ``batch`` (caller holds ``capacity_lock``)."""
        return (
            reservation._active and reservation.batch == batch and self._active_reservations.get(batch) is reservation
        )

    def _adopt_reservation_locked(self, batch: str) -> None:
        """Detach any active StartReservation handle when a worker takes ownership (caller holds ``capacity_lock``)."""
        if (reservation := self._active_reservations.pop(batch, None)) is not None:
            reservation._active = False

    def _claim_reservation_locked(self, batch: str) -> StartReservation:
        """Issue a scoped StartReservation for ``batch``, detaching any prior handle (caller holds ``capacity_lock``)."""
        self._adopt_reservation_locked(batch)
        self.reserved_starts.add(batch)
        reservation = StartReservation(self, batch)
        self._active_reservations[batch] = reservation
        return reservation

    def _reserve_start_locked(self, batch: str, limit: int | None = None) -> bool:
        """Reserve ``batch`` without acquiring locks (caller must hold ``capacity_lock``)."""
        cap = self.capacity_limit if limit is None else limit
        if batch in self.reserved_starts or len(self.running_jobs) + len(self.reserved_starts) >= cap:
            return False
        self.reserved_starts.add(batch)
        return True

    def _release_reserved_start_locked(self, batch: str) -> None:
        """Release a batch-ID reservation without acquiring locks (caller must hold ``capacity_lock``)."""
        if batch in self._active_reservations:
            return
        self.reserved_starts.discard(batch)

    def _reserve_slots_locked(
        self,
        batches: Collection[str],
        *,
        limit: int | None = None,
        deadline: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Literal["ok", "capacity", "timeout"]:
        """Atomically reserve capacity slots without acquiring locks (caller must hold ``capacity_lock``)."""
        cap = self.capacity_limit if limit is None else limit
        slot_set = set(batches)
        occupied = len(self.running_jobs) + len(self.reserved_starts)
        if occupied + len(slot_set) > cap or bool(slot_set & self.reserved_starts):
            return "capacity"
        if (cancel_event is not None and cancel_event.is_set()) or (
            deadline is not None and time.monotonic() >= deadline
        ):
            return "timeout"
        self.reserved_starts.update(slot_set)
        return "ok"

    def reserve_start(self, batch: str, limit: int | None = None) -> bool:
        with self.capacity_lock:
            return self._reserve_start_locked(batch, limit)

    def reserve_start_handle(self, batch: str, limit: int | None = None) -> StartReservation | None:
        """Reserve ``batch`` under ``capacity_lock`` and return a scoped StartReservation handle."""
        cap = self.capacity_limit if limit is None else limit
        with self.capacity_lock:
            if (
                batch in self.running_jobs
                or batch in self.reserved_starts
                or len(self.running_jobs) + len(self.reserved_starts) >= cap
            ):
                return None
            return self._claim_reservation_locked(batch)

    def release_reserved_start(self, batch: str) -> None:
        """Release a legacy batch-ID start reservation without clearing a handle-owned reservation."""
        with self.capacity_lock:
            self._release_reserved_start_locked(batch)

    def reserve_slots(
        self,
        batches: Collection[str],
        *,
        limit: int | None = None,
        deadline: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Literal["ok", "capacity", "timeout"]:
        """Atomically reserve capacity slots for one or more batches."""
        with self.capacity_lock:
            return self._reserve_slots_locked(
                batches,
                limit=limit,
                deadline=deadline,
                cancel_event=cancel_event,
            )

    def has_worker_or_reservation(
        self,
        batch: str,
        *,
        allow_reserved: str | StartReservation | None = None,
    ) -> bool:
        with self.capacity_lock:
            if batch in self.running_jobs or batch in self.audio_passes:
                return True
            if batch not in self.reserved_starts:
                return False
            if isinstance(allow_reserved, StartReservation):
                return not self._matches_reservation_locked(batch, allow_reserved)
            return batch != allow_reserved

    def claim_resume_slot(
        self,
        batch: str,
        *,
        limit: int | None = None,
    ) -> tuple[Literal["reserved", "already_active", "capacity"], StartReservation | None]:
        """Atomically claim a capacity-bounded start slot for resuming ``batch``."""
        with self.jobs_lock, self.capacity_lock:
            if batch in self.running_jobs or batch in self.audio_passes or batch in self.reserved_starts:
                return "already_active", None
            cap = self.capacity_limit if limit is None else limit
            if len(self.running_jobs) + len(self.reserved_starts) >= cap:
                return "capacity", None
            return "reserved", self._claim_reservation_locked(batch)

    def claim_launch_slot(self, batch: str) -> StartReservation | None:
        """Atomically reserve ``batch`` for a launch pass if no worker, audio pass, or reservation exists."""
        with self.jobs_lock, self.capacity_lock:
            if batch in self.running_jobs or batch in self.audio_passes or batch in self.reserved_starts:
                return None
            return self._claim_reservation_locked(batch)

    def admit_download(
        self,
        request: jobs.NormalizedJobRequest,
        candidate: str,
        *,
        store: jobs.JobStore | None = None,
        now: datetime | None = None,
        deadline: float | None = None,
        cancel_event: threading.Event | None = None,
        check_new_job: Callable[[], None] | None = None,
        limit: int | None = None,
        refusal_types: tuple[type[BaseException], ...] = (Exception,),
    ) -> jobs.AdmissionResult:
        """Admit a durable Job while holding a capacity reservation."""
        active_store = store or self.job_store()
        refusal: BaseException | None = None
        if check_new_job is not None:
            if prior := active_store.check_admission(request):
                return prior
            try:
                check_new_job()
            except refusal_types as error:
                refusal = error

        def refuse_new_job() -> None:
            if refusal is not None:
                raise refusal

        with self.capacity_lock:
            return active_store.admit(
                request,
                job_id=candidate,
                now=now,
                deadline=deadline,
                cancel_event=cancel_event,
                reserve_slot=lambda: self._reserve_start_locked(candidate, limit),
                release_slot=lambda: self._release_reserved_start_locked(candidate),
                before_write=refuse_new_job if refusal is not None else None,
            )

    def fail_unstarted(
        self,
        batch: str,
        episode_ids: Sequence[int],
        cause: str,
        error_code: str,
    ) -> None:
        """Mark unstarted children failed after a startup error and clean up terminal batch state."""
        store = self.job_store()
        items = {jobs.episode_item(episode_id).id for episode_id in episode_ids}
        failure = jobs.classify_failure(cause, error_code=error_code)
        with self.jobs_lock:
            if store.get_job(batch) is None:
                return
            updated = store.fail_unstarted_children(batch, items, failure)
            if updated.state in jobs.TERMINAL_JOB_STATES and batch not in self.running_jobs:
                self.paused_jobs.discard(batch)
                self.job_options.pop(batch, None)
                self.release_slot(batch)
            elif updated.state == "paused":
                self.paused_jobs.add(batch)

    # ---- Worker lifecycle & execution tracking ----

    def register_batch_worker(
        self,
        batch: str,
        worker: dict[str, Any],
        *,
        retry: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Register an active sync worker under ``batch`` and clear its start reservation."""
        self.number_job(batch, retry=retry)
        with self.jobs_lock, self.capacity_lock:
            self._adopt_reservation_locked(batch)
            self.reserved_starts.discard(batch)
            if extra is None or self.running_jobs.get(batch) in (None, self._chains.get(batch)):
                self.running_jobs[batch] = worker
            self.batch_jobs.setdefault(batch, []).append(worker)

    def open_chain(self, batch: str) -> None:
        """Keep ``batch``'s slot between groups that run one after another (caller holds ``jobs_lock``).

        A group that ends with no other worker left leaves the slot to the chain, which then counts as a worker.
        The slot is released once the caller has called ``close_chain`` and every worker started meanwhile has ended.
        """
        with self.capacity_lock:
            chain = self._chains.setdefault(batch, {"episodes": [], "stubs": {}, "closed": True, "holders": 0})
            chain["holders"] += 1

    def close_chain(self, batch: str, reservation: StartReservation | None = None) -> None:
        """End one hold on ``batch``'s chain: its launcher's, or a group's with the ``reservation`` it started on."""
        with self.jobs_lock, self.capacity_lock:
            chain = self._chains[batch]
            if reservation is not None and self._matches_reservation_locked(batch, reservation):
                self._adopt_reservation_locked(batch)  # the group ended before it registered
                self.reserved_starts.discard(batch)
                self.running_jobs[batch] = chain
                self.batch_jobs[batch] = [chain]
            chain["holders"] -= 1
            if chain["holders"]:
                return
            del self._chains[batch]
            if not any(worker is chain for worker in self.batch_jobs.get(batch, ())):
                return
        self.unregister_batch_worker(batch, chain)

    def start_sync_worker(
        self,
        batch: str | None,
        target: Callable[[], None],
        *,
        whole_sync: bool = False,
        reservation: StartReservation | None = None,
        adopt_reservation: bool = True,
    ) -> threading.Thread | None:
        """Launch a sync worker thread, adopting any matching start reservation and releasing it on failure or exit."""
        worker_reservation: StartReservation | None = None
        chained = False
        if batch:
            with self.capacity_lock:
                if reservation is not None:
                    if not self._matches_reservation_locked(batch, reservation):
                        return None
                    worker_reservation = self._claim_reservation_locked(batch)
                elif adopt_reservation:
                    if batch in self._active_reservations:
                        return None
                    if batch in self.reserved_starts:
                        worker_reservation = self._claim_reservation_locked(batch)
                if chain := self._chains.get(batch):
                    chain["holders"] += 1
                    chained = True

        def release() -> None:
            if batch and chained:
                self.close_chain(batch, worker_reservation)
            elif worker_reservation is not None:
                worker_reservation.release()

        def run() -> None:
            try:
                target()
            finally:
                release()

        try:
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
        except Exception:
            release()
            raise
        self.track_sync_thread(thread, whole_sync=whole_sync)
        return thread

    def unregister_direct_worker(self, batch: str, *, store: jobs.JobStore | None = None) -> None:
        """Release a direct worker's active registration and queue slot (caller holds ``jobs_lock``)."""
        with self.capacity_lock:
            self.running_jobs.pop(batch, None)
        self.batch_jobs.pop(batch, None)
        job = (store or self.job_store()).get_job(batch)
        active = bool(job and job.state in jobs.ACTIVE_JOB_STATES)
        if not active:
            self.paused_jobs.discard(batch)
        self.release_slot(batch, keep_place=active and (batch in self.paused_jobs or self.pause_all_active))

    def start_direct_worker(
        self,
        batch: str,
        worker: dict[str, Any],
        target: Callable[[], None],
        *,
        store: jobs.JobStore | None = None,
        reservation: StartReservation | None = None,
    ) -> threading.Thread | None:
        """Register and launch a direct download worker under ``batch``, rolling back if thread creation fails."""
        with self.jobs_lock:
            if batch in self.running_jobs:
                return None
            with self.capacity_lock:
                if reservation is not None:
                    if not self._matches_reservation_locked(batch, reservation):
                        return None
                elif batch in self._active_reservations:
                    return None
                self._adopt_reservation_locked(batch)
                self.reserved_starts.discard(batch)
                self.running_jobs[batch] = worker
            self.number_job(batch)
            self.batch_jobs[batch] = [worker]
            try:
                thread = threading.Thread(target=target, daemon=True)
                thread.start()
            except Exception:
                self.unregister_direct_worker(batch, store=store)
                raise
            return thread

    def unregister_batch_worker(self, batch: str | None, worker: dict[str, Any]) -> None:
        """Clean up stubs, worker registrations, pause/options state, and slots when a sync ends."""
        with self.jobs_lock:
            for key in worker.get("stubs") or ():
                self.waiting.pop(key, None)
                self.unqueued.discard((batch, key))
        with self.jobs_lock:
            others = [j for j in self.batch_jobs.pop(batch, []) if j is not worker] if batch else []
            if batch and not others and (chain := self._chains.get(batch)):
                others = [chain]
            last = not others
            if batch and others:
                self.batch_jobs[batch] = others
            with self.capacity_lock:
                if batch and self.running_jobs.get(batch) is worker:
                    if others:
                        self.running_jobs[batch] = others[-1]
                    else:
                        self.running_jobs.pop(batch)
            durable = self.job_store().get_job(batch) if batch and last else None
            active = bool(durable and durable.state in jobs.ACTIVE_JOB_STATES)
            if batch and last and not active:
                self.paused_jobs.discard(batch)
                self.job_options.pop(batch, None)
            if last:
                self.release_slot(batch, keep_place=active or self.pause_all_active)

    def register_audio_pass(
        self,
        batch: str,
        audio: AudioPass,
        *,
        reservation: StartReservation | None = None,
    ) -> bool:
        """Register a running AudioPass under ``capacity_lock`` (caller holds ``jobs_lock``)."""
        with self.capacity_lock:
            if reservation is not None:
                if not self._matches_reservation_locked(batch, reservation):
                    return False
            elif batch in self._active_reservations:
                return False
            self._adopt_reservation_locked(batch)
            self.reserved_starts.discard(batch)
            self.running_jobs.setdefault(batch, audio.marker)
            self.batch_jobs.setdefault(batch, []).append(audio.marker)
            self.audio_passes[batch] = audio
            return True

    def release_audio_pass(self, batch: str, audio: AudioPass, *, handoff: bool = False) -> StartReservation | None:
        """Release an AudioPass (caller holds ``jobs_lock``); returns the handoff StartReservation when claimed."""
        self.audio_passes.pop(batch, None)
        others = [job for job in self.batch_jobs.pop(batch, []) if job is not audio.marker]
        if not others and (chain := self._chains.get(batch)):
            others = [chain]
        if others:
            self.batch_jobs[batch] = others
        reservation: StartReservation | None = None
        with self.capacity_lock:
            if others:
                self.running_jobs[batch] = others[-1]
            else:
                self.running_jobs.pop(batch, None)
                if handoff:
                    reservation = self._claim_reservation_locked(batch)
        if not others and reservation is None and batch in self.job_order:
            self.release_slot(batch, keep_place=True)
        return reservation

    def track_sync_thread(self, thread: threading.Thread, *, whole_sync: bool = False) -> None:
        with self.capacity_lock:
            self.sync_threads[:] = [t for t in self.sync_threads if t.is_alive()]
            self.sync_threads.append(thread)
            if whole_sync:
                self.whole_syncs[:] = [t for t in self.whole_syncs if t.is_alive()]
                self.whole_syncs.append(thread)

    def is_whole_sync_running(self) -> bool:
        with self.capacity_lock:
            self.whole_syncs[:] = [t for t in self.whole_syncs if t.is_alive()]
            return bool(self.whole_syncs)

    def has_active_downloads(self) -> bool:
        with self.slots:
            return bool(self.slot_active)

    def running_download_count(self) -> int:
        """Thread-safe count of downloads currently holding active slots."""
        with self.slots:
            active = self.slot_active
            return sum(active.values()) if isinstance(active, dict) else len(active)

    def run_approvals(self) -> list[dict[str, str]]:
        """Return active in-memory approval notices for runs owned by this coordinator."""
        with self._approval_lock:
            return [dict(approval) for approval in self._approvals.values()]

    def run_authentications(self) -> list[dict[str, Any]]:
        """Return active in-memory authentication lifecycle notices for runs owned by this coordinator."""
        with self._authentication_lock:
            return [{**item, "observation": dict(item["observation"])} for item in self._authentications.values()]

    # ---- Pause / resume / options / queue commands ----

    def is_paused(self, batch: str | None = None) -> bool:
        if self.pause_all_active:
            return True
        return bool(batch and batch in self.paused_jobs)

    def _set_durable_pause_all(self, paused: bool) -> tuple[jobs.DownstreamJob, ...]:
        store = self.job_store()
        try:
            self.ensure_migrated(store)
        except jobs.LegacyQueueConversionError:
            if store.exists():
                raise
            return ()
        return store.pause_all() if paused else store.resume_all()

    def pause_all(self) -> None:
        """Pause every running/durable job and release idle download slots while keeping queue order."""
        with self.jobs_lock, self.slots:
            held = self._set_durable_pause_all(True)
            self.pause_all_active = True
            self.paused_jobs.update(self.running_jobs)
            self.paused_jobs.update(job.id for job in held)
            for card in self.waiting.values():
                card["paused"] = True
                card["pause_all"] = True
            for batch in list(self.job_order):
                if batch not in self.slot_active:
                    self.release_slot(batch, keep_place=True)
            self.slots.notify_all()

    def resume_all(self) -> tuple[jobs.DownstreamJob, ...]:
        """Resume all paused jobs, restore slot ordering, and wake waiting workers."""
        with self.jobs_lock, self.slots:
            resumed = self._set_durable_pause_all(False)
            self.pause_all_active = False
            self.paused_jobs.difference_update(self.running_jobs)
            self.paused_jobs.difference_update(job.id for job in resumed)
            for card in self.waiting.values():
                card["paused"] = False
                card.pop("pause_all", None)
            for job in resumed:
                if job.id not in self.job_order:
                    self.number_job(job.id, retry=job.request.effective_options.get("kind") == "retry")
            for line in self.slot_line.values():
                line.sort(key=lambda batch: self.job_order.get(batch, float("inf")))
            self.slots.notify_all()
            return resumed

    def pause_job(
        self,
        batch: str,
        pause: bool,
        *,
        reason: jobs.FailureClassification | None = None,
    ) -> None:
        """Pause or resume one job, updating durable state, waiting cards, and idle slots."""
        with self.jobs_lock:
            store = self.job_store()
            job = store.get_job(batch)
            if job and job.state in jobs.ACTIVE_JOB_STATES:
                store.set_job_paused(batch, pause, reason=reason)
            held = pause or self.pause_all_active
            if held:
                self.paused_jobs.add(batch)
            else:
                self.paused_jobs.discard(batch)
            for card in list(self.waiting.values()):
                if card.get("batch") == batch:
                    card["paused"] = held
                    if held and self.pause_all_active:
                        card["pause_all"] = True
                    else:
                        card.pop("pause_all", None)
        with self.slots:
            if pause and batch not in self.slot_active:
                self.release_slot(batch, keep_place=True)
            self.slots.notify_all()

    def set_job_options(
        self,
        batch: str,
        override: dict[str, Any] | None,
        *,
        persist_job: bool = True,
    ) -> dict[str, Any] | None:
        """Update per-job runtime options under ``jobs_lock`` and optionally persist to ``JobStore``."""
        has_values = bool(override and (override.get("options") or override.get("service_options")))
        with self.jobs_lock:
            if persist_job:
                store = self.job_store()
                if store.get_job(batch) is not None:
                    store.set_job_options(batch, override if has_values else None)
            if has_values and override is not None:
                self.job_options[batch] = override
            else:
                self.job_options.pop(batch, None)
            return self.job_options.get(batch)

    def get_job_options(self, batch: str | None) -> dict[str, Any] | None:
        return self.job_options.get(batch) if batch else None

    def enqueue_waiting(
        self,
        card_id: str,
        card: dict[str, Any],
        *,
        worker: dict[str, Any] | None = None,
    ) -> None:
        with self.jobs_lock:
            self.waiting[card_id] = card
            if worker is not None:
                worker["stubs"][card_id] = card

    def take_out(self, card_id: str) -> dict[str, Any] | None:
        """Atomically remove a waiting episode from its job queue (None if already started)."""
        with self.jobs_lock:
            card = self.waiting.get(card_id)
            if card is not None:
                batch = card.get("batch")
                child = self.durable_child(batch, card["episodeId"])
                if child and (child.attempt_job_id or child.submission):
                    return None
                if batch and child and child.state in jobs.ACTIVE_CHILD_STATES:
                    self.job_store().cancel_child(
                        batch,
                        child.id,
                        paused=batch in self.paused_jobs or self.pause_all_active,
                    )
                self.waiting.pop(card_id)
                self.unqueued.add((batch, card_id))
        return card

    def queued_cards(self) -> list[dict[str, Any]]:
        """Return waiting episode cards enriched with durable pause reasons when paused."""
        cards = list(self.waiting.values())
        held = {card["batch"] for card in cards if card.get("paused") and card.get("batch")}
        try:
            reasons = {
                job.id: {"scope": why.scope, "code": why.code}
                for job in (self.job_store().load() if held else ())
                if job.id in held and (why := job.pause_reason)
            }
        except jobs.JobStoreError as error:
            print(no_credentials(error), flush=True)
            reasons = {}
        return [
            {**card, "pause": reasons[card["batch"]]} if card.get("paused") and card.get("batch") in reasons else card
            for card in cards
        ]

    def add_to_running_job(
        self,
        batch: str,
        ep: dict[str, Any],
        show: dict[str, Any],
        *,
        replace: bool = False,
        first: bool = False,
        card_factory: Callable[..., dict[str, Any]],
        checked_file_id_fn: Callable[[jobs.DownstreamJob, int], int | None] | None = None,
    ) -> bool:
        """Append or re-insert an episode into an open running batch worker."""
        if checked_file_id_fn is not None and (record := self.job_store().get_job(batch)):
            ep["checkedFileId"] = checked_file_id_fn(record, ep["id"])
        with self.jobs_lock:
            candidates = [
                j
                for j in self.batch_jobs.get(batch, [])
                if not j["closed"] and bool(j.get("replace")) == replace and j.get("extra") is None
            ]
            job = candidates[-1] if candidates else self.running_jobs.get(batch)
            if not job or job["closed"] or bool(job.get("replace")) != replace or job.get("extra") is not None:
                return False
            card = {
                **card_factory(ep, show, "manual", batch, replace, audio=job.get("audio") or ""),
                "paused": batch in self.paused_jobs,
            }
            if (batch, card["id"]) in self.unqueued:
                self.unqueued.discard((batch, card["id"]))
            elif first:
                job["episodes"].insert(job.get("at", 0), ep)
            else:
                job["episodes"].append(ep)
            if (grouped := job.get("grouped")) is not None:
                grouped.discard(ep["id"])
            self.waiting[card["id"]] = job["stubs"][card["id"]] = card
            return True

    def iter_job_episodes(
        self,
        episodes: list[dict[str, Any]],
        batch: str | None,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> Iterator[dict[str, Any]]:
        """Yield episodes in a batch while honoring pauses and dynamically added episodes."""
        index = 0
        while True:
            paused = False
            with self.jobs_lock:
                job = next(
                    (j for j in self.batch_jobs.get(batch or "", []) if j["episodes"] is episodes),
                    None,
                )
                if index >= len(episodes):
                    if job:
                        job["closed"] = True
                    return
                ep: dict[str, Any] = episodes[index]
                paused = batch in self.paused_jobs or self.pause_all_active
                if not paused and job:
                    job["at"] = index + 1
            if paused:
                child = self.durable_child(batch, ep.get("id"))
                can_proceed = bool(
                    child and (child.attempt_job_id or child.submission or child.state in jobs.TERMINAL_CHILD_STATES)
                )
                if not can_proceed:
                    sleep(1)
                    continue
                with self.jobs_lock:
                    job = next(
                        (j for j in self.batch_jobs.get(batch or "", []) if j["episodes"] is episodes),
                        None,
                    )
                    if index >= len(episodes):
                        if job:
                            job["closed"] = True
                        return
                    if episodes[index] is not ep and (batch in self.paused_jobs or self.pause_all_active):
                        continue
                    ep = episodes[index]
                    if job:
                        job["at"] = index + 1
            index += 1
            yield ep

    # ---- Per-server download slot fairness ----

    def number_job(self, job: str, *, retry: bool = False) -> None:
        """Assign a stable queue order number to ``job`` (retries sort ahead of regular picks)."""
        with self.slots:
            self.job_order.setdefault(job, next(self._job_numbers) - (RETRY_FIRST if retry else 0))

    def stop_waiting_runs(self, run_ids: Sequence[str]) -> None:
        with self.slots:
            self.stop_waiting.update(run_ids)
            self.slots.notify_all()

    def clear_stop_waiting(self, run_id: str) -> None:
        with self.slots:
            self.stop_waiting.discard(run_id)

    def waiting_for_slot(
        self,
        job: str,
        holders: list[str],
        line: list[str],
        *,
        has_job_id: bool,
        is_episode_run: bool,
        limit: int,
    ) -> tuple[bool, int]:
        held = (self.pause_all_active or (is_episode_run and job in self.paused_jobs)) and not has_job_id
        full = (
            limit
            and job not in holders
            and (len(holders) >= limit or next((j for j in line if j not in self.paused_jobs), job) != job)
        )
        return bool(held or full), 0 if held else limit

    @contextlib.contextmanager
    def download_slot(
        self,
        server: str,
        *,
        job: str | None = None,
        batch: str | None = None,
        run_id: str | None = None,
        kind: str | None = None,
        has_job_id: bool = False,
        is_episode_run: bool = False,
        limit_provider: Callable[[], int] | None = None,
        on_wait: Callable[[int], None] | None = None,
        cancelled_error: Callable[[str, str], Exception] = SlotCancelledError,
    ) -> Iterator[None]:
        """Acquire a fair per-server download slot for ``job``, honoring pauses and retry priority."""
        slot_key = job or batch or run_id or uuid.uuid4().hex
        get_limit = limit_provider or (lambda: int(self.settings_snapshot().values.get("downloads_at_once") or 0))
        current_limit = get_limit()
        with self.slots:
            holders = self.slot_jobs.setdefault(server, [])
            if slot_key not in holders:
                line = self.slot_line.setdefault(server, [])
                self.job_order.setdefault(
                    slot_key,
                    next(self._job_numbers) - (RETRY_FIRST if kind == "retry" else 0),
                )
                told = False
                try:
                    if self.lent.get(slot_key) == server:
                        del self.lent[slot_key]
                    else:
                        if (kept := self.lent.pop(slot_key, None)) is not None:
                            if slot_key in self.slot_line.get(kept, []):
                                self.slot_line[kept].remove(slot_key)
                        line.append(slot_key)
                    line.sort(key=lambda j: self.job_order.get(j, float("inf")))
                    while (
                        wait := self.waiting_for_slot(
                            slot_key,
                            holders,
                            line,
                            has_job_id=has_job_id,
                            is_episode_run=is_episode_run,
                            limit=current_limit,
                        )
                    )[0]:
                        limit = wait[1]
                        if run_id and run_id in self.stop_waiting:
                            self.stop_waiting.discard(run_id)
                            raise cancelled_error("Stopped before it started", "cancelled")
                        notify_limit = limit if (limit and on_wait is not None and not told) else 0
                        if notify_limit:
                            told = True
                        for other, held in self.slot_jobs.items():
                            if other != server and slot_key not in self.slot_active and slot_key in held:
                                held.remove(slot_key)
                                self.slots.notify_all()
                        if notify_limit and on_wait is not None:
                            self.slots.release()
                            try:
                                on_wait(notify_limit)
                                current_limit = get_limit()
                            finally:
                                self.slots.acquire()
                            continue
                        self.slots.wait(2)
                        if run_id and run_id in self.stop_waiting:
                            self.stop_waiting.discard(run_id)
                            raise cancelled_error("Stopped before it started", "cancelled")
                        self.slots.release()
                        try:
                            current_limit = get_limit()
                        finally:
                            self.slots.acquire()
                    if run_id and run_id in self.stop_waiting:
                        self.stop_waiting.discard(run_id)
                        raise cancelled_error("Stopped before it started", "cancelled")
                finally:
                    line.remove(slot_key)
                    self.slots.notify_all()
                if slot_key not in holders:
                    holders.append(slot_key)
            self.slot_active[slot_key] = self.slot_active.get(slot_key, 0) + 1
        try:
            yield
        finally:
            with self.slots:
                if self.slot_active.get(slot_key, 0) > 1:
                    self.slot_active[slot_key] -= 1
                else:
                    self.slot_active.pop(slot_key, None)
                    self.slots.notify_all()
                if slot_key not in self.slot_active and (not batch or batch in self.paused_jobs):
                    self.release_slot(slot_key, keep_place=bool(batch))
                elif slot_key not in self.slot_active:
                    line = self.slot_line.setdefault(server, [])
                    if any(self.job_order.get(j, 0) < 0 for j in line):
                        self.release_slot(slot_key, keep_place=True)
                        line.append(slot_key)
                        self.lent[slot_key] = server
                        line.sort(key=lambda j: self.job_order.get(j, float("inf")))

    def release_slot(self, job: str | None, *, keep_place: bool = False) -> None:
        """Release ``job``'s held download slots and optionally clear its queue place."""
        if not job:
            return
        with self.slots:
            for holders in self.slot_jobs.values():
                while job in holders:
                    holders.remove(job)
            if not keep_place:
                self.job_order.pop(job, None)
                if self.lent.pop(job, None) is not None:
                    for line in self.slot_line.values():
                        while job in line:
                            line.remove(job)
            self.slots.notify_all()

    def await_job_resume(
        self,
        run_id: str,
        batch: str,
        check_child_active: Callable[[], bool],
    ) -> bool:
        """Block until ``batch`` resumes or ``run_id`` is stopped; returns True if work remains active."""
        with self.slots:
            self.slots.wait_for(
                lambda: run_id in self.stop_waiting or (not self.pause_all_active and batch not in self.paused_jobs)
            )
            stopped = run_id in self.stop_waiting
        return not stopped and check_child_active()

    # ---- Queries & aiohttp integration ----

    def queue_snapshot(self) -> QueueSnapshot:
        """Return a thread-safe snapshot of current queue, reservation, and pause state."""
        with self.jobs_lock, self.capacity_lock, self.slots:
            return QueueSnapshot(
                running_batches=frozenset(self.running_jobs),
                reserved_batches=frozenset(self.reserved_starts),
                paused_batches=frozenset(self.paused_jobs),
                pause_all_active=self.pause_all_active,
                waiting_count=len(self.waiting),
                audio_pass_batches=frozenset(self.audio_passes),
                active_slot_batches=frozenset(self.slot_active),
            )

    def active_batches(self) -> frozenset[str]:
        snap = self.queue_snapshot()
        return snap.running_batches | snap.reserved_batches | snap.audio_pass_batches

    def background_cleanup_ctx(self, *, stop_timeout: float = 2.0):
        """Return an aiohttp ``cleanup_ctx`` hook supervising all registered background loops."""
        return self.loops.aiohttp_cleanup_ctx(stop_timeout=stop_timeout)

    def background_lifecycle(self, *, stop_timeout: float = 2.0):
        """Return ``(on_startup, cleanup_ctx)`` so loops start after ``restore_queue`` and stop first."""
        runs: dict[int, list[LoopRun]] = {}

        async def _start(app: Any) -> None:
            runs.setdefault(id(app), []).append(self.loops.start_run())

        async def _stop_ctx(app: Any):
            try:
                yield
            finally:
                stack = runs.get(id(app))
                if stack:
                    run = stack.pop()
                    if not stack:
                        runs.pop(id(app), None)
                    await run.stop(timeout=stop_timeout)

        return _start, _stop_ctx

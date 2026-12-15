"""Synchronous loop-bridge adapter over the async Engine for scheduler and servicecheck threads."""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar

from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.engine.types import (
    AuthSessionCreated,
    CancelOutcome,
    CdmReprovisionResult,
    CdmTestResult,
    DependencyCheck,
    Engine,
    EngineConfig,
    EnginePaths,
    HealthInfo,
    JobStarted,
    LogPage,
    MaintenanceCleared,
    PromptState,
    RefreshResult,
    RelayLogin,
    RelayServices,
    ReloadResult,
    SearchResult,
    ServiceCatalogue,
    TitlesResult,
    TrackList,
)
from downstream.downloader.core.remote_protocol import APIErrorCode

T = TypeVar("T")


class LoopBridge:
    """Owns the bound server event loop (or a lazy daemon fallback loop outside the server)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._server_loop: asyncio.AbstractEventLoop | None = None
        self._fallback_loop: asyncio.AbstractEventLoop | None = None
        self._fallback_thread: threading.Thread | None = None

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._server_loop = loop

    def unbind(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        with self._lock:
            if loop is None or self._server_loop is loop:
                self._server_loop = None

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._server_loop is not None and not self._server_loop.is_closed():
                return self._server_loop
            if self._fallback_loop is not None and not self._fallback_loop.is_closed():
                return self._fallback_loop
            ready = threading.Event()
            holder: dict[str, asyncio.AbstractEventLoop] = {}

            def _run() -> None:
                lp = asyncio.new_event_loop()
                asyncio.set_event_loop(lp)
                holder["loop"] = lp
                ready.set()
                lp.run_forever()

            thread = threading.Thread(target=_run, name="downstream-engine-loop", daemon=True)
            thread.start()
            ready.wait(timeout=5.0)
            self._fallback_loop = holder["loop"]
            self._fallback_thread = thread
            return self._fallback_loop

    def run(self, coro: Awaitable[T], timeout: float | None = 120.0) -> T:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        future: concurrent.futures.Future[T] | None = None
        for _attempt in range(2):
            loop = self._ensure_loop()
            if running is loop:
                if hasattr(coro, "close"):
                    coro.close()  # type: ignore[attr-defined]
                raise RuntimeError(
                    "SyncEngine called synchronously from the server event loop; await the async Engine directly"
                )
            try:
                future = asyncio.run_coroutine_threadsafe(coro, loop)  # type: ignore[arg-type]
                break
            except RuntimeError as exc:
                if loop.is_closed():
                    continue
                if hasattr(coro, "close"):
                    coro.close()  # type: ignore[attr-defined]
                raise EngineError(
                    APIErrorCode.NETWORK_ERROR,
                    f"Engine event loop unavailable: {exc}",
                    http_status=0,
                    retryable=True,
                ) from exc
        if future is None:
            if hasattr(coro, "close"):
                coro.close()  # type: ignore[attr-defined]
            raise EngineError(
                APIErrorCode.NETWORK_ERROR,
                "Engine event loop closed before operation could start",
                http_status=0,
                retryable=True,
            )
        try:
            return future.result(timeout=timeout)
        except TimeoutError as exc:
            future.cancel()
            raise EngineError(
                APIErrorCode.NETWORK_ERROR,
                "Engine operation timed out",
                http_status=0,
                retryable=True,
            ) from exc

    def close_fallback(self) -> None:
        with self._lock:
            lp = self._fallback_loop
            th = self._fallback_thread
            self._fallback_loop = None
            self._fallback_thread = None
        if lp is not None and not lp.is_closed():
            lp.call_soon_threadsafe(lp.stop)
            if th is not None and th.is_alive():
                th.join(timeout=5.0)
            with suppress(RuntimeError):
                lp.close()


_default_loop_bridge = LoopBridge()


def get_default_loop_bridge() -> LoopBridge:
    return _default_loop_bridge


Runner = Callable[[Awaitable[Any], float | None], Any]


class SyncCatalogue:
    """Synchronous view of Engine.catalogue for scheduler and servicecheck threads."""

    def __init__(self, engine: Engine, runner: Runner, default_timeout: float | None) -> None:
        self._engine = engine
        self._run = runner
        self._timeout = default_timeout

    def _t(self, timeout: float | None) -> float | None:
        return self._timeout if timeout is None else timeout

    def list_services(
        self,
        *,
        remote: str | None = None,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> ServiceCatalogue:
        return self._run(self._engine.catalogue.list_services(remote=remote, policy=policy), self._t(timeout))

    def list_relay_services(
        self,
        *,
        force_refresh: bool = False,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> list[RelayServices]:
        return self._run(
            self._engine.catalogue.list_relay_services(force_refresh=force_refresh, policy=policy),
            self._t(timeout),
        )

    def search(
        self,
        service: str,
        query: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> SearchResult:
        return self._run(
            self._engine.catalogue.search(service, query, options=options, remote=remote, policy=policy),
            self._t(timeout),
        )

    def list_titles(
        self,
        service: str,
        title_id: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> TitlesResult:
        return self._run(
            self._engine.catalogue.list_titles(service, title_id, options=options, remote=remote, policy=policy),
            self._t(timeout),
        )

    def list_tracks(
        self,
        service: str,
        title_id: str,
        *,
        wanted: Sequence[str] | str | None = None,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> TrackList:
        return self._run(
            self._engine.catalogue.list_tracks(
                service, title_id, wanted=wanted, options=options, remote=remote, policy=policy
            ),
            self._t(timeout),
        )

    def refresh_services(
        self,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> RefreshResult:
        return self._run(self._engine.catalogue.refresh_services(policy=policy), self._t(timeout))


class SyncJobs:
    """Synchronous view of Engine.jobs for scheduler threads."""

    def __init__(self, engine: Engine, runner: Runner, default_timeout: float | None) -> None:
        self._engine = engine
        self._run = runner
        self._timeout = default_timeout

    def _t(self, timeout: float | None) -> float | None:
        return self._timeout if timeout is None else timeout

    def start(
        self,
        service: str,
        title_id: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> JobStarted:
        return self._run(
            self._engine.jobs.start(service, title_id, options=options, remote=remote, policy=policy),
            self._t(timeout),
        )

    def list(
        self,
        *,
        status: str | None = None,
        service: str | None = None,
        sort_by: str = "created_time",
        sort_order: str = "desc",
        full: bool = False,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        return self._run(
            self._engine.jobs.list(
                status=status, service=service, sort_by=sort_by, sort_order=sort_order, full=full, policy=policy
            ),
            self._t(timeout),
        )

    def get(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self._run(self._engine.jobs.get(job_id, policy=policy), self._t(timeout))

    def cancel(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> CancelOutcome:
        return self._run(self._engine.jobs.cancel(job_id, policy=policy), self._t(timeout))

    def submit_input(
        self,
        job_id: str,
        response: str,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> None:
        self._run(self._engine.jobs.submit_input(job_id, response, policy=policy), self._t(timeout))

    def clear_finished(
        self,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> int:
        return self._run(self._engine.jobs.clear_finished(policy=policy), self._t(timeout))

    def retry(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> JobStarted:
        return self._run(self._engine.jobs.retry(job_id, policy=policy), self._t(timeout))

    def prioritize(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self._run(self._engine.jobs.prioritize(job_id, policy=policy), self._t(timeout))

    def get_speed_limits(
        self,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> dict[str, float | None]:
        return self._run(self._engine.jobs.get_speed_limits(policy=policy), self._t(timeout))

    def set_speed_limit(
        self,
        data: Mapping[str, Any],
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> dict[str, float | None]:
        return self._run(self._engine.jobs.set_speed_limit(data, policy=policy), self._t(timeout))

    def set_job_speed_limit(
        self,
        job_id: str,
        data: Mapping[str, Any],
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self._run(self._engine.jobs.set_job_speed_limit(job_id, data, policy=policy), self._t(timeout))

    def list_history(
        self,
        *,
        limit: Any = None,
        service: str | None = None,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self._run(self._engine.jobs.list_history(limit=limit, service=service, policy=policy), self._t(timeout))

    def delete_history(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> None:
        self._run(self._engine.jobs.delete_history(job_id, policy=policy), self._t(timeout))


class SyncAuth:
    """Synchronous view of Engine.auth for scheduler threads."""

    def __init__(self, engine: Engine, runner: Runner, default_timeout: float | None) -> None:
        self._engine = engine
        self._run = runner
        self._timeout = default_timeout

    def _t(self, timeout: float | None) -> float | None:
        return self._timeout if timeout is None else timeout

    def list_profiles(
        self,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> dict[str, list[str]]:
        return self._run(self._engine.auth.list_profiles(policy=policy), self._t(timeout))

    def create_session(
        self,
        service: str,
        *,
        title_id: str | None = None,
        auth_only: bool = False,
        options: Mapping[str, Any] | None = None,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> AuthSessionCreated:
        return self._run(
            self._engine.auth.create_session(
                service, title_id=title_id, auth_only=auth_only, options=options, policy=policy
            ),
            self._t(timeout),
        )

    def get_prompt(
        self,
        session_id: str,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> PromptState:
        return self._run(self._engine.auth.get_prompt(session_id, policy=policy), self._t(timeout))

    def submit_prompt(
        self,
        session_id: str,
        response: str,
        *,
        ask_id: str | None = None,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> None:
        self._run(self._engine.auth.submit_prompt(session_id, response, ask_id=ask_id, policy=policy), self._t(timeout))

    def close_session(
        self,
        session_id: str,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> dict[str, str]:
        return self._run(self._engine.auth.close_session(session_id, policy=policy), self._t(timeout))

    def list_relay_logins(
        self,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> list[RelayLogin]:
        return self._run(self._engine.auth.list_relay_logins(policy=policy), self._t(timeout))

    def submit_relay_login_input(
        self,
        login_id: str,
        response: str,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> None:
        self._run(self._engine.auth.submit_relay_login_input(login_id, response, policy=policy), self._t(timeout))


class SyncCdm:
    """Synchronous view of Engine.cdm for background alert/state threads."""

    def __init__(self, engine: Engine, runner: Runner, default_timeout: float | None) -> None:
        self._engine = engine
        self._run = runner
        self._timeout = default_timeout

    def _t(self, timeout: float | None) -> float | None:
        return self._timeout if timeout is None else timeout

    def list_devices(
        self,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        return self._run(self._engine.cdm.list_devices(policy=policy), self._t(timeout))

    def inventory(
        self,
        wvds: Path | None = None,
        prds: Path | None = None,
        *,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        return self._run(self._engine.cdm.inventory(wvds=wvds, prds=prds, policy=policy), self._t(timeout))

    def test_device(
        self,
        kind: str,
        name: str,
        *,
        wvds: Path | None = None,
        prds: Path | None = None,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> CdmTestResult:
        return self._run(
            self._engine.cdm.test_device(kind, name, wvds=wvds, prds=prds, policy=policy),
            self._t(timeout),
        )

    def reprovision_playready(
        self,
        name: str,
        *,
        wvds: Path | None = None,
        prds: Path | None = None,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> CdmReprovisionResult:
        return self._run(
            self._engine.cdm.reprovision_playready(name, wvds=wvds, prds=prds, policy=policy),
            self._t(timeout),
        )


class SyncSystem:
    """Synchronous view of Engine.system for scheduler threads."""

    def __init__(self, engine: Engine, runner: Runner, default_timeout: float | None) -> None:
        self._engine = engine
        self._run = runner
        self._timeout = default_timeout

    def _t(self, timeout: float | None) -> float | None:
        return self._timeout if timeout is None else timeout

    @property
    def started_at(self) -> datetime:
        return self._engine.system.started_at

    @property
    def proxy_refused(self) -> str:
        return self._engine.system.proxy_refused

    def clear_proxy_refused(self) -> None:
        self._engine.system.clear_proxy_refused()

    def paths(self) -> EnginePaths:
        return self._engine.system.paths()

    def tail(self, lines: int = 400, sep: str = "\n") -> str:
        return self._engine.system.tail(lines, sep)

    def health(self, *, policy: KeyPolicy | None = None, timeout: float | None = None) -> HealthInfo:
        return self._run(self._engine.system.health(policy=policy), self._t(timeout))

    def config(self, *, policy: KeyPolicy | None = None, timeout: float | None = None) -> EngineConfig:
        return self._run(self._engine.system.config(policy=policy), self._t(timeout))

    def env_check(self, *, policy: KeyPolicy | None = None, timeout: float | None = None) -> list[DependencyCheck]:
        return self._run(self._engine.system.env_check(policy=policy), self._t(timeout))

    def clear_cache(self, *, policy: KeyPolicy | None = None, timeout: float | None = None) -> MaintenanceCleared:
        return self._run(self._engine.system.clear_cache(policy=policy), self._t(timeout))

    def clear_temp(self, *, policy: KeyPolicy | None = None, timeout: float | None = None) -> MaintenanceCleared:
        return self._run(self._engine.system.clear_temp(policy=policy), self._t(timeout))

    def status(self, *, policy: KeyPolicy | None = None, timeout: float | None = None) -> dict[str, Any]:
        return self._run(self._engine.system.status(policy=policy), self._t(timeout))

    def sessions(self, *, policy: KeyPolicy | None = None, timeout: float | None = None) -> list[dict[str, Any]]:
        return self._run(self._engine.system.sessions(policy=policy), self._t(timeout))

    def logs(
        self,
        *,
        since: int = 0,
        level: str | None = None,
        logger: str | None = None,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> LogPage:
        return self._run(
            self._engine.system.logs(since=since, level=level, logger=logger, policy=policy),
            self._t(timeout),
        )

    def reload(
        self,
        *,
        config_path: Path | None = None,
        reload_services: bool = True,
        drain: bool = True,
        policy: KeyPolicy | None = None,
        timeout: float | None = None,
    ) -> ReloadResult:
        return self._run(
            self._engine.system.reload(
                config_path=config_path,
                reload_services=reload_services,
                drain=drain,
                policy=policy,
            ),
            self._t(timeout),
        )


class SyncEngine:
    """Thin synchronous adapter over any async Engine for worker threads (sync.py, servicecheck.py)."""

    def __init__(
        self,
        engine: Engine,
        *,
        bridge: LoopBridge | None = None,
        runner: Runner | None = None,
        default_timeout: float | None = 120.0,
    ) -> None:
        self._engine = engine
        self._bridge = bridge or _default_loop_bridge
        self._runner: Runner = runner if runner is not None else self._bridge.run
        self._default_timeout = default_timeout
        self.catalogue = SyncCatalogue(engine, self._runner, default_timeout)
        self.jobs = SyncJobs(engine, self._runner, default_timeout)
        self.auth = SyncAuth(engine, self._runner, default_timeout)
        self.cdm = SyncCdm(engine, self._runner, default_timeout)
        self.system = SyncSystem(engine, self._runner, default_timeout)

    @property
    def async_engine(self) -> Engine:
        return self._engine

    def with_timeout(self, seconds: float) -> SyncEngine:
        """Return a timeout-bounded view sharing the same Engine and runner."""
        return SyncEngine(self._engine, bridge=self._bridge, runner=self._runner, default_timeout=seconds)

    def close(self) -> None:
        return None

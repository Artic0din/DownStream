"""Embedded Engine implementation for health, config, maintenance, logs, telemetry, and atomic reload."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from downstream.downloader.core import __code_hash__, __version__
from downstream.downloader.core import config as core_config_module
from downstream.downloader.core import service_repo
from downstream.downloader.core import services as services_module
from downstream.downloader.core.api import handlers
from downstream.downloader.core.api.download_manager import get_download_manager
from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.api.key_policy import KeyPolicy, invalidate_internal_policy
from downstream.downloader.core.api.session_store import get_session_store
from downstream.downloader.core.api.stats import ring
from downstream.downloader.core.engine.runtime import EngineRuntime
from downstream.downloader.core.engine.types import (
    DependencyCheck,
    EngineConfig,
    EnginePaths,
    HealthInfo,
    LogPage,
    MaintenanceCleared,
    ReloadResult,
)
from downstream.downloader.core.proxies.proxy import CATALOGUES
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.downloader.core.server_runtime import apply_standalone_config_reload
from downstream.downloader.core.services import Services
from downstream.downloader.core.utils.redact import redact_secrets

log = logging.getLogger("downstream.engine")


class EmbeddedSystem:
    """In-process health, effective config, maintenance, logs, paths, and atomic reload."""

    def __init__(self, runtime: EngineRuntime) -> None:
        self._runtime = runtime

    @property
    def started_at(self) -> datetime:
        return self._runtime.started_at

    @property
    def proxy_refused(self) -> str:
        return self._runtime.proxy_refused

    def clear_proxy_refused(self) -> None:
        self._runtime.proxy_refused = ""

    def paths(self) -> EnginePaths:
        cfg = core_config_module.config
        cfg_path = core_config_module.get_config_path() or (cfg.directories.user_configs / cfg._Filenames.root_config)
        return EnginePaths(
            config=Path(cfg_path),
            cookies=Path(cfg.directories.cookies),
            cache=Path(cfg.directories.cache),
            temp=Path(cfg.directories.temp),
            downloads=Path(cfg.directories.downloads),
            wvds=Path(cfg.directories.wvds),
            prds=Path(cfg.directories.prds),
        )

    def tail(self, lines: int = 400, sep: str = "\n") -> str:
        records = ring.since(0)[-lines:]
        formatted = [
            f"{r.get('ts', '')} {r.get('level', '')} {r.get('logger', '')}: {r.get('msg', '')}".strip() for r in records
        ]
        return sep.join(formatted)

    async def health(self, *, policy: KeyPolicy | None = None) -> HealthInfo:
        async def _op(_policy: KeyPolicy) -> HealthInfo:
            from downstream.downloader.core.api.routes import latest_release

            try:
                latest_version = await latest_release()
                update_info: dict[str, Any] = {
                    "update_available": latest_version is not None,
                    "current_version": __version__,
                    "latest_version": latest_version,
                }
            except Exception as e:
                log.warning("Failed to check for updates: %s", e)
                update_info = {
                    "update_available": None,
                    "current_version": __version__,
                    "latest_version": None,
                }
            return HealthInfo(
                status="ok",
                version=__version__,
                code_hash=__code_hash__ or None,
                draining=get_session_store().draining,
                update_check=update_info,
            )

        return await self._runtime.run("health", _op, policy=policy)

    async def config(self, *, policy: KeyPolicy | None = None) -> EngineConfig:
        async def _op(eff_policy: KeyPolicy) -> EngineConfig:
            cfg = core_config_module.config
            manager = get_download_manager()
            serve_cfg = cfg.serve or {}
            allowed = eff_policy.services
            service_tags = Services.get_tags()
            if allowed is not None:
                service_tags = [t for t in service_tags if t in allowed]

            serve_view: dict[str, Any] = {
                "max_concurrent_downloads": manager.max_concurrent_downloads,
                "job_retention_hours": manager.job_retention_hours,
                "history_limit": int(serve_cfg.get("history_limit", 100)),
                "services": serve_cfg.get("services") or None,
                "remote_only": bool(serve_cfg.get("remote_only", False)),
                "cdm_overrides": handlers.redact_config(serve_cfg.get("cdm_overrides")),
                "allow_job_credentials": bool(serve_cfg.get("allow_job_credentials", False)),
                "server_accounts": {
                    tag: handlers.server_account_regions(tag)
                    for tag in (serve_cfg.get("server_accounts") or {})
                    if eff_policy.allows("server_accounts", tag)
                }
                or None,
            }
            directories = (
                {
                    "downloads": str(cfg.directories.downloads),
                    "temp": str(cfg.directories.temp),
                    "cache": str(cfg.directories.cache),
                }
                if eff_policy.admin
                else None
            )
            raw_cdm = dict(cfg.cdm or {}) if isinstance(cfg.cdm, dict) else {}
            return EngineConfig(
                dl=handlers.redact_config(cfg.dl),
                cdm=raw_cdm if eff_policy.is_internal else {},
                serve=serve_view,
                services=service_tags,
                remote_services=list(cfg.remote_services or {}),
                directories=directories,
            )

        return await self._runtime.run("server_config", _op, policy=policy)

    async def env_check(self, *, policy: KeyPolicy | None = None) -> list[DependencyCheck]:
        async def _op(_policy: KeyPolicy) -> list[DependencyCheck]:
            from downstream.downloader.commands.env import get_dependencies

            def _run_checks() -> list[DependencyCheck]:
                checks: list[DependencyCheck] = []
                for dep in get_dependencies():
                    binary = dep["binary"]
                    checks.append(
                        DependencyCheck(
                            name=str(dep["name"]),
                            installed=binary is not None,
                            version=handlers.binary_version(binary),
                            required=bool(dep["required"]),
                        )
                    )
                return checks

            return await asyncio.to_thread(_run_checks)

        return await self._runtime.run("env_check", _op, policy=policy)

    async def clear_cache(self, *, policy: KeyPolicy | None = None) -> MaintenanceCleared:
        async def _op(eff_policy: KeyPolicy) -> MaintenanceCleared:
            from downstream.downloader.commands.env import clear_directory

            handlers.require_admin(eff_policy)
            handlers.require_no_active_downloads("clear cache")
            _, freed_bytes = await asyncio.to_thread(clear_directory, core_config_module.config.directories.cache)
            return MaintenanceCleared(cleared=True, freed_bytes=int(freed_bytes))

        return await self._runtime.run("clear_cache", _op, policy=policy)

    async def clear_temp(self, *, policy: KeyPolicy | None = None) -> MaintenanceCleared:
        async def _op(eff_policy: KeyPolicy) -> MaintenanceCleared:
            from downstream.downloader.commands.env import clear_directory

            handlers.require_admin(eff_policy)
            handlers.require_no_active_downloads("clear temp")
            _, freed_bytes = await asyncio.to_thread(clear_directory, core_config_module.config.directories.temp)
            return MaintenanceCleared(cleared=True, freed_bytes=int(freed_bytes))

        return await self._runtime.run("clear_temp", _op, policy=policy)

    async def status(self, *, policy: KeyPolicy | None = None) -> dict[str, Any]:
        async def _op(eff_policy: KeyPolicy) -> dict[str, Any]:
            handlers.require_admin(eff_policy)
            return handlers.dashboard_status()

        return await self._runtime.run("dashboard_status", _op, policy=policy, allow_config_error=True)

    async def sessions(self, *, policy: KeyPolicy | None = None) -> list[dict[str, Any]]:
        async def _op(eff_policy: KeyPolicy) -> list[dict[str, Any]]:
            handlers.require_admin(eff_policy)
            return [entry.summary() for entry in get_session_store().list()]

        return await self._runtime.run("dashboard_sessions", _op, policy=policy)

    async def logs(
        self,
        *,
        since: int = 0,
        level: str | None = None,
        logger: str | None = None,
        policy: KeyPolicy | None = None,
    ) -> LogPage:
        async def _op(eff_policy: KeyPolicy) -> LogPage:
            handlers.require_admin(eff_policy)
            before = ring.seq
            records = ring.since(since, level, logger)
            return LogPage(seq=handlers._poll_cursor(before, records), records=records)

        return await self._runtime.run("dashboard_logs", _op, policy=policy, allow_config_error=True)

    async def reload(self, *, policy: KeyPolicy | None = None) -> ReloadResult:
        """Atomically drain, verify idle, reload downstream.yaml, refresh changed Services, and undrain."""

        async def _op(eff_policy: KeyPolicy) -> ReloadResult:
            handlers.require_admin(eff_policy)
            async with self._runtime.reload_lock():
                store = get_session_store()
                manager = get_download_manager()
                staging = service_repo.StagedServiceRepos()

                def _promote() -> None:
                    with services_module.RELOAD_LOCK:  # no lazy service import reads a clone mid-reset
                        staging.promote()

                def _cleanup_off_loop() -> None:
                    with services_module.RELOAD_LOCK:
                        staging.cleanup()

                store.start_drain()
                try:
                    active_jobs = sum(
                        1
                        for j in manager.list_jobs()
                        if getattr(getattr(j, "status", None), "value", str(getattr(j, "status", "")))
                        in ("downloading", "queued")
                    )
                    active_sessions = len(store.list())
                    if active_jobs or active_sessions:
                        raise EngineError(
                            APIErrorCode.CONFLICT,
                            "Downloader is still downloading: restart it once it is done",
                        )

                    cfg_path = core_config_module.get_config_path()
                    reloaded = None
                    if cfg_path and cfg_path.is_file():
                        try:
                            reloaded = await asyncio.to_thread(core_config_module.Config.from_yaml, cfg_path)
                        except (Exception, SystemExit) as exc:
                            raise EngineError(
                                APIErrorCode.INVALID_INPUT,
                                f"Could not reload downstream.yaml: {redact_secrets(str(exc))}",
                            ) from None

                    if reloaded is not None:
                        server_runtime = self._runtime.server_runtime
                        explicit_serve = (
                            server_runtime.options.explicit_serve_cfg if server_runtime is not None else None
                        )
                        await _finish_off_loop(
                            lambda: staging.stage(
                                reloaded.directories.services,
                                data_dir=reloaded.directories.data,
                                force=bool(reloaded.services_repo_force),
                            )
                        )
                        candidate_services = await asyncio.to_thread(
                            services_module.CandidateServiceMetadata.for_server_accounts,
                            reloaded.directories,
                            reloaded.serve,
                            explicit_serve,
                            staged=staging.overrides,
                        )
                        # promote only once the config is accepted (a forced reset must not discard local
                        # edits for a rejected reload) and before it applies, so a failed promotion keeps
                        # the previous config.
                        # shortcut: promotion's local git calls block the loop, move them off it if a
                        # reload ever runs while requests are served
                        try:
                            if server_runtime is not None:
                                outcome = server_runtime.apply_config_reload(
                                    reloaded,
                                    config_path=cfg_path,
                                    resolve_candidate_services=True,
                                    candidate_services=candidate_services,
                                    before_apply=_promote,
                                )
                            else:
                                outcome = apply_standalone_config_reload(
                                    reloaded,
                                    config_path=cfg_path,
                                    resolve_candidate_services=True,
                                    candidate_services=candidate_services,
                                    before_apply=_promote,
                                )
                        except service_repo.PromotionError as exc:
                            raise EngineError(
                                APIErrorCode.CONFLICT, f"Could not reload downstream.yaml: {redact_secrets(str(exc))}"
                            ) from None
                        if not outcome.applied:
                            if outcome.restart_required:
                                raise EngineError(
                                    APIErrorCode.CONFLICT,
                                    "Restart the DownStream server process to apply changes to: "
                                    + ", ".join(outcome.restart_required),
                                    details={"restart_required": list(outcome.restart_required)},
                                )
                            raise EngineError(
                                APIErrorCode.INVALID_INPUT,
                                f"Could not reload downstream.yaml: {redact_secrets(outcome.error or 'Invalid serve configuration')}",
                            )
                        staging.commit()
                    else:
                        if cfg_path is None:
                            core_config_module.config_load_error = None
                        CATALOGUES.clear()
                        if self._runtime.server_runtime is not None:
                            self._runtime.server_runtime.sync_live_serve_config()
                        invalidate_internal_policy()
                        with suppress(Exception):
                            handlers.reset_remote_pool()

                    self._runtime.invalidate_relay_cache()
                    self._runtime.proxy_refused = ""

                    def _reload_services_off_loop() -> tuple[str, ...]:
                        with services_module.RELOAD_LOCK:
                            old_paths = {p.parent.stem: p for p in services_module.SERVICES}
                            old_tags = set(old_paths) | set(services_module.MODULES)
                            old_commits = dict(services_module.LOADED_COMMITS)
                            new_paths_list, new_shadowed = services_module.discover_services()
                            new_paths = {p.parent.stem: p for p in new_paths_list}
                            changed_tags = (
                                (old_tags ^ set(new_paths))
                                | {t for t in (set(old_paths) & set(new_paths)) if old_paths[t] != new_paths[t]}
                                | services_module.restart_reimports(new_paths)
                            )
                            repo_heads: dict[Path, str | None] = {}
                            for tag, path in new_paths.items():
                                source = path.parent.parent
                                if (source / ".git").exists():
                                    if source not in repo_heads:
                                        repo_heads[source] = service_repo.head(source)
                                    cur_head = repo_heads[source]
                                    if cur_head and old_commits.get(tag) and cur_head != old_commits[tag]:
                                        changed_tags.add(tag)
                            services_module.SERVICES[:] = new_paths_list
                            services_module.SHADOWED[:] = new_shadowed
                            if changed_tags:
                                services_module.reload_services(changed_tags)
                            return tuple(sorted(changed_tags))

                    changed = await _finish_off_loop(_reload_services_off_loop)
                    self._runtime.started_at = datetime.now(UTC)
                    return ReloadResult(reloaded_at=self._runtime.started_at, changed_services=changed)
                finally:
                    if staging.root is not None:
                        # a rejected or cancelled reload puts back any clone it promoted
                        with suppress(Exception, asyncio.CancelledError):
                            await _finish_off_loop(_cleanup_off_loop)
                    with suppress(Exception):
                        store.stop_drain()

        return await self._runtime.run("reload", _op, policy=policy, allow_config_error=True)


_T = TypeVar("_T")


async def _finish_off_loop(fn: Callable[[], _T]) -> _T:
    """Run ``fn`` in a worker thread and wait for it to finish even when cancelled, then re-raise the cancellation.

    The reload lock and drain stay held until the worker exits, so a cancelled reload never
    leaves a thread mutating services or staging clones after cleanup.
    """
    task = asyncio.ensure_future(asyncio.to_thread(fn))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            if cancelled:
                log.warning("a cancelled reload's worker failed", exc_info=True)
                break
            raise
    if cancelled:
        raise asyncio.CancelledError
    return task.result()

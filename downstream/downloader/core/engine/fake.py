"""In-memory FakeEngine adapter implementing the Engine Protocol for web and scheduler tests."""

from __future__ import annotations

import asyncio
import inspect
from collections import defaultdict, deque
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.engine.sync_adapter import SyncEngine
from downstream.downloader.core.engine.types import (
    AuthOperations,
    AuthSessionCreated,
    CancelOutcome,
    CatalogueOperations,
    CdmOperations,
    CdmReprovisionResult,
    CdmTestResult,
    DependencyCheck,
    EngineConfig,
    EnginePaths,
    HealthInfo,
    JobOperations,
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
    SystemOperations,
    TitlesResult,
    TrackList,
)
from downstream.downloader.core.remote_protocol import APIErrorCode, AuthStatus


class _FakeCore:
    """Shared call recorder, fault injector, and hook table for FakeEngine."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._failures: dict[str, deque[Exception]] = defaultdict(deque)
        self._handlers: dict[str, Callable[..., Any]] = {}

    def record(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((name, args, kwargs))
        if self._failures.get(name):
            raise self._failures[name].popleft()
        handler = self._handlers.get(name)
        if handler is not None:
            return handler(*args, **kwargs)
        return _UNSET

    def fail_next(self, name: str, error: Exception) -> None:
        self._failures[name].append(error)

    def on_call(self, name: str, fn: Callable[..., Any]) -> None:
        self._handlers[name] = fn

    def recorded(self, name: str) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
        return [(args, kwargs) for op, args, kwargs in self.calls if op == name]


_UNSET = object()


class FakeCatalogue:
    """In-memory CatalogueOperations adapter."""

    def __init__(
        self,
        core: _FakeCore,
        *,
        services: list[dict[str, Any]] | None = None,
        load_errors: list[str] | None = None,
        relay_services: list[RelayServices] | None = None,
        search_results: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
        titles: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
        tracks: dict[tuple[str, str], dict[str, Any]] | None = None,
    ) -> None:
        self._core = core
        self.services: list[dict[str, Any]] = list(services or [])
        self.load_errors: list[str] = list(load_errors or [])
        self.relay_services: list[RelayServices] = list(relay_services or [])
        self.search_results: dict[tuple[str, str], list[dict[str, Any]]] = dict(search_results or {})
        self.titles: dict[tuple[str, str], list[dict[str, Any]]] = dict(titles or {})
        self.tracks: dict[tuple[str, str], dict[str, Any]] = dict(tracks or {})
        self.refresh_result = RefreshResult(refreshed=True, repos=[])

    async def list_services(
        self,
        *,
        remote: str | None = None,
        policy: KeyPolicy | None = None,
    ) -> ServiceCatalogue:
        res = self._core.record("catalogue.list_services", remote=remote, policy=policy)
        if res is not _UNSET:
            return res
        if remote:
            for relay in self.relay_services:
                if relay.name == remote:
                    return ServiceCatalogue(services=list(relay.services), load_errors=[])
            return ServiceCatalogue(services=[], load_errors=[])
        return ServiceCatalogue(services=list(self.services), load_errors=list(self.load_errors))

    async def list_relay_services(
        self,
        *,
        force_refresh: bool = False,
        policy: KeyPolicy | None = None,
    ) -> list[RelayServices]:
        res = self._core.record("catalogue.list_relay_services", force_refresh=force_refresh, policy=policy)
        if res is not _UNSET:
            return res
        return list(self.relay_services)

    async def search(
        self,
        service: str,
        query: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> SearchResult:
        res = self._core.record(
            "catalogue.search", service, query, options=dict(options or {}), remote=remote, policy=policy
        )
        if res is not _UNSET:
            return res
        hits = list(self.search_results.get((service, query), self.search_results.get((service, "*"), [])))
        return SearchResult(results=hits, count=len(hits))

    async def list_titles(
        self,
        service: str,
        title_id: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> TitlesResult:
        res = self._core.record(
            "catalogue.list_titles", service, title_id, options=dict(options or {}), remote=remote, policy=policy
        )
        if inspect.isawaitable(res):
            res = await res
        if res is not _UNSET:
            return res
        found = list(self.titles.get((service, title_id), self.titles.get((service, "*"), [])))
        return TitlesResult(titles=found)

    async def list_tracks(
        self,
        service: str,
        title_id: str,
        *,
        wanted: Sequence[str] | str | None = None,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> TrackList:
        res = self._core.record(
            "catalogue.list_tracks",
            service,
            title_id,
            wanted=wanted,
            options=dict(options or {}),
            remote=remote,
            policy=policy,
        )
        if res is not _UNSET:
            return res
        raw = self.tracks.get((service, title_id), self.tracks.get((service, "*")))
        if raw is None:
            raise EngineError(APIErrorCode.NO_CONTENT, "No tracks seeded in FakeEngine")
        return TrackList(raw=dict(raw))

    async def refresh_services(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> RefreshResult:
        res = self._core.record("catalogue.refresh_services", policy=policy)
        if res is not _UNSET:
            return res
        return self.refresh_result


class FakeJobs:
    """In-memory JobOperations adapter."""

    def __init__(self, core: _FakeCore, *, jobs: dict[str, dict[str, Any]] | None = None) -> None:
        self._core = core
        self.jobs: dict[str, dict[str, Any]] = dict(jobs or {})
        self.inputs: list[tuple[str, str]] = []
        self._global_speed_limit: float | None = None
        self._seq = 0

    @staticmethod
    def _effective_owner(policy: KeyPolicy | None) -> str:
        return policy.owner_key if policy is not None else "anonymous"

    def _owns(self, job: dict[str, Any], policy: KeyPolicy | None) -> bool:
        owner = job.get("owner_key")
        return owner is None or owner == self._effective_owner(policy)

    @staticmethod
    def _public_job(job: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in job.items() if k != "owner_key"}

    def _next_job_id(self) -> str:
        while True:
            self._seq += 1
            candidate = f"fake-job-{self._seq}"
            if candidate not in self.jobs:
                return candidate

    async def start(
        self,
        service: str,
        title_id: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> JobStarted:
        res = self._core.record(
            "jobs.start", service, title_id, options=dict(options or {}), remote=remote, policy=policy
        )
        if res is not _UNSET:
            return res
        job_id = self._next_job_id()
        created = datetime.now(UTC).isoformat()
        self.jobs[job_id] = {
            "job_id": job_id,
            "service": service,
            "title_id": title_id,
            "status": "queued",
            "created_time": created,
            "parameters": dict(options or {}),
            "owner_key": self._effective_owner(policy),
        }
        return JobStarted(job_id=job_id, status="queued", created_time=created)

    async def list(
        self,
        *,
        status: str | None = None,
        service: str | None = None,
        sort_by: str = "created_time",
        sort_order: str = "desc",
        full: bool = False,
        policy: KeyPolicy | None = None,
    ) -> list[dict[str, Any]]:
        res = self._core.record(
            "jobs.list",
            status=status,
            service=service,
            sort_by=sort_by,
            sort_order=sort_order,
            full=full,
            policy=policy,
        )
        if res is not _UNSET:
            return res
        items = [j for j in self.jobs.values() if self._owns(j, policy)]
        if status:
            items = [j for j in items if j.get("status") == status]
        if service:
            items = [j for j in items if j.get("service") == service]
        return [self._public_job(j) for j in items]

    async def get(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]:
        res = self._core.record("jobs.get", job_id, policy=policy)
        if res is not _UNSET:
            return res
        if job_id not in self.jobs or not self._owns(self.jobs[job_id], policy):
            raise EngineError(APIErrorCode.JOB_NOT_FOUND, "Job not found", details={"job_id": job_id})
        return self._public_job(self.jobs[job_id])

    async def cancel(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> CancelOutcome:
        res = self._core.record("jobs.cancel", job_id, policy=policy)
        if res is not _UNSET:
            return res
        if job_id not in self.jobs or not self._owns(self.jobs[job_id], policy):
            raise EngineError(APIErrorCode.JOB_NOT_FOUND, "Job not found", details={"job_id": job_id})
        job = self.jobs[job_id]
        if job.get("status") in ("completed", "failed", "cancelled"):
            del self.jobs[job_id]
            return CancelOutcome(job_id=job_id, action="removed")
        job["status"] = "cancelled"
        return CancelOutcome(job_id=job_id, action="cancelled")

    async def submit_input(
        self,
        job_id: str,
        response: str | None,
        *,
        policy: KeyPolicy | None = None,
    ) -> None:
        res = self._core.record("jobs.submit_input", job_id, response, policy=policy)
        if res is not _UNSET:
            return
        if job_id not in self.jobs or not self._owns(self.jobs[job_id], policy):
            raise EngineError(APIErrorCode.JOB_NOT_FOUND, "Job not found", details={"job_id": job_id})
        if response is None:
            raise EngineError(APIErrorCode.INVALID_INPUT, "Missing required field: response")
        self.inputs.append((job_id, response))

    async def clear_finished(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> int:
        res = self._core.record("jobs.clear_finished", policy=policy)
        if res is not _UNSET:
            return res
        finished = [
            jid
            for jid, job in self.jobs.items()
            if self._owns(job, policy) and job.get("status") in ("completed", "failed", "cancelled")
        ]
        for jid in finished:
            del self.jobs[jid]
        return len(finished)

    async def retry(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> JobStarted:
        res = self._core.record("jobs.retry", job_id, policy=policy)
        if res is not _UNSET:
            return res
        if job_id not in self.jobs or not self._owns(self.jobs[job_id], policy):
            raise EngineError(APIErrorCode.JOB_NOT_FOUND, "Job not found", details={"job_id": job_id})
        job = self.jobs[job_id]
        effective_owner = self._effective_owner(policy)
        if job.get("status") not in ("completed", "failed", "cancelled"):
            raise EngineError(
                APIErrorCode.CONFLICT,
                "Only completed, failed, or cancelled jobs can be retried",
                details={"job_id": job_id, "status": job.get("status")},
            )
        new_id = self._next_job_id()
        created = datetime.now(UTC).isoformat()
        self.jobs[new_id] = {
            "job_id": new_id,
            "service": job["service"],
            "title_id": job["title_id"],
            "status": "queued",
            "created_time": created,
            "parameters": dict(job.get("parameters") or {}),
            "owner_key": effective_owner,
        }
        return JobStarted(job_id=new_id, status="queued", created_time=created)

    async def prioritize(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]:
        res = self._core.record("jobs.prioritize", job_id, policy=policy)
        if res is not _UNSET:
            return res
        if job_id not in self.jobs or not self._owns(self.jobs[job_id], policy):
            raise EngineError(APIErrorCode.JOB_NOT_FOUND, "Job not found", details={"job_id": job_id})
        if self.jobs[job_id].get("status") != "queued":
            raise EngineError(
                APIErrorCode.CONFLICT,
                "Only queued jobs can be prioritized",
                details={"job_id": job_id, "status": self.jobs[job_id].get("status")},
            )
        return {"job_id": job_id, "position": "front"}

    async def get_speed_limits(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, float | None]:
        res = self._core.record("jobs.get_speed_limits", policy=policy)
        if res is not _UNSET:
            return res
        return {"global_speed_limit": self._global_speed_limit, "job_speed_limit": self._global_speed_limit}

    async def set_speed_limit(
        self,
        data: Mapping[str, Any],
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, float | None]:
        from downstream.downloader.core.api.job_handlers import requested_speed_limit

        res = self._core.record("jobs.set_speed_limit", dict(data), policy=policy)
        if res is not _UNSET:
            return res
        self._global_speed_limit = requested_speed_limit(dict(data))
        return {"global_speed_limit": self._global_speed_limit, "job_speed_limit": self._global_speed_limit}

    async def set_job_speed_limit(
        self,
        job_id: str,
        data: Mapping[str, Any],
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]:
        from downstream.downloader.core.api.job_handlers import requested_speed_limit

        res = self._core.record("jobs.set_job_speed_limit", job_id, dict(data), policy=policy)
        if res is not _UNSET:
            return res
        rate = requested_speed_limit(dict(data))
        if job_id not in self.jobs:
            raise EngineError(APIErrorCode.JOB_NOT_FOUND, "Job not found", details={"job_id": job_id})
        status = self.jobs[job_id].get("status")
        if status in ("completed", "failed", "cancelled"):
            raise EngineError(
                APIErrorCode.CONFLICT,
                "Only a queued or running job takes a speed limit",
                details={"job_id": job_id, "status": status},
            )
        self.jobs[job_id]["speed_limit"] = rate
        return {"job_id": job_id, "speed_limit": rate}

    async def list_history(
        self,
        *,
        limit: Any = None,
        service: str | None = None,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]:
        res = self._core.record("jobs.list_history", limit=limit, service=service, policy=policy)
        if res is not _UNSET:
            return res
        return {"history": [], "count": 0}

    async def delete_history(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> None:
        res = self._core.record("jobs.delete_history", job_id, policy=policy)
        if res is not _UNSET:
            return
        raise EngineError(APIErrorCode.NOT_FOUND, "History entry not found", details={"job_id": job_id})


class FakeAuth:
    """In-memory AuthOperations adapter."""

    def __init__(
        self,
        core: _FakeCore,
        *,
        profiles: dict[str, list[str]] | None = None,
        prompts: dict[str, PromptState] | None = None,
        relay_logins: list[RelayLogin] | None = None,
    ) -> None:
        self._core = core
        self.profiles: dict[str, list[str]] = dict(profiles or {})
        self.prompts: dict[str, PromptState] = dict(prompts or {})
        self.relay_logins: list[RelayLogin] = list(relay_logins or [])
        self.closed_sessions: list[str] = []
        self.submitted_prompts: list[tuple[str, str, str | None]] = []
        self.relay_inputs: list[tuple[str, str]] = []
        self._seq = 0

    def seed_prompt(self, session_id: str, state: PromptState) -> None:
        self.prompts[session_id] = state

    async def list_profiles(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, list[str]]:
        res = self._core.record("auth.list_profiles", policy=policy)
        if res is not _UNSET:
            return res
        return {k: list(v) for k, v in self.profiles.items()}

    async def create_session(
        self,
        service: str,
        *,
        title_id: str | None = None,
        auth_only: bool = False,
        options: Mapping[str, Any] | None = None,
        policy: KeyPolicy | None = None,
    ) -> AuthSessionCreated:
        res = self._core.record(
            "auth.create_session",
            service,
            title_id=title_id,
            auth_only=auth_only,
            options=dict(options or {}),
            policy=policy,
        )
        if res is not _UNSET:
            return res
        self._seq += 1
        sid = str((options or {}).get("session_id") or f"fake-session-{self._seq}")
        self.prompts.setdefault(sid, PromptState(status=AuthStatus.AUTHENTICATING))
        return AuthSessionCreated(session_id=sid, service=service, status=AuthStatus.AUTHENTICATING)

    async def get_prompt(
        self,
        session_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> PromptState:
        res = self._core.record("auth.get_prompt", session_id, policy=policy)
        if res is not _UNSET:
            return res
        if session_id not in self.prompts:
            raise EngineError(APIErrorCode.SESSION_NOT_FOUND, "Session not found", details={"session_id": session_id})
        return self.prompts[session_id]

    async def submit_prompt(
        self,
        session_id: str,
        response: str | None,
        *,
        ask_id: Any = None,
        policy: KeyPolicy | None = None,
    ) -> None:
        res = self._core.record("auth.submit_prompt", session_id, response, ask_id=ask_id, policy=policy)
        if res is not _UNSET:
            return
        if session_id not in self.prompts:
            raise EngineError(APIErrorCode.SESSION_NOT_FOUND, "Session not found", details={"session_id": session_id})
        if response is None:
            raise EngineError(APIErrorCode.INVALID_INPUT, "Missing required field: response")
        if ask_id is not None and not isinstance(ask_id, str):
            raise EngineError(APIErrorCode.INVALID_INPUT, "ask_id must be a string")
        self.submitted_prompts.append((session_id, response, ask_id))

    async def close_session(
        self,
        session_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, str]:
        res = self._core.record("auth.close_session", session_id, policy=policy)
        if res is not _UNSET:
            return res
        self.prompts.pop(session_id, None)
        self.closed_sessions.append(session_id)
        return {}

    async def list_relay_logins(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> list[RelayLogin]:
        res = self._core.record("auth.list_relay_logins", policy=policy)
        if res is not _UNSET:
            return res
        return list(self.relay_logins)

    async def submit_relay_login_input(
        self,
        login_id: str,
        response: str | None,
        *,
        policy: KeyPolicy | None = None,
    ) -> None:
        res = self._core.record("auth.submit_relay_login_input", login_id, response, policy=policy)
        if res is not _UNSET:
            return
        if response is None:
            raise EngineError(APIErrorCode.INVALID_INPUT, "Missing required field: response")
        self.relay_inputs.append((login_id, response))


class FakeCdm:
    """In-memory CdmOperations adapter."""

    def __init__(
        self,
        core: _FakeCore,
        *,
        devices: list[dict[str, Any]] | None = None,
        inventory: list[dict[str, Any]] | None = None,
        test_results: dict[tuple[str, str], CdmTestResult] | None = None,
        reprovision_results: dict[str, CdmReprovisionResult] | None = None,
    ) -> None:
        self._core = core
        self.devices: list[dict[str, Any]] = list(devices or [])
        self.inventory_devices: list[dict[str, Any]] | None = list(inventory) if inventory is not None else None
        self.test_results: dict[tuple[str, str], CdmTestResult] = dict(test_results or {})
        self.reprovision_results: dict[str, CdmReprovisionResult] = dict(reprovision_results or {})

    async def list_devices(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> list[dict[str, Any]]:
        res = self._core.record("cdm.list_devices", policy=policy)
        if res is not _UNSET:
            return res
        return list(self.devices)

    async def inventory(
        self,
        wvds: Path | None = None,
        prds: Path | None = None,
        *,
        policy: KeyPolicy | None = None,
    ) -> list[dict[str, Any]]:
        res = self._core.record("cdm.inventory", wvds=wvds, prds=prds, policy=policy)
        if res is not _UNSET:
            return res
        if self.inventory_devices is not None:
            return [dict(item) for item in self.inventory_devices]
        if wvds is not None and prds is not None:
            from downstream.downloader.core.cdm.inventory import scan_local_devices

            return scan_local_devices(wvds, prds)
        return [dict(item) for item in self.devices]

    async def test_device(
        self,
        kind: str,
        name: str,
        *,
        wvds: Path | None = None,
        prds: Path | None = None,
        policy: KeyPolicy | None = None,
    ) -> CdmTestResult:
        res = self._core.record("cdm.test_device", kind, name, wvds=wvds, prds=prds, policy=policy)
        if res is not _UNSET:
            return res
        return self.test_results.get((kind.lower(), name), CdmTestResult(ok=True, keys=1))

    async def reprovision_playready(
        self,
        name: str,
        *,
        wvds: Path | None = None,
        prds: Path | None = None,
        policy: KeyPolicy | None = None,
    ) -> CdmReprovisionResult:
        res = self._core.record("cdm.reprovision_playready", name, wvds=wvds, prds=prds, policy=policy)
        if res is not _UNSET:
            return res
        if name in self.reprovision_results:
            return self.reprovision_results[name]
        return CdmReprovisionResult(backup=f"{name}.backup.bak", device={"kind": "playready", "name": name})


class FakeSystem:
    """In-memory SystemOperations adapter."""

    def __init__(
        self,
        core: _FakeCore,
        *,
        paths: EnginePaths | None = None,
        config: EngineConfig | None = None,
        health: HealthInfo | None = None,
        env_checks: list[DependencyCheck] | None = None,
        status_data: dict[str, Any] | None = None,
        sessions_data: list[dict[str, Any]] | None = None,
        log_lines: list[str] | None = None,
        reload_result: ReloadResult | None = None,
    ) -> None:
        self._core = core
        self._started_at = datetime.now(UTC)
        self._proxy_refused = ""
        self._paths = paths or EnginePaths.under(Path("/fake-engine"))
        self.config_data = config or EngineConfig(dl={}, cdm={}, serve={}, services=[], remote_services=[])
        self.health_data = health or HealthInfo(
            status="ok",
            version="test",
            code_hash=None,
            draining=False,
            update_check={"update_available": False, "current_version": "test", "latest_version": None},
        )
        self.env_checks: list[DependencyCheck] = list(env_checks or [])
        self.status_data: dict[str, Any] = dict(
            status_data or {"jobs": {}, "sessions": 0, "errors": {}, "draining": False}
        )
        self.sessions_data: list[dict[str, Any]] = list(sessions_data or [])
        self.log_lines: list[str] = list(log_lines or [])
        self.reload_result: ReloadResult | None = reload_result
        self.reload_count = 0

    @property
    def started_at(self) -> datetime:
        return self._started_at

    @property
    def proxy_refused(self) -> str:
        return self._proxy_refused

    @proxy_refused.setter
    def proxy_refused(self, value: str) -> None:
        self._proxy_refused = value

    def clear_proxy_refused(self) -> None:
        self._proxy_refused = ""

    def paths(self) -> EnginePaths:
        return self._paths

    def tail(self, lines: int = 400, sep: str = "\n") -> str:
        return sep.join(self.log_lines[-lines:])

    async def health(self, *, policy: KeyPolicy | None = None) -> HealthInfo:
        res = self._core.record("system.health", policy=policy)
        if res is not _UNSET:
            return res
        return self.health_data

    async def config(self, *, policy: KeyPolicy | None = None) -> EngineConfig:
        res = self._core.record("system.config", policy=policy)
        if res is not _UNSET:
            return res
        return self.config_data

    async def env_check(self, *, policy: KeyPolicy | None = None) -> list[DependencyCheck]:
        res = self._core.record("system.env_check", policy=policy)
        if res is not _UNSET:
            return res
        return list(self.env_checks)

    async def clear_cache(self, *, policy: KeyPolicy | None = None) -> MaintenanceCleared:
        res = self._core.record("system.clear_cache", policy=policy)
        if res is not _UNSET:
            return res
        return MaintenanceCleared(cleared=True, freed_bytes=0)

    async def clear_temp(self, *, policy: KeyPolicy | None = None) -> MaintenanceCleared:
        res = self._core.record("system.clear_temp", policy=policy)
        if res is not _UNSET:
            return res
        return MaintenanceCleared(cleared=True, freed_bytes=0)

    async def status(self, *, policy: KeyPolicy | None = None) -> dict[str, Any]:
        res = self._core.record("system.status", policy=policy)
        if res is not _UNSET:
            return res
        return dict(self.status_data)

    async def sessions(self, *, policy: KeyPolicy | None = None) -> list[dict[str, Any]]:
        res = self._core.record("system.sessions", policy=policy)
        if res is not _UNSET:
            return res
        return list(self.sessions_data)

    async def logs(
        self,
        *,
        since: int = 0,
        level: str | None = None,
        logger: str | None = None,
        policy: KeyPolicy | None = None,
    ) -> LogPage:
        res = self._core.record("system.logs", since=since, level=level, logger=logger, policy=policy)
        if res is not _UNSET:
            return res
        records = [{"seq": i + 1, "msg": line} for i, line in enumerate(self.log_lines) if i + 1 > since]
        return LogPage(seq=len(self.log_lines), records=records)

    async def reload(
        self,
        *,
        config_path: Path | None = None,
        reload_services: bool = True,
        drain: bool = True,
        policy: KeyPolicy | None = None,
    ) -> ReloadResult:
        res = self._core.record(
            "system.reload",
            config_path=config_path,
            reload_services=reload_services,
            drain=drain,
            policy=policy,
        )
        if res is not _UNSET:
            return res
        self.reload_count += 1
        now = datetime.now(UTC)
        if self.reload_result is not None:
            if self.reload_result.applied:
                if reload_services:
                    self._started_at = self.reload_result.reloaded_at or now
                self._proxy_refused = ""
            return self.reload_result
        if reload_services:
            self._started_at = now
        self._proxy_refused = ""
        return ReloadResult(applied=True, reloaded_at=now, changed_services=())


class FakeEngine:
    """In-memory test adapter satisfying the :class:`Engine` Protocol."""

    def __init__(
        self,
        *,
        paths: EnginePaths | None = None,
        services: list[dict[str, Any]] | None = None,
        load_errors: list[str] | None = None,
        relay_services: list[RelayServices] | None = None,
        search_results: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
        titles: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
        tracks: dict[tuple[str, str], dict[str, Any]] | None = None,
        jobs: dict[str, dict[str, Any]] | None = None,
        profiles: dict[str, list[str]] | None = None,
        prompts: dict[str, PromptState] | None = None,
        relay_logins: list[RelayLogin] | None = None,
        cdm_devices: list[dict[str, Any]] | None = None,
        cdm_inventory: list[dict[str, Any]] | None = None,
        cdm_test_results: dict[tuple[str, str], CdmTestResult] | None = None,
        cdm_reprovision_results: dict[str, CdmReprovisionResult] | None = None,
        config: EngineConfig | None = None,
        health: HealthInfo | None = None,
        env_checks: list[DependencyCheck] | None = None,
        status_data: dict[str, Any] | None = None,
        sessions_data: list[dict[str, Any]] | None = None,
        log_lines: list[str] | None = None,
        reload_result: ReloadResult | None = None,
    ) -> None:
        self._core = _FakeCore()
        self._catalogue = FakeCatalogue(
            self._core,
            services=services,
            load_errors=load_errors,
            relay_services=relay_services,
            search_results=search_results,
            titles=titles,
            tracks=tracks,
        )
        self._jobs = FakeJobs(self._core, jobs=jobs)
        self._auth = FakeAuth(self._core, profiles=profiles, prompts=prompts, relay_logins=relay_logins)
        self._cdm = FakeCdm(
            self._core,
            devices=cdm_devices,
            inventory=cdm_inventory,
            test_results=cdm_test_results,
            reprovision_results=cdm_reprovision_results,
        )
        self._system = FakeSystem(
            self._core,
            paths=paths,
            config=config,
            health=health,
            env_checks=env_checks,
            status_data=status_data,
            sessions_data=sessions_data,
            log_lines=log_lines,
            reload_result=reload_result,
        )

    @property
    def catalogue(self) -> CatalogueOperations:
        return self._catalogue

    @property
    def jobs(self) -> JobOperations:
        return self._jobs

    @property
    def auth(self) -> AuthOperations:
        return self._auth

    @property
    def cdm(self) -> CdmOperations:
        return self._cdm

    @property
    def system(self) -> SystemOperations:
        return self._system

    @property
    def calls(self) -> list[tuple[str, tuple[Any, ...], dict[str, Any]]]:
        return self._core.calls

    def fail_next(self, name: str, error: Exception) -> None:
        """Raise *error* on the next call to *name* (e.g. 'catalogue.search', 'jobs.start')."""
        self._core.fail_next(name, error)

    def on_call(self, name: str, fn: Callable[..., Any]) -> None:
        """Register a custom handler for *name*."""
        self._core.on_call(name, fn)

    def recorded(self, name: str) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
        return self._core.recorded(name)

    def sync(self) -> SyncEngine:
        """Return a zero-thread SyncEngine executing FakeEngine coroutines via asyncio.run."""
        return SyncEngine(self, runner=lambda coro, _timeout: asyncio.run(coro))  # type: ignore[arg-type]

    async def close(self) -> None:
        return None

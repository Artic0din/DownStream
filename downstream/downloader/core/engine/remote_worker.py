"""HTTP Engine adapter and readiness probe for optional independent Downloader workers (#169)."""

from __future__ import annotations

import asyncio
import contextlib
import ntpath
import os
import posixpath
import re
import secrets
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp

from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.authentication import AuthenticationObservation
from downstream.downloader.core.engine.types import (
    AuthOperations,
    AuthSessionCreated,
    CancelAction,
    CancelOutcome,
    CatalogueOperations,
    CdmOperations,
    CdmReprovisionResult,
    CdmTestResult,
    DependencyCheck,
    Engine,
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
from downstream.downloader.core.tracks.priority import section_lists
from downstream.downloader.core.utils.redact import redact_secrets

_PATH_SPLIT_RE = re.compile(r"[\\/]+")
_RETRYABLE_STATUSES = frozenset({424, 429, 502, 503, 504})


def _status_error_code(status: int, path: str) -> APIErrorCode:
    if status == 400:
        return APIErrorCode.INVALID_INPUT
    if status == 401:
        return APIErrorCode.AUTH_FAILED
    if status == 403:
        return APIErrorCode.FORBIDDEN
    if status == 404:
        if "/download/jobs/" in path:
            return APIErrorCode.JOB_NOT_FOUND
        if "/session/" in path:
            return APIErrorCode.SESSION_NOT_FOUND
        return APIErrorCode.NOT_FOUND
    if status == 409:
        return APIErrorCode.CONFLICT
    if status == 426:
        return APIErrorCode.CLIENT_OUTDATED
    if status == 429:
        return APIErrorCode.RATE_LIMITED
    if status in (502, 503, 504):
        return APIErrorCode.SERVICE_UNAVAILABLE
    return APIErrorCode.SERVICE_ERROR


def _parse_retry_after(raw: object) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    try:
        return max(0, int(float(str(raw).strip())))
    except (TypeError, ValueError):
        return 0


def _decode_auth_observation(raw: object) -> AuthenticationObservation | None:
    if not isinstance(raw, Mapping):
        return None
    try:
        return AuthenticationObservation.from_dict(raw)
    except ValueError:
        return None


def _is_valid_abs_path(path_text: str) -> bool:
    if not path_text:
        return False
    if ".." in _PATH_SPLIT_RE.split(path_text):
        return False
    return posixpath.isabs(path_text) or ntpath.isabs(path_text)


def _local_dir_writable(path: Path) -> bool:
    if path.exists() and not path.is_dir():
        return False
    probe = path if path.is_dir() else path.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return probe.is_dir() and os.access(probe, os.W_OK | os.X_OK)


class _RemoteCatalogue:
    def __init__(self, client: RemoteWorkerEngine) -> None:
        self._client = client

    async def list_services(
        self,
        *,
        remote: str | None = None,
        policy: KeyPolicy | None = None,
    ) -> ServiceCatalogue:
        params = {"remote": remote} if remote else None
        data = await self._client._request_json("GET", "/api/services", params=params)
        services = data.get("services")
        errors = data.get("load_errors")
        return ServiceCatalogue(
            services=list(services) if isinstance(services, list) else [],
            load_errors=[str(e) for e in errors] if isinstance(errors, list) else [],
        )

    async def list_relay_services(
        self,
        *,
        force_refresh: bool = False,
        policy: KeyPolicy | None = None,
    ) -> list[RelayServices]:
        return []

    async def search(
        self,
        service: str,
        query: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> SearchResult:
        body: dict[str, Any] = dict(options or {})
        body["service"] = service
        body["query"] = query
        if remote is not None and "remote" not in body:
            body["remote"] = remote
        data = await self._client._request_json("POST", "/api/search", json_body=body)
        results = list(data.get("results") or [])
        count = int(data.get("count", len(results)))
        cache = data.get("cache") if isinstance(data.get("cache"), dict) else None
        return SearchResult(results=results, count=count, cache=cache)

    async def list_titles(
        self,
        service: str,
        title_id: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> TitlesResult:
        body: dict[str, Any] = dict(options or {})
        body["service"] = service
        body["title_id"] = title_id
        if remote is not None and "remote" not in body:
            body["remote"] = remote
        data = await self._client._request_json("POST", "/api/list-titles", json_body=body)
        titles = list(data.get("titles") or [])
        cache = data.get("cache") if isinstance(data.get("cache"), dict) else None
        return TitlesResult(titles=titles, cache=cache)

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
        body: dict[str, Any] = dict(options or {})
        body["service"] = service
        body["title_id"] = title_id
        if wanted is not None:
            body["wanted"] = wanted if isinstance(wanted, str) else list(wanted)
        if remote is not None and "remote" not in body:
            body["remote"] = remote
        data = await self._client._request_json("POST", "/api/list-tracks", json_body=body)
        return TrackList(raw=data)

    async def refresh_services(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> RefreshResult:
        data = await self._client._request_json("POST", "/api/maintenance/refresh-services")
        return RefreshResult(
            refreshed=bool(data.get("refreshed")),
            repos=list(data.get("repos") or []),
        )


class _RemoteJobs:
    def __init__(self, client: RemoteWorkerEngine) -> None:
        self._client = client

    async def start(
        self,
        service: str,
        title_id: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> JobStarted:
        body: dict[str, Any] = dict(options or {})
        body["service"] = service
        body["title_id"] = title_id
        if remote is not None and "remote" not in body:
            body["remote"] = remote
        data = await self._client._request_json("POST", "/api/download", json_body=body)
        return JobStarted(
            job_id=str(data.get("job_id") or ""),
            status=str(data.get("status") or ""),
            created_time=str(data.get("created_time") or ""),
        )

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
        params: dict[str, str] = {"sort_by": sort_by, "sort_order": sort_order}
        if status:
            params["status"] = status
        if service:
            params["service"] = service
        if full:
            params["full"] = "true"
        data = await self._client._request_json("GET", "/api/download/jobs", params=params)
        jobs = data.get("jobs")
        return list(jobs) if isinstance(jobs, list) else []

    async def get(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]:
        return await self._client._request_json("GET", f"/api/download/jobs/{quote(job_id, safe='')}")

    async def cancel(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> CancelOutcome:
        status_code, _ = await self._client._request_raw("DELETE", f"/api/download/jobs/{quote(job_id, safe='')}")
        action: CancelAction = "removed" if status_code == 204 else "cancelled"
        return CancelOutcome(job_id=job_id, action=action)

    async def submit_input(
        self,
        job_id: str,
        response: str | None,
        *,
        policy: KeyPolicy | None = None,
    ) -> None:
        await self._client._request_json(
            "POST",
            f"/api/download/jobs/{quote(job_id, safe='')}/input",
            json_body={"response": response},
        )

    async def clear_finished(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> int:
        data = await self._client._request_json("POST", "/api/download/jobs/clear-finished")
        return int(data.get("removed") or 0)

    async def retry(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> JobStarted:
        data = await self._client._request_json(
            "POST",
            f"/api/download/jobs/{quote(job_id, safe='')}/retry",
            json_body={},
        )
        return JobStarted(
            job_id=str(data.get("job_id") or ""),
            status=str(data.get("status") or ""),
            created_time=str(data.get("created_time") or ""),
        )

    async def prioritize(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]:
        return await self._client._request_json(
            "POST",
            f"/api/download/jobs/{quote(job_id, safe='')}/priority",
            json_body={},
        )

    async def get_speed_limits(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, float | None]:
        data = await self._client._request_json("GET", "/api/speed-limit")
        return {
            "global_speed_limit": data.get("global_speed_limit"),
            "job_speed_limit": data.get("job_speed_limit"),
        }

    async def set_speed_limit(
        self,
        data: Mapping[str, Any],
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, float | None]:
        reply = await self._client._request_json("POST", "/api/speed-limit", json_body=dict(data))
        return {
            "global_speed_limit": reply.get("global_speed_limit"),
            "job_speed_limit": reply.get("job_speed_limit"),
        }

    async def set_job_speed_limit(
        self,
        job_id: str,
        data: Mapping[str, Any],
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]:
        return await self._client._request_json(
            "POST",
            f"/api/download/jobs/{quote(job_id, safe='')}/speed-limit",
            json_body=dict(data),
        )

    async def list_history(
        self,
        *,
        limit: Any = None,
        service: str | None = None,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]:
        params: dict[str, str] = {}
        if limit is not None:
            params["limit"] = str(limit)
        if service:
            params["service"] = service
        return await self._client._request_json("GET", "/api/history", params=params or None)

    async def delete_history(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> None:
        await self._client._request_raw("DELETE", f"/api/history/{quote(job_id, safe='')}")


class _RemoteAuth:
    def __init__(self, client: RemoteWorkerEngine) -> None:
        self._client = client

    async def list_profiles(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, list[str]]:
        data = await self._client._request_json("GET", "/api/profiles")
        profiles = data.get("profiles")
        return dict(profiles) if isinstance(profiles, Mapping) else {}

    async def create_session(
        self,
        service: str,
        *,
        title_id: str | None = None,
        auth_only: bool = False,
        options: Mapping[str, Any] | None = None,
        policy: KeyPolicy | None = None,
    ) -> AuthSessionCreated:
        body: dict[str, Any] = dict(options or {})
        body["service"] = service
        if title_id is not None:
            body["title_id"] = title_id
        if auth_only:
            body["auth_only"] = True
        data = await self._client._request_json("POST", "/api/session/create", json_body=body)
        raw_status = str(data.get("status") or AuthStatus.AUTHENTICATING.value)
        return AuthSessionCreated(
            session_id=str(data.get("session_id") or ""),
            service=str(data.get("service") or service),
            status=AuthStatus(raw_status),
            payload=data,
        )

    async def get_prompt(
        self,
        session_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> PromptState:
        data = await self._client._request_json("GET", f"/api/session/{quote(session_id, safe='')}/prompt")
        return PromptState(
            status=AuthStatus(str(data.get("status") or AuthStatus.AUTHENTICATING.value)),
            prompt=data.get("prompt"),
            ask_id=data.get("ask_id"),
            qr=data.get("qr"),
            approval=data.get("approval") if isinstance(data.get("approval"), dict) else None,
            cdm_call=data.get("cdm_call") if isinstance(data.get("cdm_call"), dict) else None,
            error=data.get("error"),
            authentication=_decode_auth_observation(data.get("authentication")),
        )

    async def submit_prompt(
        self,
        session_id: str,
        response: str | None,
        *,
        ask_id: Any = None,
        policy: KeyPolicy | None = None,
    ) -> None:
        body: dict[str, Any] = {"response": response}
        if ask_id is not None:
            body["ask_id"] = ask_id
        await self._client._request_json("POST", f"/api/session/{quote(session_id, safe='')}/prompt", json_body=body)

    async def close_session(
        self,
        session_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, str]:
        data = await self._client._request_json("DELETE", f"/api/session/{quote(session_id, safe='')}")
        cache = data.get("cache")
        if isinstance(cache, Mapping):
            return {str(k): str(v) for k, v in cache.items()}
        return {}

    async def list_relay_logins(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> list[RelayLogin]:
        data = await self._client._request_json("GET", "/api/remote/logins")
        items = data.get("logins")
        if not isinstance(items, list):
            return []
        return [
            RelayLogin(
                id=str(item.get("id") or ""),
                remote=str(item.get("remote") or ""),
                service=str(item.get("service") or ""),
                title_id=item.get("title_id"),
                prompt=item.get("prompt"),
                notice=item.get("notice"),
                qr=item.get("qr"),
                approval=item.get("approval") if isinstance(item.get("approval"), dict) else None,
                authentication=_decode_auth_observation(item.get("authentication")),
            )
            for item in items
            if isinstance(item, Mapping)
        ]

    async def submit_relay_login_input(
        self,
        login_id: str,
        response: str | None,
        *,
        policy: KeyPolicy | None = None,
    ) -> None:
        await self._client._request_json(
            "POST",
            f"/api/remote/logins/{quote(login_id, safe='')}/input",
            json_body={"response": response},
        )


class _RemoteCdm:
    def __init__(self, client: RemoteWorkerEngine) -> None:
        self._client = client

    async def list_devices(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> list[dict[str, Any]]:
        data = await self._client._request_json("GET", "/api/cdm/devices")
        devices = data.get("devices")
        return list(devices) if isinstance(devices, list) else []

    async def inventory(
        self,
        wvds: Path | None = None,
        prds: Path | None = None,
        *,
        policy: KeyPolicy | None = None,
    ) -> list[dict[str, Any]]:
        return await self.list_devices(policy=policy)

    async def test_device(
        self,
        kind: str,
        name: str,
        *,
        wvds: Path | None = None,
        prds: Path | None = None,
        policy: KeyPolicy | None = None,
    ) -> CdmTestResult:
        data = await self._client._request_json(
            "POST",
            "/api/cdm/devices/test",
            json_body={"kind": kind, "name": name},
        )
        return CdmTestResult(
            ok=bool(data.get("ok")),
            revoked=bool(data.get("revoked", False)),
            error=data.get("error"),
            keys=data.get("keys"),
        )

    async def reprovision_playready(
        self,
        name: str,
        *,
        wvds: Path | None = None,
        prds: Path | None = None,
        policy: KeyPolicy | None = None,
    ) -> CdmReprovisionResult:
        data = await self._client._request_json(
            "POST",
            "/api/cdm/devices/reprovision",
            json_body={"name": name},
        )
        return CdmReprovisionResult(
            backup=str(data.get("backup") or ""),
            device=dict(data.get("device") or {}),
        )


class _RemoteSystem:
    def __init__(self, client: RemoteWorkerEngine) -> None:
        self._client = client
        self._started_at = datetime.now(UTC)

    @property
    def started_at(self) -> datetime:
        return self._started_at

    @property
    def proxy_refused(self) -> str:
        return ""

    def clear_proxy_refused(self) -> None:
        return None

    def paths(self) -> EnginePaths:
        return EnginePaths.under(Path("."))

    def tail(self, lines: int = 400, sep: str = "\n") -> str:
        return ""

    async def health(self, *, policy: KeyPolicy | None = None) -> HealthInfo:
        data = await self._client._request_json("GET", "/api/health")
        return HealthInfo(
            status=str(data.get("status") or "ok"),
            version=str(data.get("version") or ""),
            code_hash=data.get("code_hash"),
            draining=bool(data.get("draining", False)),
            update_check=dict(data.get("update_check") or {}),
        )

    async def config(self, *, policy: KeyPolicy | None = None) -> EngineConfig:
        data = await self._client._request_json("GET", "/api/config")
        raw = data.get("config")
        cfg = raw if isinstance(raw, Mapping) else {}
        return EngineConfig(
            dl=dict(cfg.get("dl") or {}),
            cdm=dict(cfg.get("cdm") or {}),
            serve=dict(cfg.get("serve") or {}),
            services=list(cfg.get("services") or []),
            remote_services=list(cfg.get("remote_services") or []),
            directories=dict(cfg["directories"]) if isinstance(cfg.get("directories"), Mapping) else None,
            video=section_lists(cfg.get("video"), "video"),
            audio=section_lists(cfg.get("audio"), "audio"),
        )

    async def env_check(self, *, policy: KeyPolicy | None = None) -> list[DependencyCheck]:
        data = await self._client._request_json("GET", "/api/env/check")
        checks = data.get("checks")
        if not isinstance(checks, list):
            return []
        return [
            DependencyCheck(
                name=str(item.get("name") or ""),
                installed=bool(item.get("installed")),
                version=item.get("version"),
                required=bool(item.get("required")),
            )
            for item in checks
            if isinstance(item, Mapping)
        ]

    async def clear_cache(self, *, policy: KeyPolicy | None = None) -> MaintenanceCleared:
        data = await self._client._request_json("POST", "/api/maintenance/clear-cache")
        return MaintenanceCleared(cleared=bool(data.get("cleared")), freed_bytes=int(data.get("freed_bytes") or 0))

    async def clear_temp(self, *, policy: KeyPolicy | None = None) -> MaintenanceCleared:
        data = await self._client._request_json("POST", "/api/maintenance/clear-temp")
        return MaintenanceCleared(cleared=bool(data.get("cleared")), freed_bytes=int(data.get("freed_bytes") or 0))

    async def status(self, *, policy: KeyPolicy | None = None) -> dict[str, Any]:
        return (await self.health(policy=policy)).to_dict()

    async def sessions(self, *, policy: KeyPolicy | None = None) -> list[dict[str, Any]]:
        return []

    async def logs(
        self,
        *,
        since: int = 0,
        level: str | None = None,
        logger: str | None = None,
        policy: KeyPolicy | None = None,
    ) -> LogPage:
        params: dict[str, str] = {"since": str(since)}
        if level:
            params["level"] = level
        if logger:
            params["logger"] = logger
        try:
            data = await self._client._request_json("GET", "/api/dashboard/logs", params=params)
        except EngineError as exc:
            if exc.code in (APIErrorCode.NOT_FOUND, APIErrorCode.FORBIDDEN):
                return LogPage(seq=since, records=[])
            raise
        records = data.get("records")
        seq = data.get("seq")
        return LogPage(
            seq=int(seq) if isinstance(seq, int) else since,
            records=list(records) if isinstance(records, list) else [],
        )

    async def reload(
        self,
        *,
        config_path: Path | None = None,
        reload_services: bool = True,
        drain: bool = True,
        policy: KeyPolicy | None = None,
    ) -> ReloadResult:
        msg = "Remote worker config reload is unsupported"
        if drain or reload_services:
            raise EngineError(APIErrorCode.INVALID_INPUT, msg)
        return ReloadResult(applied=False, error=msg)


class RemoteWorkerEngine:
    """Async Engine adapter talking to an independent Downloader HTTP server over REST."""

    def __init__(
        self,
        url: str,
        *,
        api_key: str = "",
        timeout: float = 30.0,
        name: str = "",
    ) -> None:
        self.url = url.strip().rstrip("/")
        self.api_key = api_key
        self.timeout = float(timeout)
        self.name = name
        self._sessions_lock = threading.Lock()
        self._sessions: dict[asyncio.AbstractEventLoop, aiohttp.ClientSession] = {}
        self._session: aiohttp.ClientSession | None = None
        self._session_loop: asyncio.AbstractEventLoop | None = None
        self._catalogue = _RemoteCatalogue(self)
        self._jobs = _RemoteJobs(self)
        self._auth = _RemoteAuth(self)
        self._cdm = _RemoteCdm(self)
        self._system = _RemoteSystem(self)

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

    def _ensure_session(self) -> aiohttp.ClientSession:
        loop = asyncio.get_running_loop()
        stale: list[aiohttp.ClientSession] = []
        with self._sessions_lock:
            for existing_loop in list(self._sessions):
                existing = self._sessions[existing_loop]
                if existing.closed or existing_loop.is_closed():
                    self._sessions.pop(existing_loop, None)
                    if not existing.closed:
                        stale.append(existing)
            session = self._sessions.get(loop)
            if session is None or session.closed:
                headers = {"X-Secret-Key": self.api_key} if self.api_key else {}
                session = aiohttp.ClientSession(
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=self.timeout),
                )
                self._sessions[loop] = session
            self._session = session
            self._session_loop = loop
        for old_session in stale:
            connector = getattr(old_session, "_connector", None)
            if connector is not None and not connector.closed:
                connector._close(abort_ssl=True)
            old_session._connector = None
        return session

    async def _request_raw(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> tuple[int, Any]:
        session = self._ensure_session()
        target = f"{self.url}{path}"
        req_timeout = aiohttp.ClientTimeout(total=timeout if timeout is not None else self.timeout)
        try:
            async with session.request(
                method,
                target,
                params=params,
                json=json_body,
                allow_redirects=False,
                timeout=req_timeout,
            ) as resp:
                if 300 <= resp.status < 400:
                    raise EngineError(
                        APIErrorCode.NETWORK_ERROR,
                        f"Unexpected HTTP redirect ({resp.status}) from worker",
                        http_status=resp.status,
                        retryable=False,
                    )
                text = await resp.text()
                payload: Any = None
                if text.strip():
                    try:
                        payload = await resp.json(content_type=None)
                    except ValueError:
                        payload = None
                if resp.status >= 400:
                    self._raise_http_error(resp.status, resp.headers, path, payload, text)
                return resp.status, payload
        except EngineError:
            raise
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            label = redact_secrets(str(exc)) or type(exc).__name__
            raise EngineError(
                APIErrorCode.NETWORK_ERROR,
                f"Worker request failed: {label}",
                http_status=0,
                retryable=True,
            ) from exc

    def _raise_http_error(
        self,
        status: int,
        headers: Mapping[str, str],
        path: str,
        payload: Any,
        raw_text: str,
    ) -> None:
        code = _status_error_code(status, path)
        message = ""
        details: dict[str, Any] = {}
        retry_after = _parse_retry_after(headers.get("Retry-After"))
        retryable = status in _RETRYABLE_STATUSES
        if isinstance(payload, Mapping):
            raw_code = payload.get("error_code") or (
                payload["error"].get("code") if isinstance(payload.get("error"), Mapping) else None
            )
            if isinstance(raw_code, str):
                try:
                    code = APIErrorCode(raw_code)
                except ValueError:
                    pass
            msg_val = payload.get("message") or (
                payload["error"].get("message") if isinstance(payload.get("error"), Mapping) else None
            )
            if isinstance(msg_val, str):
                message = msg_val
            if isinstance(payload.get("details"), Mapping):
                details = dict(payload["details"])
            if "retryable" in payload:
                retryable = bool(payload["retryable"])
            if not retry_after:
                retry_after = _parse_retry_after(payload.get("retry_after") or details.get("retry_after"))
        if not message:
            message = raw_text.strip()[:300] or f"Worker returned HTTP {status}"
        message = redact_secrets(message) or f"Worker returned HTTP {status}"
        raise EngineError(
            code,
            message,
            details=details,
            retryable=retryable,
            http_status=status,
            retry_after=retry_after,
        )

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        status_code, payload = await self._request_raw(
            method,
            path,
            params=params,
            json_body=json_body,
            timeout=timeout,
        )
        if payload is None and status_code == 204:
            return {}
        if not isinstance(payload, dict):
            raise EngineError(
                APIErrorCode.SERVICE_ERROR,
                f"Worker returned non-JSON response on {path}",
                http_status=status_code,
            )
        return payload

    async def verify_storage_marker(self, downloads: str, marker: str, nonce: str) -> bool:
        """Whether the worker reads ``nonce`` from ``<downloads>/.downstream-staging/<marker>``."""
        data = await self._request_json(
            "POST",
            "/api/storage/marker",
            json_body={"downloads": downloads, "marker": marker, "nonce": nonce},
        )
        return data.get("verified") is True

    async def close(self) -> None:
        running: asyncio.AbstractEventLoop | None
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        with self._sessions_lock:
            sessions = list(self._sessions.items())
            self._sessions.clear()
            self._session = None
            self._session_loop = None
        for loop, session in sessions:
            if session.closed:
                continue
            if loop is running:
                await session.close()
            elif not loop.is_closed() and loop.is_running():
                fut = asyncio.run_coroutine_threadsafe(session.close(), loop)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.wrap_future(fut), timeout=2.0)
            elif not loop.is_closed():
                # Avoid scheduling aiohttp's _wait_for_close coroutine on a paused external loop.
                connector = getattr(session, "_connector", None)
                if connector is not None and not connector.closed:
                    connector._close(abort_ssl=True)
                session._connector = None
            else:
                with contextlib.suppress(Exception):
                    await session.close()


@dataclass(frozen=True)
class WorkerProbeResult:
    """Structured health, capability, CDM, and shared-mapping readiness report for a worker."""

    ok: bool
    health_ok: bool
    capabilities_ok: bool
    cdm_ok: bool
    mapping_ok: bool
    version: str = ""
    code_hash: str | None = None
    draining: bool = False
    services: tuple[str, ...] = ()
    cdm_devices: int = 0
    worker_downloads: str = ""
    # verified, mismatch, unsupported (worker predates the marker check), failed, or skipped
    storage_identity: str = "skipped"
    errors: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "health_ok": self.health_ok,
            "capabilities_ok": self.capabilities_ok,
            "cdm_ok": self.cdm_ok,
            "mapping_ok": self.mapping_ok,
            "version": self.version,
            "code_hash": self.code_hash,
            "draining": self.draining,
            "services": list(self.services),
            "cdm_devices": self.cdm_devices,
            "worker_downloads": self.worker_downloads,
            "storage_identity": self.storage_identity,
            "errors": list(self.errors),
        }


async def probe_worker(
    engine: Engine,
    *,
    service: str | None = None,
    require_cdm: bool = False,
    local_downloads: Path | None = None,
    worker_downloads: str = "",
) -> WorkerProbeResult:
    """Verify worker health, service/CDM capabilities, and downloads path mapping."""
    errors: list[str] = []
    health_ok = False
    version = ""
    code_hash: str | None = None
    draining = False

    try:
        health = await engine.system.health()
        version = health.version
        code_hash = health.code_hash
        draining = health.draining
        if health.status != "ok":
            errors.append(f"Worker reported unhealthy status {health.status!r}")
        elif health.draining:
            errors.append("Worker is draining")
        else:
            health_ok = True
    except EngineError as exc:
        errors.append(f"Health check failed: {exc.message or exc.code.value}")

    capabilities_ok = False
    services: tuple[str, ...] = ()
    try:
        catalogue = await engine.catalogue.list_services()
        tags = [str(s.get("tag") or "").strip() for s in catalogue.services if isinstance(s, Mapping)]
        services = tuple(t for t in tags if t)
        if service:
            wanted_tag = service.strip().upper()
            if wanted_tag not in {t.upper() for t in services}:
                errors.append(f"Worker does not expose service {service}")
            else:
                capabilities_ok = True
        elif not services:
            errors.append("Worker exposes no services")
        else:
            capabilities_ok = True
    except EngineError as exc:
        errors.append(f"Service catalogue check failed: {exc.message or exc.code.value}")

    cdm_ok = not require_cdm
    cdm_devices = 0
    try:
        devices = await engine.cdm.list_devices()
        cdm_devices = len(devices)
        if require_cdm and cdm_devices == 0:
            errors.append("Worker has no CDM devices configured")
            cdm_ok = False
        else:
            cdm_ok = True
    except EngineError as exc:
        if require_cdm:
            errors.append(f"CDM capability check failed: {exc.message or exc.code.value}")
            cdm_ok = False
        elif exc.code != APIErrorCode.FORBIDDEN:
            errors.append(f"CDM capability check failed: {exc.message or exc.code.value}")

    reported_downloads = ""
    config_ok = bool(worker_downloads.strip())
    try:
        cfg = await engine.system.config()
        if isinstance(cfg.directories, Mapping) and cfg.directories.get("downloads"):
            reported_downloads = str(cfg.directories["downloads"]).strip()
        config_ok = True
    except EngineError as exc:
        if not worker_downloads.strip():
            errors.append(f"Worker config check failed: {exc.message or exc.code.value}")

    resolved_worker_dl = worker_downloads.strip() or reported_downloads
    mapping_ok = True
    if worker_downloads.strip() and not _is_valid_abs_path(worker_downloads.strip()):
        mapping_ok = False
        errors.append("Worker downloads path must be an absolute path without '..'")
    if local_downloads is not None and not _local_dir_writable(local_downloads):
        mapping_ok = False
        errors.append(f"Local downloads path is not writable: {local_downloads}")
    if not config_ok and not worker_downloads.strip():
        mapping_ok = False

    storage_identity = "skipped"
    if mapping_ok and local_downloads is not None and isinstance(engine, RemoteWorkerEngine):
        # Jobs on a worker without a downloads mapping send DownStream's own path (sync.seen_by_worker), so check that.
        job_downloads = worker_downloads.strip() or str(local_downloads)
        storage_identity = await _check_storage_identity(engine, local_downloads, job_downloads, errors)
        if storage_identity in ("mismatch", "failed"):
            mapping_ok = False

    return WorkerProbeResult(
        ok=health_ok and capabilities_ok and cdm_ok and mapping_ok and config_ok,
        health_ok=health_ok,
        capabilities_ok=capabilities_ok,
        cdm_ok=cdm_ok,
        mapping_ok=mapping_ok,
        version=version,
        code_hash=code_hash,
        draining=draining,
        services=services,
        cdm_devices=cdm_devices,
        worker_downloads=resolved_worker_dl,
        storage_identity=storage_identity,
        errors=tuple(errors),
    )


async def _check_storage_identity(
    engine: RemoteWorkerEngine, local_downloads: Path, worker_downloads: str, errors: list[str]
) -> str:
    """Write a one-time nonce file into local staging and ask the worker to read it back from its downloads path."""
    marker = f".storage-probe-{secrets.token_hex(16)}"
    nonce = secrets.token_hex(32)
    marker_path = local_downloads / ".downstream-staging" / marker
    try:
        try:
            await asyncio.to_thread(marker_path.parent.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(marker_path.write_text, nonce, encoding="ascii")
        except OSError as exc:
            errors.append(f"Could not write storage marker under {local_downloads}: {exc.strerror or exc}")
            return "failed"
        try:
            verified = await engine.verify_storage_marker(worker_downloads, marker, nonce)
        except EngineError as exc:
            if exc.http_status in (404, 405):
                return "unsupported"
            errors.append(f"Shared storage check failed: {exc.message or exc.code.value}")
            return "failed"
    finally:
        with contextlib.suppress(OSError):
            await asyncio.to_thread(marker_path.unlink)
    if not verified:
        errors.append(
            f"Worker cannot see DownStream's downloads at {worker_downloads}: they are not the same shared storage"
        )
        return "mismatch"
    return "verified"

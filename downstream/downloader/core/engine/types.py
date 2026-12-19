"""Typed domain records and Protocols defining the Engine interface.

All callers—external HTTP adapters (`core/api/`), async web routes (`downstream/web/web.py`),
synchronous scheduler threads (`SyncEngine`), and tests (`FakeEngine`)—cross this single seam.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.authentication import (
    AuthenticationFailure,
    AuthenticationObservation,
    AuthenticationState,
)
from downstream.downloader.core.remote_protocol import APIErrorCode, AuthStatus

CdmKind = Literal["widevine", "playready"]
SortBy = Literal["created_time", "started_time", "completed_time", "progress", "status", "service"]
SortOrder = Literal["asc", "desc"]
CancelAction = Literal["cancelled", "removed"]


@dataclass(frozen=True)
class EnginePaths:
    """Resolved on-disk directories owned by the Engine."""

    config: Path
    cookies: Path
    cache: Path
    temp: Path
    downloads: Path
    wvds: Path
    prds: Path

    @classmethod
    def under(cls, root: Path) -> EnginePaths:
        """Build an EnginePaths layout rooted at *root* (handy for FakeEngine and temp tests)."""
        return cls(
            config=root / "downstream.yaml",
            cookies=root / "cookies",
            cache=root / "cache",
            temp=root / "temp",
            downloads=root / "downloads",
            wvds=root / "wvds",
            prds=root / "prds",
        )

    def as_dict(self) -> dict[str, Path]:
        return {
            "config": self.config,
            "cookies": self.cookies,
            "cache": self.cache,
            "temp": self.temp,
            "downloads": self.downloads,
            "wvds": self.wvds,
            "prds": self.prds,
        }


@dataclass(frozen=True)
class ServiceCatalogue:
    """Available Services visible to a caller, plus admin-only import load errors."""

    services: list[dict[str, Any]]
    load_errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"services": self.services, "load_errors": self.load_errors}


@dataclass(frozen=True)
class RelayServices:
    """Services advertised by one configured Relay peer."""

    name: str
    services: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "services": self.services}


@dataclass(frozen=True)
class SearchResult:
    """Catalogue search hits from a local Service or Relay."""

    results: list[dict[str, Any]]
    count: int
    cache: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"results": self.results, "count": self.count}
        if self.cache:
            payload["cache"] = self.cache
        return payload


@dataclass(frozen=True)
class TitlesResult:
    """Titles listed for one Service title identifier."""

    titles: list[dict[str, Any]]
    cache: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"titles": self.titles}
        if self.cache:
            payload["cache"] = self.cache
        return payload


@dataclass(frozen=True)
class TrackList:
    """Serialized tracks/chapters payload for one title or multiple episodes."""

    raw: dict[str, Any]

    @property
    def episodes(self) -> list[dict[str, Any]]:
        if "episodes" in self.raw and isinstance(self.raw["episodes"], list):
            return list(self.raw["episodes"])
        return [self.raw]

    def to_dict(self) -> dict[str, Any]:
        return dict(self.raw)


@dataclass(frozen=True)
class JobStarted:
    """Admission acknowledgement for a newly enqueued download Job."""

    job_id: str
    status: str
    created_time: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "created_time": self.created_time,
        }


@dataclass(frozen=True)
class CancelOutcome:
    """Result of cancelling an active Job or removing a terminal Job."""

    job_id: str
    action: CancelAction


@dataclass(frozen=True)
class AuthSessionCreated:
    """Creation receipt for a remote or interactive authentication session."""

    session_id: str
    service: str
    status: AuthStatus
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        if self.payload:
            return dict(self.payload)
        return {
            "session_id": self.session_id,
            "service": self.service,
            "status": self.status.value,
        }


@dataclass(frozen=True)
class PromptState:
    """Current authentication/prompt snapshot for an active session."""

    status: AuthStatus
    prompt: str | None = None
    ask_id: str | None = None
    qr: str | None = None
    approval: dict[str, str] | None = None
    cdm_call: dict[str, Any] | None = None
    error: str | None = None
    authentication: AuthenticationObservation | None = None

    @property
    def approval_message(self) -> str | None:
        return self.approval.get("message") if isinstance(self.approval, dict) else None

    def to_dict(self) -> dict[str, Any]:
        reply: dict[str, Any] = {"status": self.status.value}
        if self.prompt is not None:
            reply["prompt"] = self.prompt
        if self.ask_id is not None:
            reply["ask_id"] = self.ask_id
        if self.qr is not None:
            reply["qr"] = self.qr
        if self.approval is not None:
            reply["approval"] = dict(self.approval)
        if self.cdm_call is not None:
            reply["cdm_call"] = self.cdm_call
        if self.error is not None:
            reply["error"] = self.error
        if self.authentication is not None:
            reply["authentication"] = self.authentication.to_dict()
        return reply


@dataclass(frozen=True)
class RelayLogin:
    """An in-flight Relay authentication waiting on user input or device approval."""

    id: str
    remote: str
    service: str
    title_id: str | None = None
    prompt: str | None = None
    notice: str | None = None
    qr: str | None = None
    approval: dict[str, str] | None = None
    authentication: AuthenticationObservation | None = None

    @property
    def approval_message(self) -> str | None:
        return self.approval.get("message") if isinstance(self.approval, dict) else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "remote": self.remote,
            "service": self.service,
            "title_id": self.title_id,
            "prompt": self.prompt,
            "notice": self.notice,
            "qr": self.qr,
            "approval": dict(self.approval) if self.approval is not None else None,
            "authentication": self.authentication.to_dict() if self.authentication is not None else None,
        }


@dataclass(frozen=True)
class CdmTestResult:
    """Result of probing a Widevine or PlayReady CDM device against its vendor test server."""

    ok: bool
    revoked: bool = False
    error: str | None = None
    keys: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": self.ok}
        if self.revoked:
            out["revoked"] = True
        if self.error is not None:
            out["error"] = self.error
        if self.keys is not None:
            out["keys"] = self.keys
        return out


@dataclass(frozen=True)
class CdmReprovisionResult:
    """Result of reprovisioning a PlayReady device from its group key."""

    backup: str
    device: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"backup": self.backup, "device": self.device}


@dataclass(frozen=True)
class DependencyCheck:
    """Availability of one external binary dependency (ffmpeg, shaka-packager, etc.)."""

    name: str
    installed: bool
    version: str | None
    required: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "installed": self.installed,
            "version": self.version,
            "required": self.required,
        }


@dataclass(frozen=True)
class MaintenanceCleared:
    """Result of clearing the Engine cache or temp directory."""

    cleared: bool
    freed_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {"cleared": self.cleared, "freed_bytes": self.freed_bytes}


@dataclass(frozen=True)
class RefreshResult:
    """Result of refreshing configured git Service repositories."""

    refreshed: bool
    repos: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {"refreshed": self.refreshed, "repos": self.repos}


@dataclass(frozen=True)
class HealthInfo:
    """Engine health snapshot, version metadata, drain state, and release check."""

    status: str = "ok"
    version: str = "6.0.0"
    code_hash: str | None = None
    draining: bool = False
    update_check: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "version": self.version,
            "code_hash": self.code_hash,
            "draining": self.draining,
            "update_check": self.update_check,
        }


@dataclass(frozen=True)
class EngineConfig:
    """Redacted effective Engine configuration."""

    dl: dict[str, Any] = field(default_factory=dict)
    cdm: dict[str, Any] = field(default_factory=dict)
    serve: dict[str, Any] = field(default_factory=dict)
    services: list[str] = field(default_factory=list)
    remote_services: list[str] = field(default_factory=list)
    directories: dict[str, str] | None = None
    video: dict[str, Any] = field(default_factory=dict)
    audio: dict[str, Any] = field(default_factory=dict)

    def to_dict(self, *, include_cdm: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "dl": self.dl,
            "video": self.video,
            "audio": self.audio,
            "serve": self.serve,
            "services": self.services,
            "remote_services": self.remote_services,
        }
        if include_cdm and self.cdm:
            payload["cdm"] = self.cdm
        if self.directories is not None:
            payload["directories"] = self.directories
        return payload


@dataclass(frozen=True)
class LogPage:
    """Cursor-paginated Engine log records from the in-process ring buffer."""

    seq: int
    records: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {"seq": self.seq, "records": self.records}


@dataclass(frozen=True)
class ReloadResult:
    """Structured outcome of an atomic Engine configuration (and optional Service) reload."""

    applied: bool = True
    reloaded_at: datetime | None = None
    changed_services: tuple[str, ...] = ()
    restart_required: tuple[str, ...] = ()
    error: str | None = None
    keys_added: tuple[str, ...] = ()
    keys_removed: tuple[str, ...] = ()
    devices_added: tuple[str, ...] = ()
    devices_removed: tuple[str, ...] = ()

    @property
    def needs_restart(self) -> bool:
        return bool(self.restart_required)


# ---- Five cohesive domain sub-interface Protocols + single Engine seam ----


class CatalogueOperations(Protocol):
    async def list_services(
        self,
        *,
        remote: str | None = None,
        policy: KeyPolicy | None = None,
    ) -> ServiceCatalogue: ...

    async def list_relay_services(
        self,
        *,
        force_refresh: bool = False,
        policy: KeyPolicy | None = None,
    ) -> list[RelayServices]: ...

    async def search(
        self,
        service: str,
        query: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> SearchResult: ...

    async def list_titles(
        self,
        service: str,
        title_id: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> TitlesResult: ...

    async def list_tracks(
        self,
        service: str,
        title_id: str,
        *,
        wanted: Sequence[str] | str | None = None,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> TrackList: ...

    async def refresh_services(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> RefreshResult: ...


class JobOperations(Protocol):
    async def start(
        self,
        service: str,
        title_id: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> JobStarted: ...

    async def list(
        self,
        *,
        status: str | None = None,
        service: str | None = None,
        sort_by: str = "created_time",
        sort_order: str = "desc",
        full: bool = False,
        policy: KeyPolicy | None = None,
    ) -> list[dict[str, Any]]: ...

    async def get(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]: ...

    async def cancel(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> CancelOutcome: ...

    async def submit_input(
        self,
        job_id: str,
        response: str | None,
        *,
        policy: KeyPolicy | None = None,
    ) -> None: ...

    async def clear_finished(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> int: ...

    async def retry(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> JobStarted: ...

    async def prioritize(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]: ...

    async def get_speed_limits(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, float | None]: ...

    async def set_speed_limit(
        self,
        data: Mapping[str, Any],
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, float | None]: ...

    async def set_job_speed_limit(
        self,
        job_id: str,
        data: Mapping[str, Any],
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]: ...

    async def list_history(
        self,
        *,
        limit: Any = None,
        service: str | None = None,
        policy: KeyPolicy | None = None,
    ) -> dict[str, Any]: ...

    async def delete_history(
        self,
        job_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> None: ...


class AuthOperations(Protocol):
    async def list_profiles(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, list[str]]: ...

    async def create_session(
        self,
        service: str,
        *,
        title_id: str | None = None,
        auth_only: bool = False,
        options: Mapping[str, Any] | None = None,
        policy: KeyPolicy | None = None,
    ) -> AuthSessionCreated: ...

    async def get_prompt(
        self,
        session_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> PromptState: ...

    async def submit_prompt(
        self,
        session_id: str,
        response: str | None,
        *,
        ask_id: Any = None,
        policy: KeyPolicy | None = None,
    ) -> None: ...

    async def close_session(
        self,
        session_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, str]: ...

    async def list_relay_logins(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> list[RelayLogin]: ...

    async def submit_relay_login_input(
        self,
        login_id: str,
        response: str | None,
        *,
        policy: KeyPolicy | None = None,
    ) -> None: ...


class CdmOperations(Protocol):
    async def list_devices(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> list[dict[str, Any]]: ...

    async def inventory(
        self,
        wvds: Path | None = None,
        prds: Path | None = None,
        *,
        policy: KeyPolicy | None = None,
    ) -> list[dict[str, Any]]: ...

    async def test_device(
        self,
        kind: str,
        name: str,
        *,
        wvds: Path | None = None,
        prds: Path | None = None,
        policy: KeyPolicy | None = None,
    ) -> CdmTestResult: ...

    async def reprovision_playready(
        self,
        name: str,
        *,
        wvds: Path | None = None,
        prds: Path | None = None,
        policy: KeyPolicy | None = None,
    ) -> CdmReprovisionResult: ...


class SystemOperations(Protocol):
    @property
    def started_at(self) -> datetime: ...

    @property
    def proxy_refused(self) -> str: ...

    def clear_proxy_refused(self) -> None: ...
    def paths(self) -> EnginePaths: ...
    def tail(self, lines: int = 400, sep: str = "\n") -> str: ...

    async def health(self, *, policy: KeyPolicy | None = None) -> HealthInfo: ...
    async def config(self, *, policy: KeyPolicy | None = None) -> EngineConfig: ...
    async def env_check(self, *, policy: KeyPolicy | None = None) -> list[DependencyCheck]: ...
    async def clear_cache(self, *, policy: KeyPolicy | None = None) -> MaintenanceCleared: ...
    async def clear_temp(self, *, policy: KeyPolicy | None = None) -> MaintenanceCleared: ...
    async def status(self, *, policy: KeyPolicy | None = None) -> dict[str, Any]: ...
    async def sessions(self, *, policy: KeyPolicy | None = None) -> list[dict[str, Any]]: ...
    async def logs(
        self,
        *,
        since: int = 0,
        level: str | None = None,
        logger: str | None = None,
        policy: KeyPolicy | None = None,
    ) -> LogPage: ...
    async def reload(
        self,
        *,
        config_path: Path | None = None,
        reload_services: bool = True,
        drain: bool = True,
        policy: KeyPolicy | None = None,
    ) -> ReloadResult: ...


class Engine(Protocol):
    """Single async-native Engine seam shared by HTTP adapters, web routes, sync threads, and tests."""

    @property
    def catalogue(self) -> CatalogueOperations: ...

    @property
    def jobs(self) -> JobOperations: ...

    @property
    def auth(self) -> AuthOperations: ...

    @property
    def cdm(self) -> CdmOperations: ...

    @property
    def system(self) -> SystemOperations: ...

    async def close(self) -> None: ...


__all__ = [
    "APIErrorCode",
    "AuthOperations",
    "AuthSessionCreated",
    "AuthStatus",
    "AuthenticationFailure",
    "AuthenticationObservation",
    "AuthenticationState",
    "CancelAction",
    "CancelOutcome",
    "CatalogueOperations",
    "CdmKind",
    "CdmOperations",
    "CdmReprovisionResult",
    "CdmTestResult",
    "DependencyCheck",
    "Engine",
    "EngineConfig",
    "EngineError",
    "EnginePaths",
    "HealthInfo",
    "JobOperations",
    "JobStarted",
    "KeyPolicy",
    "LogPage",
    "MaintenanceCleared",
    "PromptState",
    "RefreshResult",
    "RelayLogin",
    "RelayServices",
    "ReloadResult",
    "SearchResult",
    "ServiceCatalogue",
    "SortBy",
    "SortOrder",
    "SystemOperations",
    "TitlesResult",
    "TrackList",
]

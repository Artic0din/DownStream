"""FastAPI application factory, `/api/v1` router, and OpenAPI schema generation."""

from __future__ import annotations

import asyncio
import platform
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from downstream import __version__
from downstream.adapters import AdapterError, AdapterLoader, DiscoveryResult, ReloadResult
from downstream.auth import require_arr_api_key, require_bearer_auth
from downstream.config_store import (
    ConfigConflictError,
    ConfigStore,
    ConfigValidationError,
    DownloadClientConfig,
)
from downstream.health import HealthReport, collect_health
from downstream.newznab import (
    ReleaseCache,
    ReleaseDescriptor,
    encode_stub_nzb,
    render_caps_xml,
    render_rss_xml,
)
from downstream.queue import JobQueue, MediaIdentity, MediaType, RequestOrigin
from downstream.sabnzbd import (
    SABNZBD_EMULATED_VERSION,
    build_get_config_payload,
    enqueue_from_descriptor,
    format_history_response,
    format_queue_response,
    parse_addfile_payload,
    resolve_addurl_descriptor,
)
from downstream.secrets_store import (
    CdmFormat,
    SecretKind,
    SecretMetadata,
    SecretNotFoundError,
    SecretStore,
    SecretValidationError,
)
from downstream.settings import RuntimeSettings


class ConfigResponse(BaseModel):
    """Versioned, secret-safe configuration snapshot returned by `/api/v1/config`."""

    version: str
    config: dict[str, Any]


class ConfigUpdateRequest(BaseModel):
    """Optimistically locked partial update request for `PUT /api/v1/config`."""

    expected_version: str
    updates: dict[str, Any]


class SecretListResponse(BaseModel):
    """Metadata-only listing of stored credentials, cookies, and CDMs."""

    items: list[SecretMetadata]


class CredentialUploadRequest(BaseModel):
    """Write-only credential upload payload."""

    value: str | None = None
    username: str | None = None
    password: str | None = None


class CookieUploadRequest(BaseModel):
    """Write-only Netscape cookie jar upload payload."""

    content: str


class CdmUploadRequest(BaseModel):
    """Write-only Widevine (.wvd) or PlayReady (.prd) CDM upload payload."""

    format: CdmFormat
    content_b64: str


class AdapterListResponse(BaseModel):
    """Available external adapter tags discovered under `directories.services`."""

    adapters: list[str]


class AdapterDiscoverRequest(BaseModel):
    """Title/URL discovery request for `POST /api/v1/adapters/{tag}/discover`."""

    title: str
    profile: str | None = None


class JobCreateRequest(BaseModel):
    """Request to enqueue a deduplicated download job."""

    media_type: MediaType
    title: str
    season: int | None = None
    episode: int | None = None
    year: int | None = None
    tvdb_id: int | None = None
    tmdb_id: int | None = None
    service: str
    provider_title_id: str
    request_origin: RequestOrigin = "manual"


class JobResponse(BaseModel):
    """Single job response wrapper."""

    created: bool | None = None
    job: dict[str, Any]


class JobListResponse(BaseModel):
    """Listing of queued, running, completed, and failed jobs."""

    jobs: list[dict[str, Any]]


class SystemInfo(BaseModel):
    """Application metadata returned by `GET /api/v1/system`."""

    name: Literal["DownStream"]
    version: str
    python_version: str
    architecture: str
    scheduler_enabled: bool
    arr_key_configured: bool
    scopes: list[Literal["application", "arr"]]


class ArrStatus(BaseModel):
    """Scope-verification status returned by `GET /api/v1/arr/status`."""

    scope: Literal["arr"]
    status: Literal["ready"]
    indexer_enabled: bool
    download_client_enabled: bool


def create_app(settings: RuntimeSettings) -> FastAPI:
    """Create and configure the DownStream FastAPI application."""
    app = FastAPI(
        title="DownStream API",
        version=__version__,
        description=(
            "Private Docker application consolidating unshackle, Unshacklarr, and Molt. "
            "Application endpoints require `BearerAuth`; `*arr` endpoints require the dedicated "
            "`*arr` API key via `X-Api-Key` or `apikey`."
        ),
        openapi_url="/api/v1/openapi.json",
        docs_url=None,
        redoc_url=None,
    )
    app.state.settings = settings
    config_store = ConfigStore(settings.config_dir / "config.yaml")
    secret_store = SecretStore(settings.config_dir / "secrets")
    job_queue = JobQueue(settings.data_dir / "jobs.db")
    release_cache = ReleaseCache()
    app.state.config_store = config_store
    app.state.secret_store = secret_store
    app.state.job_queue = job_queue
    app.state.release_cache = release_cache

    @app.get(
        "/health",
        response_model=HealthReport,
        tags=["health"],
        summary="Container liveness and runtime tool health",
        responses={
            status.HTTP_503_SERVICE_UNAVAILABLE: {
                "model": HealthReport,
                "description": "Returned when `strict=true` and one or more runtime checks are degraded.",
            }
        },
    )
    async def health(
        response: Response,
        strict: Annotated[
            bool,
            Query(
                description="Return HTTP 503 when any required media tool or state directory check fails.",
            ),
        ] = False,
    ) -> HealthReport:
        report = await asyncio.to_thread(collect_health, settings)
        if strict and report.status != "ok":
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return report

    api_v1 = APIRouter(prefix="/api/v1")

    @api_v1.get(
        "/health",
        response_model=HealthReport,
        tags=["health"],
        summary="Authenticated runtime health report",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def api_health() -> HealthReport:
        return await asyncio.to_thread(collect_health, settings)

    @api_v1.get(
        "/system",
        response_model=SystemInfo,
        tags=["system"],
        summary="Application runtime metadata",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def system_info() -> SystemInfo:
        return SystemInfo(
            name="DownStream",
            version=__version__,
            python_version=platform.python_version(),
            architecture=platform.machine(),
            scheduler_enabled=False,
            arr_key_configured=settings.arr_key_configured,
            scopes=["application", "arr"],
        )

    @api_v1.get(
        "/config",
        response_model=ConfigResponse,
        tags=["config"],
        summary="Read file-backed configuration and optimistic-lock version (references only, no secrets)",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def get_config() -> ConfigResponse:
        try:
            snap = await asyncio.to_thread(config_store.load)
        except ConfigValidationError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
        return ConfigResponse(version=snap.version, config=snap.config)

    @api_v1.get(
        "/config/schema",
        tags=["config"],
        summary="Return JSON Schema for typed DownStream configuration",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def get_config_schema() -> dict[str, Any]:
        return config_store.schema()

    @api_v1.put(
        "/config",
        response_model=ConfigResponse,
        tags=["config"],
        summary="Apply validated partial configuration updates atomically with conflict detection",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def put_config(payload: ConfigUpdateRequest) -> ConfigResponse:
        try:
            snap = await asyncio.to_thread(config_store.update, payload.expected_version, payload.updates)
        except ConfigConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
        except ConfigValidationError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
        return ConfigResponse(version=snap.version, config=snap.config)

    @api_v1.get(
        "/secrets",
        response_model=SecretListResponse,
        tags=["secrets"],
        summary="List stored credentials, cookies, and CDMs (safe metadata and references only)",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def list_secrets() -> SecretListResponse:
        items = await asyncio.to_thread(secret_store.list_metadata)
        return SecretListResponse(items=items)

    @api_v1.put(
        "/secrets/credentials/{name}",
        response_model=SecretMetadata,
        tags=["secrets"],
        summary="Store or replace a private credential entry (write-only)",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def put_credential(name: str, payload: CredentialUploadRequest) -> SecretMetadata:
        try:
            return await asyncio.to_thread(
                secret_store.put_credential,
                name,
                value=payload.value,
                username=payload.username,
                password=payload.password,
            )
        except SecretValidationError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None

    @api_v1.put(
        "/secrets/cookies/{provider}",
        response_model=SecretMetadata,
        tags=["secrets"],
        summary="Store or replace a provider Netscape cookie file (write-only)",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def put_cookies(provider: str, payload: CookieUploadRequest) -> SecretMetadata:
        try:
            return await asyncio.to_thread(secret_store.put_cookies, provider, payload.content)
        except SecretValidationError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None

    @api_v1.put(
        "/secrets/cdms/{name}",
        response_model=SecretMetadata,
        tags=["secrets"],
        summary="Store or replace a Widevine (.wvd) or PlayReady (.prd) CDM file (write-only)",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def put_cdm(name: str, payload: CdmUploadRequest) -> SecretMetadata:
        try:
            return await asyncio.to_thread(secret_store.put_cdm, name, payload.format, payload.content_b64)
        except SecretValidationError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None

    @api_v1.delete(
        "/secrets/{kind}/{name}",
        status_code=status.HTTP_204_NO_CONTENT,
        tags=["secrets"],
        summary="Delete a stored credential, cookie file, or CDM",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def delete_secret(kind: SecretKind, name: str) -> Response:
        try:
            await asyncio.to_thread(secret_store.delete, kind, name)
        except SecretValidationError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
        except SecretNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    def _adapter_loader_and_cfg(tag: str | None = None) -> tuple[AdapterLoader, dict[str, Any]]:
        snap = config_store.load()
        services_path = Path(str(snap.config.get("directories", {}).get("services", "/config/services")))
        loader = AdapterLoader(services_path, secret_store=secret_store)
        adapter_cfg = snap.config.get("adapters", {}).get(tag, {}) if tag else {}
        return loader, adapter_cfg if isinstance(adapter_cfg, dict) else {}

    @api_v1.get(
        "/adapters",
        response_model=AdapterListResponse,
        tags=["adapters"],
        summary="List importable service adapters under the configured services directory",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def list_adapters() -> AdapterListResponse:
        def _run() -> list[str]:
            loader, _ = _adapter_loader_and_cfg()
            return loader.list_adapters()

        tags = await asyncio.to_thread(_run)
        return AdapterListResponse(adapters=tags)

    @api_v1.post(
        "/adapters/{tag}/discover",
        response_model=DiscoveryResult,
        tags=["adapters"],
        summary="Load an external adapter and discover title and track metadata",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def discover_adapter(tag: str, payload: AdapterDiscoverRequest) -> DiscoveryResult:
        error_status = {
            "not_found": status.HTTP_404_NOT_FOUND,
            "auth_required": status.HTTP_401_UNAUTHORIZED,
            "geo_blocked": status.HTTP_403_FORBIDDEN,
            "load_failed": status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_manifest": status.HTTP_502_BAD_GATEWAY,
            "upstream_error": status.HTTP_502_BAD_GATEWAY,
        }

        def _run() -> DiscoveryResult:
            loader, adapter_cfg = _adapter_loader_and_cfg(tag)
            profile = payload.profile or str(adapter_cfg.get("profile", "default"))
            cookie_ref = adapter_cfg.get("cookie_ref")
            extra_opts = adapter_cfg.get("options")
            return loader.discover(
                tag,
                payload.title,
                profile=profile,
                cookie_ref=str(cookie_ref) if isinstance(cookie_ref, str) else None,
                extra_config=extra_opts if isinstance(extra_opts, dict) else None,
            )

        try:
            return await asyncio.to_thread(_run)
        except AdapterError as exc:
            raise HTTPException(status_code=error_status[exc.code], detail=str(exc)) from None

    @api_v1.post(
        "/adapters/{tag}/reload",
        response_model=ReloadResult,
        tags=["adapters"],
        summary="Hot-reload an edited external adapter for the next job without restarting",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def reload_adapter(tag: str) -> ReloadResult:
        error_status = {
            "not_found": status.HTTP_404_NOT_FOUND,
            "load_failed": status.HTTP_422_UNPROCESSABLE_CONTENT,
        }

        def _run() -> ReloadResult:
            snap = config_store.load()
            reload_cfg = snap.config.get("adapter_reload", {})
            if not isinstance(reload_cfg, dict):
                reload_cfg = {}
            if not reload_cfg.get("enabled", True):
                raise AdapterError("load_failed", "Adapter hot reload is disabled in configuration")
            loader, _ = _adapter_loader_and_cfg(tag)
            return loader.reload_package(
                tag,
                reload_shared_helpers=bool(reload_cfg.get("reload_shared_helpers", True)),
                clear_pycache=bool(reload_cfg.get("clear_pycache", True)),
            )

        try:
            return await asyncio.to_thread(_run)
        except AdapterError as exc:
            raise HTTPException(
                status_code=error_status.get(exc.code, status.HTTP_422_UNPROCESSABLE_CONTENT),
                detail=str(exc),
            ) from None

    @api_v1.get(
        "/jobs",
        response_model=JobListResponse,
        tags=["jobs"],
        summary="List queued, running, completed, and failed jobs",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def list_jobs() -> JobListResponse:
        records = await asyncio.to_thread(job_queue.list_jobs)
        return JobListResponse(jobs=[r.to_dict() for r in records])

    @api_v1.post(
        "/jobs",
        response_model=JobResponse,
        tags=["jobs"],
        summary="Enqueue a deduplicated media job with a single import owner",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def create_job(payload: JobCreateRequest, response: Response) -> JobResponse:
        identity = MediaIdentity(
            media_type=payload.media_type,
            title=payload.title,
            season=payload.season,
            episode=payload.episode,
            year=payload.year,
            tvdb_id=payload.tvdb_id,
            tmdb_id=payload.tmdb_id,
        )
        res = await asyncio.to_thread(
            job_queue.enqueue,
            identity=identity,
            service=payload.service,
            provider_title_id=payload.provider_title_id,
            request_origin=payload.request_origin,
        )
        response.status_code = status.HTTP_201_CREATED if res.created else status.HTTP_200_OK
        return JobResponse(created=res.created, job=res.job.to_dict())

    @api_v1.get(
        "/jobs/{job_id}",
        response_model=JobResponse,
        tags=["jobs"],
        summary="Read a single job and its checkpoint/import status",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def get_job(job_id: str) -> JobResponse:
        record = await asyncio.to_thread(job_queue.get, job_id)
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job not found: {job_id}")
        return JobResponse(job=record.to_dict())

    @api_v1.post(
        "/jobs/{job_id}/retry",
        response_model=JobResponse,
        tags=["jobs"],
        summary="Retry a failed job without duplicating its canonical identity",
        dependencies=[Depends(require_bearer_auth)],
    )
    async def retry_job(job_id: str) -> JobResponse:
        try:
            record = await asyncio.to_thread(job_queue.retry, job_id)
        except KeyError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Job not found: {job_id}"
            ) from None
        return JobResponse(job=record.to_dict())

    arr_router = APIRouter(
        prefix="/arr",
        tags=["arr"],
        dependencies=[Depends(require_arr_api_key)],
    )

    @arr_router.get(
        "/status",
        response_model=ArrStatus,
        summary="Dedicated `*arr` scope probe",
    )
    async def arr_status() -> ArrStatus:
        return ArrStatus(
            scope="arr",
            status="ready",
            indexer_enabled=True,
            download_client_enabled=True,
        )

    @arr_router.get(
        "/newznab",
        summary="Newznab indexer endpoint (`t=caps|tvsearch|movie|search|get`) creating zero jobs",
    )
    async def newznab_endpoint(
        request: Request,
        t: Annotated[
            str, Query(description="Newznab action: caps, tvsearch, movie, search, or get")
        ] = "caps",
        q: str | None = None,
        tvdbid: int | None = None,
        tmdbid: int | None = None,
        season: int | None = None,
        ep: int | None = None,
        id: str | None = None,
    ) -> Response:
        action = t.lower().strip()
        if action == "caps":
            return Response(content=render_caps_xml(), media_type="application/xml")

        if action == "get":
            if not id:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing release id")
            desc = release_cache.get(id)
            if desc is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Release not found: {id}")
            return Response(content=encode_stub_nzb(desc), media_type="application/x-nzb")

        if action not in {"tvsearch", "movie", "search"}:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unsupported action: {t}")

        media_filter: Literal["episode", "movie"] | None = (
            "episode" if action == "tvsearch" else ("movie" if action == "movie" else None)
        )
        is_explicit_search = any(v is not None and v != "" for v in (q, tvdbid, tmdbid))

        def _resolve_items() -> list[ReleaseDescriptor]:
            if not is_explicit_search:
                # Timed RSS polls serve only cached releases and NEVER call live adapters.
                return release_cache.list_by_type(media_filter)

            loader, _ = _adapter_loader_and_cfg()
            found: list[ReleaseDescriptor] = []
            search_term = q or str(tvdbid or tmdbid or "")
            for tag in loader.list_adapters():
                try:
                    disc = loader.discover(tag, search_term)
                except AdapterError:
                    continue
                quality = "1080p"
                if disc.tracks.videos and disc.tracks.videos[0].height:
                    quality = f"{disc.tracks.videos[0].height}p"
                for title in disc.titles:
                    kind: Literal["episode", "movie"] = "episode" if title.kind == "episode" else "movie"
                    if media_filter is not None and kind != media_filter:
                        continue
                    if season is not None and title.season is not None and title.season != season:
                        continue
                    if ep is not None and title.episode is not None and title.episode != ep:
                        continue
                    desc = ReleaseDescriptor(
                        release_id=ReleaseDescriptor.make_id(tag, title.id, title.season, title.episode),
                        service=tag,
                        title_id=title.id,
                        media_type=kind,
                        title=title.name,
                        season=title.season,
                        episode=title.episode,
                        year=title.year,
                        tvdb_id=tvdbid,
                        tmdb_id=tmdbid,
                        quality=quality,
                    )
                    release_cache.put(desc)
                    found.append(desc)
            return found

        items = await asyncio.to_thread(_resolve_items)
        base_url = str(request.url.replace(query=""))
        return Response(
            content=render_rss_xml(items, get_base_url=base_url), media_type="application/rss+xml"
        )

    async def _handle_sabnzbd(request: Request, mode: str, name: str | None) -> dict[str, Any]:
        action = mode.lower().strip()
        if action == "version":
            return {"version": SABNZBD_EMULATED_VERSION}

        def _dl_cfg() -> DownloadClientConfig:
            snap = config_store.load()
            raw = snap.config.get("download_client", {})
            return DownloadClientConfig.model_validate(raw if isinstance(raw, dict) else {})

        if action == "get_config":
            cfg = await asyncio.to_thread(_dl_cfg)
            return build_get_config_payload(cfg)

        if action == "queue":
            cfg = await asyncio.to_thread(_dl_cfg)
            jobs = await asyncio.to_thread(job_queue.list_jobs)
            return format_queue_response(jobs, cfg)

        if action == "history":
            cfg = await asyncio.to_thread(_dl_cfg)
            jobs = await asyncio.to_thread(job_queue.list_jobs)
            return format_history_response(jobs, cfg)

        if action == "addfile":
            raw_body = await request.body()
            try:
                desc = parse_addfile_payload(raw_body)
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
            res = await asyncio.to_thread(enqueue_from_descriptor, desc, job_queue)
            return {"status": True, "nzo_ids": [res.job.job_id]}

        if action == "addurl":
            if not name:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing name URL")
            try:
                desc = resolve_addurl_descriptor(name, release_cache)
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
            except KeyError as exc:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
            res = await asyncio.to_thread(enqueue_from_descriptor, desc, job_queue)
            return {"status": True, "nzo_ids": [res.job.job_id]}

        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unsupported mode: {mode}")

    @arr_router.get(
        "/sabnzbd",
        summary="SABnzbd download-client query endpoint (`version|get_config|addurl|queue|history`)",
    )
    async def sabnzbd_get(
        request: Request,
        mode: Annotated[str, Query(description="SABnzbd API mode")] = "version",
        name: str | None = None,
    ) -> dict[str, Any]:
        return await _handle_sabnzbd(request, mode, name)

    @arr_router.post(
        "/sabnzbd",
        summary="SABnzbd download-client upload endpoint (`addfile`)",
    )
    async def sabnzbd_post(
        request: Request,
        mode: Annotated[str, Query(description="SABnzbd API mode")] = "addfile",
        name: str | None = None,
    ) -> dict[str, Any]:
        return await _handle_sabnzbd(request, mode, name)

    api_v1.include_router(arr_router)
    app.include_router(api_v1)

    static_dir = Path(__file__).resolve().parent / "static"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

        @app.get("/", include_in_schema=False)
        async def web_ui_index() -> FileResponse:
            return FileResponse(static_dir / "index.html", media_type="text/html; charset=utf-8")

    def custom_openapi() -> dict[str, Any]:
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
        )
        # FastAPI combines multiple Security() dependencies on one callable using AND semantics.
        # Convert combined ArrApiKeyHeader + ArrApiKeyQuery entries into OR alternatives matching runtime.
        for path_item in schema.get("paths", {}).values():
            if not isinstance(path_item, dict):
                continue
            for operation in path_item.values():
                if not isinstance(operation, dict) or "security" not in operation:
                    continue
                normalized: list[dict[str, list[str]]] = []
                for requirement in operation["security"]:
                    if isinstance(requirement, dict) and set(requirement.keys()) == {
                        "ArrApiKeyHeader",
                        "ArrApiKeyQuery",
                    }:
                        normalized.append({"ArrApiKeyHeader": []})
                        normalized.append({"ArrApiKeyQuery": []})
                    else:
                        normalized.append(requirement)
                operation["security"] = normalized
        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi  # type: ignore[method-assign]
    return app

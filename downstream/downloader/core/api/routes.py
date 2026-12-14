"""REST API route table and aiohttp registration over the focused ``core/api`` domain adapters."""

from __future__ import annotations

import sys
import types
from collections.abc import Callable
from typing import Any

from aiohttp import web

from downstream.downloader.core.api import (
    catalogue_handlers,
    dashboard_handlers,
    http,
    job_handlers,
    relay_pool,
    service_catalogue as service_catalogue_mod,
    session_handlers,
    session_licensing,
)
from downstream.downloader.core.api.cdm_devices import list_cdm_devices, reprovision_cdm_device, test_cdm_device
from downstream.downloader.core.api.download_manager import shutdown_download_manager
from downstream.downloader.core.api.events import close_event_streams
from downstream.downloader.core.api.http import (
    DASHBOARD_EVENTS_ROUTE,
    DASHBOARD_PREFIX,
    HEARTBEAT_INTERVAL,
    JOB_EVENTS_ROUTE,
    MAX_LOGIN_BODY_BYTES,
    Handler,
    api_handler,
    categorized,
    cors_middleware,
    generic_server_header,
    heartbeat,
    json_body,
    no_5xx_middleware,
    request_engine,
)
from downstream.downloader.core.api.openapi import build_openapi_spec, swagger_docs
from downstream.downloader.core.api.relay_pool import RelayStop, close_remote_pool, end_remote_pool
from downstream.downloader.core.api.service_catalogue import (
    SERVICE_DEFAULTS,
    SERVICE_DETAILS,
    UPDATE_CHECK,
    UPDATE_CHECK_TTL,
    json_value,
    latest_release,
    service_catalogue,
    service_details,
)
from downstream.downloader.core.api.session_channel import close_channels
from downstream.downloader.core.remote_protocol import (
    BAD_KEY_ROUTE,
    CHANNEL_ROUTE,
    HEALTH_ROUTE,
    KEYS_ROUTE,
    LICENSE_ROUTE,
    PROMPT_ROUTE,
    RELEASE_ROUTE,
    SAMPLES_ROUTE,
    SEARCH_ROUTE,
    SEGMENT_FILTER_ROUTE,
    SEGMENTS_ROUTE,
    SERVICES_ROUTE,
    SESSION_CREATE_ROUTE,
    SESSION_ROUTE,
    TITLES_ROUTE,
    TRACKS_ROUTE,
)
from downstream.downloader.core.services import Services
from downstream.downloader.core.tunnel import CHECK_ROUTE as TUNNEL_CHECK_ROUTE
from downstream.downloader.core.tunnel import ROUTE as TUNNEL_ROUTE
from downstream.downloader.core.tunnel import close_tunnels

# Direct imports preserved for callers/tests referencing route handlers by module attribute.
tunnel = session_handlers.tunnel
tunnel_check = session_handlers.tunnel_check

# Single source of truth for all API routes. `remote` marks endpoints exposed in
# --remote-only server mode; full mode registers every route. setup_routes registers the
# routes and their OpenAPI specs from this table + openapi.yaml, so live routes and docs stay in sync.
ROUTES: list[tuple[str, str, Handler, bool]] = [
    ("GET", HEALTH_ROUTE, catalogue_handlers.health, True),
    ("GET", SERVICES_ROUTE, catalogue_handlers.services, True),
    ("POST", SEARCH_ROUTE, catalogue_handlers.search, True),
    ("POST", "/api/list-titles", catalogue_handlers.list_titles, False),
    ("POST", "/api/list-tracks", catalogue_handlers.list_tracks, False),
    ("POST", "/api/download", job_handlers.download, False),
    ("GET", "/api/download/jobs", job_handlers.download_jobs, False),
    ("POST", "/api/download/jobs/clear-finished", job_handlers.clear_finished_download_jobs, False),
    ("GET", "/api/download/jobs/{job_id}", job_handlers.download_job_detail, False),
    ("GET", JOB_EVENTS_ROUTE, job_handlers.download_job_events, False),
    ("DELETE", "/api/download/jobs/{job_id}", job_handlers.cancel_download_job, False),
    ("POST", "/api/download/jobs/{job_id}/retry", job_handlers.retry_download_job, False),
    ("POST", "/api/download/jobs/{job_id}/priority", job_handlers.prioritize_download_job, False),
    ("POST", "/api/download/jobs/{job_id}/input", job_handlers.download_job_input, False),
    ("POST", "/api/download/jobs/{job_id}/speed-limit", job_handlers.download_job_speed_limit, False),
    ("GET", "/api/speed-limit", job_handlers.speed_limit, False),
    ("POST", "/api/speed-limit", job_handlers.update_speed_limit, False),
    ("GET", "/api/profiles", catalogue_handlers.profiles, False),
    ("GET", "/api/config", catalogue_handlers.server_config, False),
    ("GET", "/api/history", job_handlers.download_history, False),
    ("DELETE", "/api/history/{job_id}", job_handlers.delete_history, False),
    ("POST", "/api/maintenance/clear-cache", catalogue_handlers.maintenance_clear_cache, False),
    ("POST", "/api/maintenance/clear-temp", catalogue_handlers.maintenance_clear_temp, False),
    ("POST", "/api/maintenance/refresh-services", catalogue_handlers.maintenance_refresh_services, False),
    ("GET", "/api/env/check", catalogue_handlers.env_check, False),
    ("POST", "/api/storage/marker", catalogue_handlers.storage_marker, False),
    # cdm_devices handlers raise APIError; wrap at registration without modifying cdm_devices.py.
    ("GET", "/api/cdm/devices", api_handler(list_cdm_devices), False),
    ("POST", "/api/cdm/devices/test", api_handler(test_cdm_device), False),
    ("POST", "/api/cdm/devices/reprovision", api_handler(reprovision_cdm_device), False),
    ("GET", "/api/remote/logins", relay_pool.remote_logins, False),
    ("POST", "/api/remote/logins/{login_id}/input", relay_pool.remote_login_input, False),
    ("POST", SESSION_CREATE_ROUTE, session_handlers.session_create, True),
    ("GET", TUNNEL_ROUTE, session_handlers.tunnel, True),
    ("GET", TUNNEL_CHECK_ROUTE, session_handlers.tunnel_check, True),
    ("GET", TITLES_ROUTE, session_handlers.session_titles, True),
    ("POST", TRACKS_ROUTE, session_handlers.session_tracks, True),
    ("POST", SEGMENTS_ROUTE, session_handlers.session_segments, True),
    ("POST", SEGMENT_FILTER_ROUTE, session_handlers.session_segment_filter, True),
    ("POST", SAMPLES_ROUTE, session_licensing.session_samples, True),
    ("POST", LICENSE_ROUTE, session_licensing.session_license, True),
    ("POST", KEYS_ROUTE, session_licensing.session_keys, True),
    ("POST", BAD_KEY_ROUTE, session_licensing.session_bad_key, True),
    ("POST", RELEASE_ROUTE, session_licensing.session_release, True),
    ("GET", CHANNEL_ROUTE, session_handlers.session_channel, True),
    ("GET", PROMPT_ROUTE, session_handlers.session_prompt_get, True),
    ("POST", PROMPT_ROUTE, session_handlers.session_prompt_submit, True),
    ("GET", SESSION_ROUTE, session_handlers.session_info, True),
    ("DELETE", SESSION_ROUTE, session_handlers.session_delete, True),
]

DASHBOARD_ROUTES: list[tuple[str, str, Handler, bool]] = [
    ("GET", DASHBOARD_PREFIX + "status", dashboard_handlers.dashboard_status_route, True),
    ("POST", DASHBOARD_PREFIX + "drain", dashboard_handlers.dashboard_drain_start, True),
    ("DELETE", DASHBOARD_PREFIX + "drain", dashboard_handlers.dashboard_drain_stop, True),
    ("GET", DASHBOARD_PREFIX + "sessions", dashboard_handlers.dashboard_sessions, True),
    ("GET", DASHBOARD_PREFIX + "jobs", dashboard_handlers.dashboard_jobs, True),
    ("GET", DASHBOARD_PREFIX + "logs", dashboard_handlers.dashboard_logs, True),
    ("GET", DASHBOARD_PREFIX + "cdm-logs", dashboard_handlers.dashboard_cdm_logs, True),
    ("GET", DASHBOARD_PREFIX + "keys", dashboard_handlers.dashboard_keys, True),
    ("GET", DASHBOARD_PREFIX + "services", dashboard_handlers.dashboard_services, True),
    ("GET", DASHBOARD_PREFIX + "health", dashboard_handlers.dashboard_health, True),
    ("GET", DASHBOARD_PREFIX + "sessions/{session_id}/logs", dashboard_handlers.dashboard_session_logs, True),
    ("GET", DASHBOARD_EVENTS_ROUTE, dashboard_handlers.dashboard_events, True),
]


def setup_routes(
    app: web.Application,
    remote_only: bool = False,
    dashboard: bool = False,
    cdm_only: bool = False,
    docs: bool = False,
) -> None:
    """Setup API routes. When remote_only=True, only the remote session endpoints operate.
    When cdm_only=True, only /api/health operates. When dashboard=True, this also registers
    the /api/dashboard/ routes. When docs=True, each route goes through Swagger so it is
    documented at /api/docs/; Swagger request validation stays off."""
    router: Any = swagger_docs(app) if docs else app.router
    add: dict[str, Callable[..., Any]] = {
        "GET": router.add_get,
        "POST": router.add_post,
        "DELETE": router.add_delete,
    }
    api_routes = [r for r in ROUTES if r[1] == HEALTH_ROUTE] if cdm_only else ROUTES
    for method, path, handler, remote in api_routes + (DASHBOARD_ROUTES if dashboard else []):
        if remote_only and not remote:
            continue
        add[method](path, handler)
    app.on_response_prepare.append(generic_server_header)
    app.on_shutdown.append(close_tunnels)
    app.on_shutdown.append(close_channels)
    app["relay_stop"] = RelayStop()
    if "engine" not in app:
        from downstream.downloader.core.engine import EmbeddedEngine

        app["engine"] = EmbeddedEngine(relay_stop=app["relay_stop"])
    app.on_shutdown.append(end_remote_pool)
    app.on_shutdown.append(shutdown_download_manager)
    app.on_shutdown.append(close_event_streams)
    app.on_cleanup.append(close_remote_pool)


_ROUTE_COMPAT_OWNERS: dict[str, types.ModuleType] = {
    "HEARTBEAT_INTERVAL": http,
    "MAX_LOGIN_BODY_BYTES": http,
    "SERVICE_DETAILS": service_catalogue_mod,
    "SERVICE_DEFAULTS": service_catalogue_mod,
    "UPDATE_CHECK": service_catalogue_mod,
    "UPDATE_CHECK_TTL": service_catalogue_mod,
    "service_catalogue": service_catalogue_mod,
    "service_details": service_catalogue_mod,
    "latest_release": service_catalogue_mod,
}


class _RoutesModule(types.ModuleType):
    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        owner = _ROUTE_COMPAT_OWNERS.get(name)
        if owner is not None:
            setattr(owner, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        owner = _ROUTE_COMPAT_OWNERS.get(name)
        if owner is not None and hasattr(owner, name):
            delattr(owner, name)


sys.modules[__name__].__class__ = _RoutesModule

__all__ = (
    "DASHBOARD_ROUTES",
    "HEARTBEAT_INTERVAL",
    "MAX_LOGIN_BODY_BYTES",
    "ROUTES",
    "SERVICE_DEFAULTS",
    "SERVICE_DETAILS",
    "Services",
    "UPDATE_CHECK",
    "UPDATE_CHECK_TTL",
    "Handler",
    "api_handler",
    "build_openapi_spec",
    "categorized",
    "cors_middleware",
    "generic_server_header",
    "heartbeat",
    "json_body",
    "json_value",
    "latest_release",
    "no_5xx_middleware",
    "request_engine",
    "service_catalogue",
    "service_details",
    "setup_routes",
    "swagger_docs",
    "tunnel",
    "tunnel_check",
    "web",
)

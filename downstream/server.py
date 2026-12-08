"""Unified single-process aiohttp server combining DownStream's web UI and external REST APIs.

Architecture:
- Thin root Application: shared compression + explicit route-family dispatch ONLY (no auth,
  CSRF, CORS, or 5xx-rewriting middleware on root).
- Sibling sub-apps (PrefixedSubAppResource) with isolated middleware stacks:
  * /api/v1         — External automation API (X-Api-Key or UI cookie; no CORS; preserves 5xx)
  * /api/session, /api/download/jobs, /api/maintenance, /api/remote, /api/cdm/devices,
    /api/env, /api/history, /api/speed-limit, /api/tunnel
                    — Downloader REST API (X-Secret-Key; CORS + no_5xx + stats)
  * /api/dashboard  — Optional developer dashboard (X-Dashboard-Key; 404 when disabled)
  * /api/docs       — Optional Swagger UI / OpenAPI spec (X-Secret-Key; 404 when disabled)
  * /playready      — Optional PlayReady CDM endpoints (X-Secret-Key; 404 when disabled)
- Root-level routes isolated by family_dispatch:
  * "ui"             — Web GUI + UI-private routes (/api/ui/health, /api/ui/config, /api/ui/download, ...)
                       with same_origin_only + password_required + security_headers (no CORS, preserves 5xx)
  * "downloader_api" — Single-segment Downloader REST routes (/api/health, /api/services, /api/search,
                       /api/list-titles, /api/list-tracks, /api/download, /api/profiles, /api/config)
  * "widevine_cdm"   — Optional pywidevine /{device}/* routes (GET / excluded; {device} regex guards UI prefixes)
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.web_urldispatcher import MatchInfoError

from downstream.downloader.core import __version__
from downstream.downloader.core import config as core_config_module
from downstream.downloader.core import services as services_module
from downstream.downloader.core.api import cors_middleware, no_5xx_middleware
from downstream.downloader.core.api.download_manager import get_download_manager, shutdown_download_manager
from downstream.downloader.core.api.events import (
    close_event_streams,
    publish_refresh_events,
    publish_service_event,
)
from downstream.downloader.core.api.handlers import (
    DASHBOARD_PREFIX,
    RelayStop,
    add_rate_limit_headers,
    close_remote_pool,
    dashboard_key,
    end_remote_pool,
    rate_limit_response,
    request_secret_key,
)
from downstream.downloader.core.api.key_policy import users_table
from downstream.downloader.core.api.routes import DASHBOARD_ROUTES, ROUTES, generic_server_header, swagger_docs
from downstream.downloader.core.api.session_channel import close_channels
from downstream.downloader.core.api.session_store import get_session_store
from downstream.downloader.core.api.stats import cdm_log_middleware, ring, stats_middleware
from downstream.downloader.core.engine import (
    EmbeddedEngine,
    Engine,
    get_default_engine,
    get_default_loop_bridge,
    set_default_engine,
)
from downstream.downloader.core.remote_protocol import HEALTH_ROUTE
from downstream.downloader.core.tunnel import close_tunnels
from downstream.migration import warn_deprecated_env

log = logging.getLogger("downstream.server")

COMPRESSED = re.compile(r"text/|application/(json|javascript|manifest\+json)|image/svg")

# Prefixes mounted as dedicated sibling Downloader REST sub-apps (longest prefix first).
DOWNLOADER_SUBAPP_PREFIXES: tuple[str, ...] = (
    "/api/download/jobs",
    "/api/cdm/devices",
    "/api/maintenance",
    "/api/speed-limit",
    "/api/session",
    "/api/history",
    "/api/remote",
    "/api/tunnel",
    "/api/env",
)

# Guard Widevine /{device}/* pattern routes so they can never shadow UI or API prefixes.
WIDEVINE_DEVICE_PATTERN = r"(?!(?:api|js|css|playready|health)$)[^/]+"

# Downloader logger names attached to stats.ring for in-process log tailing.
_RING_LOGGERS = (
    "api",
    "serve",
    "download_manager",
    "download_worker",
    "job_channel",
    "services",
    "session_store",
    "remote_service",
    "downstream.engine",
)


def _attach_ring_logger() -> None:
    formatter = logging.Formatter("%(message)s")
    if ring.formatter is None:
        ring.setFormatter(formatter)
    for name in _RING_LOGGERS:
        logger = logging.getLogger(name)
        if ring not in logger.handlers:
            logger.addHandler(ring)


@web.middleware
async def shared_compress(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    """Shared root-level response compression (never touches streams or already-encoded bodies)."""
    response = await handler(request)
    if (
        isinstance(response, (web.Response, web.FileResponse))
        and not response.prepared
        and COMPRESSED.match(response.content_type or "")
        and "Content-Encoding" not in response.headers
    ):
        response.enable_compression()
    return response


def _sync_serve_policy_fields(
    serve_dict: dict[str, Any],
    *,
    wvd_devices: Sequence[Path],
    prd_devices: Sequence[Path],
) -> None:
    """Normalize serve.users keys to str and sync discovered CDM devices as Paths for KeyPolicy lookups."""
    users = serve_dict.get("users")
    if isinstance(users, dict):
        serve_dict["users"] = {str(k): v for k, v in users.items()}
    serve_dict["devices"] = [Path(p) for p in wvd_devices]
    serve_dict["playready_devices"] = [Path(p) for p in prd_devices]


def _build_serve_config(
    *,
    serve_cfg: dict[str, Any] | None = None,
    wvd_devices: Sequence[Path] = (),
    prd_devices: Sequence[Path] = (),
    no_key: bool = False,
) -> dict[str, Any]:
    """Build the runtime serve config dictionary used by external REST API & CDM auth."""
    raw = dict(core_config_module.config.serve or {}) if serve_cfg is None else dict(serve_cfg)
    api_secret = None if no_key else raw.get("api_secret")
    users: dict[str, dict[str, Any]] = {}
    if api_secret:
        users[str(api_secret)] = {
            "devices": [p.stem for p in wvd_devices],
            "playready_devices": [p.stem for p in prd_devices],
            "username": "api_user",
        }
    for key, entry in users_table(raw).items():
        entry_dict = entry if isinstance(entry, dict) else {}
        users[key] = {
            "devices": list(entry_dict.get("devices") or []),
            "playready_devices": list(entry_dict.get("playready_devices") or []),
            "username": str(entry_dict.get("username") or "api_user"),
        }
    return {
        "devices": [str(p) for p in wvd_devices],
        "playready_devices": [str(p) for p in prd_devices],
        "users": users,
        "no_key": no_key,
    }


def _make_downloader_api_auth(no_key: bool) -> Any:
    """X-Secret-Key middleware for external Downloader REST API routes (never accepts UI cookie or X-Api-Key)."""

    @web.middleware
    async def downloader_api_auth(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        if core_config_module.config_load_error:
            return web.json_response(
                {"status": 503, "message": "Server configuration could not be loaded."},
                status=503,
            )
        if no_key:
            return await handler(request)
        secret_key = request_secret_key(request)
        if not secret_key:
            return web.json_response({"status": 401, "message": "Secret Key is Empty."}, status=401)
        users = (request.app.get("config") or {}).get("users") or {}
        known = any(hmac.compare_digest(secret_key, str(k)) for k in users)
        if not known:
            return web.json_response({"status": 401, "message": "Secret Key is Invalid."}, status=401)
        if request.path != HEALTH_ROUTE:
            limited = rate_limit_response(secret_key)
            if limited is not None:
                return limited
        response = await handler(request)
        if request.path != HEALTH_ROUTE:
            add_rate_limit_headers(response, secret_key)
        return response

    return downloader_api_auth


def _make_cdm_auth(no_key: bool, *, is_playready: bool = False) -> Any:
    """Authentication middleware for Widevine/PlayReady CDM endpoints."""

    @web.middleware
    async def cdm_auth(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        if is_playready and request.path in ("/playready", "/playready/"):
            response = await handler(request)
        elif no_key:
            response = await handler(request)
        else:
            secret_key = request_secret_key(request)
            if not secret_key:
                return web.json_response({"status": 401, "message": "Secret Key is Empty."}, status=401)
            users = (request.app.get("config") or {}).get("users") or {}
            known = any(hmac.compare_digest(secret_key, str(k)) for k in users)
            if not known:
                return web.json_response({"status": 401, "message": "Secret Key is Invalid."}, status=401)
            limited = rate_limit_response(secret_key)
            if limited is not None:
                return limited
            response = await handler(request)
            add_rate_limit_headers(response, secret_key)

        if is_playready and request.path.startswith("/playready"):
            with suppress(Exception):
                from pyplayready import __version__ as pyplayready_version

                response.headers["Server"] = f"https://git.gay/ready-dl/pyplayready serve v{pyplayready_version}"
        return response

    return cdm_auth


async def _run_middleware_chain(
    middlewares: Sequence[Any],
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Execute an ordered sequence of aiohttp middlewares around ``handler``."""
    call = handler
    for mw in reversed(middlewares):
        prev = call

        async def _step(req: web.Request, _mw: Any = mw, _next: Any = prev) -> web.StreamResponse:
            return await _mw(req, _next)

        call = _step
    return await call(request)


def _match_prefix(path: str, prefixes: Sequence[str]) -> str | None:
    for prefix in prefixes:
        if path == prefix or path.startswith(prefix + "/"):
            return prefix
    return None


def _make_dashboard_auth(serve_cfg: dict[str, Any] | None) -> Any:
    """Gate /api/dashboard/* behind serve.dashboard.key only (never accepts API or UI credentials)."""

    @web.middleware
    async def dashboard_auth(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        expected = dashboard_key() if serve_cfg is None else dashboard_key(serve_cfg)
        if not expected:
            raise web.HTTPNotFound()
        provided = request_secret_key(request)
        if not provided or not hmac.compare_digest(provided, expected):
            return web.json_response({"status": 401, "message": "Dashboard key is invalid."}, status=401)
        return await handler(request)

    return dashboard_auth


def _build_openapi_spec(routes: Sequence[tuple[str, str, Any, bool]]) -> dict[str, Any]:
    scratch = web.Application()
    sw = swagger_docs(scratch)
    for method, path, handler, _remote in routes:
        getattr(sw, f"add_{method.lower()}")(path, handler)
    return dict(sw.spec)


def _make_docs_subapp(
    routes: Sequence[tuple[str, str, Any, bool]],
    middlewares: Sequence[Any],
    shared_state: dict[str, Any],
) -> web.Application:
    docs_app = web.Application(middlewares=list(middlewares))
    docs_app.update(shared_state)
    docs_app.on_response_prepare.append(generic_server_header)
    spec_cache: dict[str, Any] = {}

    async def spec_handler(_request: web.Request) -> web.Response:
        if "spec" not in spec_cache:
            spec_cache["spec"] = _build_openapi_spec(routes)
        return web.json_response(spec_cache["spec"])

    async def ui_handler(_request: web.Request) -> web.Response:
        html = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>DownStream REST API {__version__}</title></head>"
            "<body><h1>DownStream REST API</h1>"
            "<p>OpenAPI specification: <a href='/api/docs/swagger.json'>/api/docs/swagger.json</a></p>"
            "</body></html>"
        )
        return web.Response(text=html, content_type="text/html")

    docs_app.router.add_get("", ui_handler)
    docs_app.router.add_get("/", ui_handler)
    docs_app.router.add_get("/swagger.json", spec_handler)
    return docs_app


def _parse_refresh_interval(raw_serve: dict[str, Any]) -> int:
    """Parse serve.services_refresh_interval safely without raising on non-numeric values."""
    val = raw_serve.get("services_refresh_interval", 0)
    if val in (None, ""):
        return 0
    if isinstance(val, bool):
        if val:
            log.warning("Ignoring invalid serve.services_refresh_interval: %r", val)
        return 0
    try:
        parsed = int(val)
    except (TypeError, ValueError, OverflowError):
        log.warning("Ignoring invalid serve.services_refresh_interval: %r", val)
        return 0
    return max(0, parsed)


def _resolve_device_paths(
    explicit: Sequence[Path] | None,
    configured: Any,
    folder: Path,
    pattern: str,
) -> list[Path]:
    if explicit is not None:
        return list(explicit)
    out: list[Path] = []
    seen: set[Path] = set()
    if isinstance(configured, (list, tuple)):
        for item in configured:
            p = Path(str(item)).expanduser()
            if not p.is_absolute():
                p = folder / p
            if p.is_file():
                resolved = p.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    out.append(p)
    if folder.is_dir():
        for p in sorted(folder.glob(pattern)):
            if p.is_file():
                resolved = p.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    out.append(p)
    return out


def create_app(
    *,
    ui_routes: Iterable[web.RouteDef],
    v1_routes: Iterable[web.RouteDef],
    ui_middlewares: Sequence[Any],
    v1_middlewares: Sequence[Any],
    ui_security_headers: Callable[[web.Request, web.StreamResponse], Awaitable[None]],
    ui_cleanup_ctx: Sequence[Any] = (),
    ui_on_startup: Sequence[Any] = (),
    serve_cfg: dict[str, Any] | None = None,
    no_key: bool = False,
    enable_docs: bool = True,
    enable_dashboard: bool | None = None,
    serve_widevine: bool | None = None,
    serve_playready: bool | None = None,
    wvd_devices: Sequence[Path] | None = None,
    prd_devices: Sequence[Path] | None = None,
    engine: Engine | None = None,
) -> web.Application:
    """Assemble the unified thin-root aiohttp Application with isolated sibling sub-apps."""
    raw_serve = dict(core_config_module.config.serve or {}) if serve_cfg is None else dict(serve_cfg)
    explicit_serve_cfg = serve_cfg is not None
    remote_only = bool(raw_serve.get("remote_only", False))
    startup_refresh_interval = _parse_refresh_interval(raw_serve)
    resolved_wvds = _resolve_device_paths(
        wvd_devices, raw_serve.get("devices"), core_config_module.config.directories.wvds, "*.wvd"
    )
    resolved_prds = _resolve_device_paths(
        prd_devices, raw_serve.get("playready_devices"), core_config_module.config.directories.prds, "*.prd"
    )
    widevine_enabled = (
        False
        if remote_only
        else (bool(resolved_wvds) if serve_widevine is None else (serve_widevine and bool(resolved_wvds)))
    )
    playready_enabled = (
        False
        if remote_only
        else (bool(resolved_prds) if serve_playready is None else (serve_playready and bool(resolved_prds)))
    )
    docs_enabled = enable_docs and not remote_only
    dashboard_mounted = enable_dashboard is not False
    dashboard_enabled = bool(dashboard_key(raw_serve)) if enable_dashboard is None else enable_dashboard

    _sync_serve_policy_fields(raw_serve, wvd_devices=resolved_wvds, prd_devices=resolved_prds)
    if not explicit_serve_cfg and isinstance(core_config_module.config.serve, dict):
        _sync_serve_policy_fields(core_config_module.config.serve, wvd_devices=resolved_wvds, prd_devices=resolved_prds)

    serve_runtime_cfg = _build_serve_config(
        serve_cfg=raw_serve,
        wvd_devices=resolved_wvds,
        prd_devices=resolved_prds,
        no_key=no_key,
    )
    relay_stop = RelayStop()
    resolved_engine: Engine = engine if engine is not None else get_default_engine()
    if isinstance(resolved_engine, EmbeddedEngine):
        resolved_engine.configure_hooks(relay_stop=relay_stop)
    shared_dl_state: dict[str, Any] = {
        "config": serve_runtime_cfg,
        "relay_stop": relay_stop,
        "debug_api": False,
        "engine": resolved_engine,
    }
    if engine is not None:
        shared_dl_state["_explicit_engine"] = resolved_engine

    dl_auth = _make_downloader_api_auth(no_key=no_key)
    dl_middlewares: list[Any] = [cors_middleware, no_5xx_middleware, stats_middleware, dl_auth]
    dl_cdm_middlewares: list[Any] = [cors_middleware, no_5xx_middleware, stats_middleware, cdm_log_middleware, dl_auth]
    widevine_middlewares: list[Any] = [
        cors_middleware,
        no_5xx_middleware,
        stats_middleware,
        cdm_log_middleware,
        _make_cdm_auth(no_key=no_key, is_playready=False),
    ]
    if widevine_enabled and not no_key:
        from pywidevine import serve as _pywidevine_auth_mod

        widevine_middlewares.append(_pywidevine_auth_mod.authentication)

    route_families: dict[Any, str] = {}

    def _family_for_request(request: web.Request) -> str | None:
        info = request.match_info
        if not isinstance(info, MatchInfoError):
            route = info.route
            resource = route.resource if route is not None else None
            if resource in route_families:
                return route_families[resource]
            return None
        # Method-not-allowed (e.g. OPTIONS preflight) on a root-registered resource: match resource by path.
        for resource, fam in route_families.items():
            matcher = getattr(resource, "_match", None)
            if callable(matcher):
                if matcher(request.path) is not None:
                    return fam
            elif resource.raw_match(request.path):
                return fam
        return None

    async def _root_response_prepare(request: web.Request, response: web.StreamResponse) -> None:
        if request.app is not root:
            return
        family = _family_for_request(request)
        if family == "ui":
            await ui_security_headers(request, response)
        elif family == "downloader_api":
            await generic_server_header(request, response)
        elif family is None and not request.path.startswith(("/api/", "/playready")):
            await ui_security_headers(request, response)

    @web.middleware
    async def family_dispatch(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        # Sub-apps own their own middleware chains; root never intercepts sub-app requests.
        if request.app is not root:
            return await handler(request)
        family = _family_for_request(request)
        if family == "ui":
            return await _run_middleware_chain(ui_middlewares, request, handler)
        if family == "downloader_api":
            return await _run_middleware_chain(dl_middlewares, request, handler)
        if family == "widevine_cdm":
            return await _run_middleware_chain(widevine_middlewares, request, handler)
        return await handler(request)

    root = web.Application(middlewares=[shared_compress, family_dispatch])
    root.on_response_prepare.append(_root_response_prepare)
    root.update(shared_dl_state)
    root["_route_families"] = route_families
    root["_ui_middlewares"] = tuple(ui_middlewares)
    root["_dl_middlewares"] = tuple(dl_middlewares)
    root["_subapp_families"] = {}
    root["_optional_features"] = {
        "docs": docs_enabled,
        "dashboard": dashboard_enabled,
        "widevine": widevine_enabled,
        "playready": playready_enabled,
        "remote_only": remote_only,
    }

    # 1. Root-level UI routes registered FIRST so exact paths like GET /api/session beat /api/session/* sub-apps.
    for route in root.add_routes(list(ui_routes)):
        route_families[route.resource] = "ui"

    # 2. Mount /api/v1 as an isolated sibling sub-app (X-Api-Key or UI cookie; NO CORS; preserves 5xx).
    v1_app = web.Application(middlewares=list(v1_middlewares))
    v1_app["_subapp_prefix"] = "/api/v1"
    v1_app["engine"] = resolved_engine
    v1_app.on_response_prepare.append(ui_security_headers)
    v1_defs = [
        web.RouteDef(rd.method, rd.path.removeprefix("/api/v1") or "/", rd.handler, rd.kwargs) for rd in v1_routes
    ]
    v1_app.add_routes(v1_defs)
    root.add_subapp("/api/v1", v1_app)
    root["_subapp_families"]["/api/v1"] = "v1"

    # 2. Mount Downloader REST prefix sub-apps (each isolated with CORS + no_5xx + X-Secret-Key).
    active_dl_routes = [entry for entry in ROUTES if not remote_only or entry[3]]
    grouped_dl: dict[str, list[tuple[str, str, Any]]] = {p: [] for p in DOWNLOADER_SUBAPP_PREFIXES}
    root_dl_routes: list[tuple[str, str, Any]] = []
    for method, path, handler, _remote in active_dl_routes:
        prefix = _match_prefix(path, DOWNLOADER_SUBAPP_PREFIXES)
        if prefix is not None:
            sub_path = path[len(prefix) :]
            grouped_dl[prefix].append((method, sub_path, handler))
        else:
            root_dl_routes.append((method, path, handler))

    for prefix, entries in grouped_dl.items():
        if not entries:
            continue
        sub_mw = dl_cdm_middlewares if prefix == "/api/cdm/devices" else dl_middlewares
        sub = web.Application(middlewares=list(sub_mw))
        sub.update(shared_dl_state)
        sub["_subapp_prefix"] = prefix
        sub.on_response_prepare.append(generic_server_header)
        for method, sub_path, handler in entries:
            sub.router.add_route(method, sub_path, handler)
        root.add_subapp(prefix, sub)
        root["_subapp_families"][prefix] = "downloader_api"

    dash_app: web.Application | None = None
    # 3. Optional /api/dashboard sibling sub-app (serve.dashboard.key; returns 404 when no key is configured).
    if dashboard_mounted:
        dash_app = web.Application(
            middlewares=[cors_middleware, no_5xx_middleware, stats_middleware, _make_dashboard_auth(raw_serve)]
        )
        dash_app.update(shared_dl_state)
        dash_prefix = DASHBOARD_PREFIX.rstrip("/")
        dash_app["_subapp_prefix"] = dash_prefix
        dash_app.on_response_prepare.append(generic_server_header)
        for method, path, handler, _remote in DASHBOARD_ROUTES:
            sub_path = path[len(dash_prefix) :] or "/"
            dash_app.router.add_route(method, sub_path, handler)
        root.add_subapp(dash_prefix, dash_app)
        root["_subapp_families"][dash_prefix] = "dashboard"

    # 4. Optional /api/docs sibling sub-app (Swagger UI + OpenAPI spec).
    if docs_enabled:
        docs_app = _make_docs_subapp(active_dl_routes, dl_middlewares, shared_dl_state)
        docs_app["_subapp_prefix"] = "/api/docs"
        root.add_subapp("/api/docs", docs_app)
        root["_subapp_families"]["/api/docs"] = "docs"

    # 5. Optional /playready sibling sub-app (PlayReady CDM endpoints).
    playready_app: web.Application | None = None
    if playready_enabled:
        from pyplayready.remote import serve as pyplayready_serve

        pr_middlewares: list[Any] = [
            cors_middleware,
            no_5xx_middleware,
            stats_middleware,
            cdm_log_middleware,
            _make_cdm_auth(no_key=no_key, is_playready=True),
        ]
        if not no_key:

            @web.middleware
            async def _playready_auth(
                request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
            ) -> web.StreamResponse:
                if request.path in ("/playready", "/playready/"):
                    return await handler(request)
                return await pyplayready_serve.authentication(request, handler)

            pr_middlewares.append(_playready_auth)
        playready_app = web.Application(middlewares=pr_middlewares)
        playready_app["_subapp_prefix"] = "/playready"
        playready_app["config"] = {
            "devices": [str(p) for p in resolved_prds],
            "users": {
                k: {"devices": v.get("playready_devices", []), "username": v.get("username", "api_user")}
                for k, v in serve_runtime_cfg["users"].items()
            },
        }
        playready_app.on_startup.append(pyplayready_serve._startup)
        playready_app.on_cleanup.append(pyplayready_serve._cleanup)

        async def _playready_ping(_request: web.Request) -> web.Response:
            return web.json_response({"message": "OK"})

        playready_app.router.add_route("*", "", _playready_ping)
        playready_app.add_routes(pyplayready_serve.routes)
        root.add_subapp("/playready", playready_app)
        root["_subapp_families"]["/playready"] = "playready_cdm"
        root["playready_app"] = playready_app
        if dash_app is not None:
            dash_app["playready_app"] = playready_app

    # 7. Root-level single-segment Downloader REST routes (/api/health, /api/services, /api/download, /api/config, ...).
    for method, path, handler in root_dl_routes:
        route = root.router.add_route(method, path, handler)
        route_families[route.resource] = "downloader_api"

    # 8. Optional Widevine CDM routes (GET / filtered out so UI / is never shadowed; {device} regex guards prefixes).
    if widevine_enabled:
        from pywidevine import serve as pywidevine_serve

        root.on_startup.append(pywidevine_serve._startup)
        root.on_cleanup.append(pywidevine_serve._cleanup)
        for route_def in pywidevine_serve.routes:
            if not isinstance(route_def, web.RouteDef):
                continue
            if route_def.path == "/":
                continue
            guarded_path = route_def.path.replace("{device}", f"{{device:{WIDEVINE_DEVICE_PATTERN}}}")
            for route in root.add_routes(
                [web.RouteDef(route_def.method, guarded_path, route_def.handler, route_def.kwargs)]
            ):
                route_families[route.resource] = "widevine_cdm"

    # Check whether a candidate config changes startup-only mount topology before applying it.
    def _check_reload_topology(candidate_config: Any | None = None) -> list[str]:
        if explicit_serve_cfg:
            return []
        cfg_obj = core_config_module.config if candidate_config is None else candidate_config
        fresh_raw = dict(cfg_obj.serve or {})
        reasons: list[str] = []
        if bool(fresh_raw.get("remote_only", False)) != remote_only:
            reasons.append("serve.remote_only")
        if _parse_refresh_interval(fresh_raw) != startup_refresh_interval:
            reasons.append("serve.services_refresh_interval")
        if startup_refresh_interval > 0 and "service_refresh_task" not in root:
            from downstream.downloader.core.service_repo import is_repo_spec

            raw_dirs = cfg_obj.directories.services
            dirs_list = raw_dirs if isinstance(raw_dirs, list) else [raw_dirs]
            if any(isinstance(entry, str) and is_repo_spec(entry) for entry in dirs_list):
                reasons.append("directories.services (periodic git repo refresh task)")
        if not dashboard_mounted and dashboard_key(fresh_raw):
            reasons.append("serve.dashboard.key")
        if not remote_only:
            cand_wvds = _resolve_device_paths(wvd_devices, fresh_raw.get("devices"), cfg_obj.directories.wvds, "*.wvd")
            cand_prds = _resolve_device_paths(
                prd_devices, fresh_raw.get("playready_devices"), cfg_obj.directories.prds, "*.prd"
            )
            if serve_widevine is not False and cand_wvds and not widevine_enabled:
                reasons.append("Widevine CDM endpoints (first WVD device added)")
            if serve_playready is not False and cand_prds and not playready_enabled:
                reasons.append("PlayReady CDM endpoints (first PRD device added)")
        return reasons

    # Live in-process config reload callback (must run on the server event loop).
    def _reload_serve_config() -> None:
        fresh_raw = dict(core_config_module.config.serve or {}) if not explicit_serve_cfg else dict(raw_serve)
        for stale_key in set(raw_serve) - set(fresh_raw):
            raw_serve.pop(stale_key, None)
        raw_serve.update(fresh_raw)
        fresh_wvds = _resolve_device_paths(
            wvd_devices, raw_serve.get("devices"), core_config_module.config.directories.wvds, "*.wvd"
        )
        fresh_prds = _resolve_device_paths(
            prd_devices, raw_serve.get("playready_devices"), core_config_module.config.directories.prds, "*.prd"
        )
        _sync_serve_policy_fields(raw_serve, wvd_devices=fresh_wvds, prd_devices=fresh_prds)
        if not explicit_serve_cfg and isinstance(core_config_module.config.serve, dict):
            _sync_serve_policy_fields(core_config_module.config.serve, wvd_devices=fresh_wvds, prd_devices=fresh_prds)
        fresh_cfg = _build_serve_config(
            serve_cfg=raw_serve,
            wvd_devices=fresh_wvds,
            prd_devices=fresh_prds,
            no_key=no_key,
        )
        # Preserve pywidevine/pyplayready post-_startup {stem: Path} device dict format without clearing keys mid-flight.
        if isinstance(serve_runtime_cfg.get("devices"), dict):
            fresh_cfg["devices"] = {p.stem: p for p in fresh_wvds}
        serve_runtime_cfg.update(fresh_cfg)
        root["_optional_features"]["dashboard"] = dashboard_mounted and bool(dashboard_key(raw_serve))
        if playready_app is not None:
            pr_cfg = playready_app["config"]
            pr_cfg["devices"] = (
                {p.stem: p for p in fresh_prds}
                if isinstance(pr_cfg.get("devices"), dict)
                else [str(p) for p in fresh_prds]
            )
            pr_cfg["users"] = {
                k: {"devices": v.get("playready_devices", []), "username": v.get("username", "api_user")}
                for k, v in serve_runtime_cfg["users"].items()
            }

    root["_check_reload_topology"] = _check_reload_topology
    root["_reload_serve_config"] = _reload_serve_config
    if isinstance(resolved_engine, EmbeddedEngine):
        resolved_engine.configure_hooks(
            relay_stop=relay_stop,
            check_reload_topology=_check_reload_topology,
            reload_serve_config=_reload_serve_config,
        )

    # 9. Shared lifecycle hooks on the unified root app.
    async def _service_refresh_loop(interval: int) -> None:
        from downstream.downloader.core.api.download_manager import busy_services, schedule_pending_reload

        while True:
            await asyncio.sleep(interval)
            try:
                applied = await asyncio.to_thread(services_module.apply_pending, busy_services())
                if applied:
                    log.info("Services reloaded: %s", ", ".join(applied))
                    publish_service_event("applied", applied)
                repos = await asyncio.to_thread(services_module.refresh_and_reload, busy_services())
                for repo in repos:
                    if repo["changes"]:
                        log.info("Services refreshed %s: %s", repo["spec"], ", ".join(repo["changes"]))
                    if repo["deferred"]:
                        log.info(
                            "Services staged until their jobs and sessions finish: %s",
                            ", ".join(repo["deferred"]),
                        )
                    for err in repo["load_errors"]:
                        log.error("Service reload failed: %s", err)
                publish_refresh_events(repos)
                schedule_pending_reload()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Service refresh failed")

    prev_engines: dict[str, Any] = {}

    async def _engine_startup(app: web.Application) -> None:
        import os

        from downstream.downloader.core.api.stats import stats

        loop = asyncio.get_running_loop()
        if engine is not None:
            # Import before set_default_engine so a cold import captures the prior default Engine, not resolved_engine.
            from downstream.web import sync as sonarr_sync

            prev_engines["default"] = set_default_engine(resolved_engine)
            prev_engines["sync"] = sonarr_sync.set_engine(resolved_engine)
        else:
            prev_engines["default"] = set_default_engine(resolved_engine)
        get_default_loop_bridge().bind(loop)
        _attach_ring_logger()
        from downstream.downloader.commands.serve import _MaskAccessKey

        access_logger = logging.getLogger("aiohttp.access")
        if not any(isinstance(f, _MaskAccessKey) for f in access_logger.filters):
            access_logger.addFilter(_MaskAccessKey())
        stats.mode = "remote_only" if remote_only else "full"
        stats.host = os.environ.get("HOST", "0.0.0.0")  # nosec B104 - telemetry display of listener address
        try:
            stats.port = int(os.environ.get("PORT", "8788"))
        except ValueError:
            stats.port = 8788
        if dash_app is not None and "cdms" in app:
            dash_app["cdms"] = app["cdms"]
        warn_deprecated_env()
        services_module.load_all()
        services_module.log_load_issues()
        services_module.record_loaded_commits()
        if startup_refresh_interval > 0 and services_module.repo_specs():
            app["service_refresh_task"] = asyncio.create_task(_service_refresh_loop(startup_refresh_interval))
            log.info("Service repos refresh every %ss", startup_refresh_interval)
        await get_session_store().start_cleanup_loop()
        await get_download_manager().start_workers()

    async def _engine_shutdown(app: web.Application) -> None:
        from downstream.downloader.core.tunnel import keep_tunnels_readable

        task = app.pop("service_refresh_task", None)
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        with keep_tunnels_readable():
            await get_session_store().close()
        await close_tunnels(app)
        await close_channels(app)
        await end_remote_pool(app)
        await shutdown_download_manager(app)
        await close_event_streams(app)

    async def _engine_cleanup(app: web.Application) -> None:
        await close_remote_pool(app)
        if "sync" in prev_engines:
            from downstream.web import sync as sonarr_sync

            if sonarr_sync.async_engine() is resolved_engine:
                sonarr_sync.set_engine(prev_engines.pop("sync"))
        if "default" in prev_engines and get_default_engine() is resolved_engine:
            set_default_engine(prev_engines.pop("default"))
        get_default_loop_bridge().unbind(asyncio.get_running_loop())

    root.on_startup.append(_engine_startup)
    for hook in ui_on_startup:
        root.on_startup.append(hook)
    for ctx in ui_cleanup_ctx:
        root.cleanup_ctx.append(ctx)
    root.on_shutdown.append(_engine_shutdown)
    root.on_cleanup.append(_engine_cleanup)

    return root

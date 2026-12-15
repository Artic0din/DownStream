"""Unified single-process aiohttp server combining DownStream's web UI and external REST APIs.

Thin adapter over :class:`downstream.downloader.core.server_runtime.ServerRuntime`:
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

import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.web_urldispatcher import MatchInfoError

from downstream.downloader.core import __version__
from downstream.downloader.core.api import cors_middleware, no_5xx_middleware
from downstream.downloader.core.api.http import DASHBOARD_PREFIX, generic_server_header
from downstream.downloader.core.api.openapi import build_openapi_spec
from downstream.downloader.core.api.routes import DASHBOARD_ROUTES, ROUTES
from downstream.downloader.core.api.stats import cdm_log_middleware, stats_middleware
from downstream.downloader.core.engine import Engine, get_default_engine
from downstream.downloader.core.server_runtime import (
    WIDEVINE_DEVICE_PATTERN,
    ServerRuntime,
    ServerRuntimeOptions,
    make_api_auth_middleware,
    make_cdm_auth_middleware,
    make_dashboard_auth_middleware,
    mount_playready_subapp,
    mount_widevine_routes,
)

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

__all__ = (
    "COMPRESSED",
    "DOWNLOADER_SUBAPP_PREFIXES",
    "WIDEVINE_DEVICE_PATTERN",
    "create_app",
    "shared_compress",
)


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


def _build_openapi_spec(routes: Sequence[tuple[str, str, Any, bool]]) -> dict[str, Any]:
    return build_openapi_spec(routes)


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


def _bind_web_sync_engine(bound_engine: Engine) -> Callable[[], None]:
    # Import before set_default_engine so a cold import captures the prior default Engine.
    from downstream.web import sync as sonarr_sync

    prev_sync_engine = sonarr_sync.set_engine(bound_engine)

    def _unbind() -> None:
        if sonarr_sync.async_engine() is bound_engine:
            sonarr_sync.set_engine(prev_sync_engine)

    return _unbind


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
    coordinator: Any | None = None,
    app_engine: Engine | None = None,
) -> web.Application:
    """Assemble the unified thin-root aiohttp Application with isolated sibling sub-apps."""
    runtime = ServerRuntime(
        ServerRuntimeOptions(
            no_key=no_key,
            require_api_secret=False,
            validate_server_accounts=True,
            strict_devices=False,
            serve_widevine=serve_widevine,
            serve_playready=serve_playready,
            enable_docs=enable_docs,
            enable_dashboard=enable_dashboard,
            explicit_serve_cfg=serve_cfg,
            explicit_wvd_devices=tuple(Path(p) for p in wvd_devices) if wvd_devices is not None else None,
            explicit_prd_devices=tuple(Path(p) for p in prd_devices) if prd_devices is not None else None,
        ),
        logger=log,
        strict_startup=False,
    )

    resolved_engine: Engine = engine if engine is not None else get_default_engine()
    shared_dl_state: dict[str, Any] = {
        "config": runtime.serve_config,
        "relay_stop": runtime.relay_stop,
        "debug_api": False,
        "engine": resolved_engine,
        "server_runtime": runtime,
    }
    if engine is not None:
        shared_dl_state["_explicit_engine"] = resolved_engine

    dl_auth = make_api_auth_middleware(no_key=no_key)
    dl_middlewares: list[Any] = [cors_middleware, no_5xx_middleware, stats_middleware, dl_auth]
    dl_cdm_middlewares: list[Any] = [cors_middleware, no_5xx_middleware, stats_middleware, cdm_log_middleware, dl_auth]
    widevine_middlewares: list[Any] = [
        cors_middleware,
        no_5xx_middleware,
        stats_middleware,
        cdm_log_middleware,
        make_cdm_auth_middleware(no_key=no_key, is_playready=False),
    ]
    if runtime.widevine_enabled and not no_key:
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
    mounted_apps: list[web.Application] = [root]
    root.on_response_prepare.append(_root_response_prepare)
    root.update(shared_dl_state)
    root["_route_families"] = route_families
    root["_ui_middlewares"] = tuple(ui_middlewares)
    root["_dl_middlewares"] = tuple(dl_middlewares)
    root["_subapp_families"] = {}
    root["_optional_features"] = {
        "docs": runtime.docs_enabled,
        "dashboard": runtime.dashboard_enabled,
        "widevine": runtime.widevine_enabled,
        "playready": runtime.playready_enabled,
        "remote_only": runtime.remote_only,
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
    mounted_apps.append(v1_app)
    root["_subapp_families"]["/api/v1"] = "v1"

    # 3. Mount Downloader REST prefix sub-apps (each isolated with CORS + no_5xx + X-Secret-Key).
    active_dl_routes = [entry for entry in ROUTES if not runtime.remote_only or entry[3]]
    grouped_dl: dict[str, list[tuple[str, str, Any]]] = {p: [] for p in DOWNLOADER_SUBAPP_PREFIXES}
    root_dl_routes: list[tuple[str, str, Any]] = []
    for method, path, handler, _remote in active_dl_routes:
        prefix = _match_prefix(path, DOWNLOADER_SUBAPP_PREFIXES)
        if prefix is not None:
            grouped_dl[prefix].append((method, path[len(prefix) :], handler))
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
        mounted_apps.append(sub)
        root["_subapp_families"][prefix] = "downloader_api"

    # 4. Optional /api/dashboard sibling sub-app (serve.dashboard.key; returns 404 when no key is configured).
    dash_app: web.Application | None = None
    if runtime.dashboard_mounted:
        dash_app = web.Application(
            middlewares=[
                cors_middleware,
                no_5xx_middleware,
                stats_middleware,
                make_dashboard_auth_middleware(runtime.raw_serve),
            ]
        )
        dash_app.update(shared_dl_state)
        dash_prefix = DASHBOARD_PREFIX.rstrip("/")
        dash_app["_subapp_prefix"] = dash_prefix
        dash_app.on_response_prepare.append(generic_server_header)
        for method, path, handler, _remote in DASHBOARD_ROUTES:
            dash_app.router.add_route(method, path[len(dash_prefix) :] or "/", handler)
        root.add_subapp(dash_prefix, dash_app)
        mounted_apps.append(dash_app)
        root["_subapp_families"][dash_prefix] = "dashboard"

    # 5. Optional /api/docs sibling sub-app (Swagger UI + OpenAPI spec).
    if runtime.docs_enabled:
        docs_app = _make_docs_subapp(active_dl_routes, dl_middlewares, shared_dl_state)
        docs_app["_subapp_prefix"] = "/api/docs"
        root.add_subapp("/api/docs", docs_app)
        mounted_apps.append(docs_app)
        root["_subapp_families"]["/api/docs"] = "docs"

    # 6. Optional /playready sibling sub-app (PlayReady CDM endpoints).
    playready_app: web.Application | None = None
    if runtime.playready_enabled:
        playready_app = mount_playready_subapp(root, runtime.playready_config, no_key=no_key, isolated=True)
        if playready_app is not None:
            mounted_apps.append(playready_app)
        root["_subapp_families"]["/playready"] = "playready_cdm"

    # 7. Root-level single-segment Downloader REST routes (/api/health, /api/services, /api/download, /api/config, ...).
    for method, path, handler in root_dl_routes:
        route = root.router.add_route(method, path, handler)
        route_families[route.resource] = "downloader_api"

    # 8. Optional Widevine CDM routes (GET / excluded; {device} regex guards UI/API prefixes).
    if runtime.widevine_enabled:
        for route in mount_widevine_routes(root, guard_ui_prefixes=True):
            route_families[route.resource] = "widevine_cdm"

    # 9. Bind shared ServerRuntime, Engine hooks, and unified lifecycle.
    runtime.attach(
        root,
        playready_app=playready_app,
        dashboard_app=dash_app,
        widevine_mounted=runtime.widevine_enabled,
        playready_mounted=playready_app is not None,
        dashboard_mounted=runtime.dashboard_mounted,
        engine=resolved_engine,
    )
    runtime.install_unified_lifecycle(
        root,
        engine=resolved_engine,
        on_engine_bind=_bind_web_sync_engine if engine is not None else None,
        ui_on_startup=ui_on_startup,
        ui_cleanup_ctx=ui_cleanup_ctx,
        logger=log,
    )
    scoped_engine = app_engine if app_engine is not None else (resolved_engine if engine is not None else None)
    for target in mounted_apps:
        if coordinator is not None:
            target["_coordinator"] = coordinator
        if scoped_engine is not None:
            target["_explicit_engine"] = scoped_engine
            target["engine"] = scoped_engine
    return root

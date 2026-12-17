"""Resolution-based Route & Auth Matrix tests for the unified single-process DownStream server.

Verifies every Phase 4 architectural contract:
1. Thin root app with zero auth/CORS/CSRF/no_5xx middleware at root.
2. Exhaustive recursive resolution of every root route and every PrefixedSubAppResource
   (including Widevine /{device}/*, PlayReady /playready/*, /api/v1/*, Downloader REST /api/*,
   /api/ui/*, /api/dashboard/*, and /api/docs/*) proving zero route collisions or shadowing.
3. Exact middleware family isolation, valid/wrong key handling, cross-family credential rejection,
   UI cookie auth + CSRF, absent CORS on UI & /api/v1/* vs present CORS on downloader REST,
   5xx preservation on UI vs no_5xx on downloader REST, and enabled/disabled optional features.
"""

from __future__ import annotations

import importlib
import re
import secrets
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from aiohttp.web_urldispatcher import MatchInfoError, PrefixedSubAppResource

from downstream.downloader.core.api import cors_middleware, no_5xx_middleware
from downstream.server import create_app, shared_compress

_PARAM_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::([^}]+))?\}")


def _sample_value(name: str, pattern: str | None = None) -> str:
    if pattern:
        if "|" in pattern and not any(ch in pattern for ch in ("(", "\\", "[")):
            return pattern.split("|", 1)[0]
        if r"\d" in pattern:
            return "12345"
    lower = name.lower()
    if lower in ("id", "series_id", "episode_id", "tvdb_id", "tvdb", "tmdb_id"):
        return "12345"
    if lower == "device":
        return "my_l3_device"
    if lower == "service":
        return "NF"
    if lower == "job_id":
        return "job-abc-123"
    if lower == "session_id":
        return "sess-abc-123"
    if lower == "path":
        return "sample/file.txt"
    if lower == "name":
        return "downstream-2026-01-01-0000.yaml"
    return f"sample-{lower}"


_NAMED_GROUP_RE = re.compile(r"\(\?P<([A-Za-z_][A-Za-z0-9_]*)>([^)]+)\)")


def _sample_path(canonical: str, resource: Any = None) -> str:
    patterns: dict[str, str] = {}
    res_pat = getattr(resource, "_pattern", None)
    if res_pat is not None:
        for m in _NAMED_GROUP_RE.finditer(res_pat.pattern):
            patterns[m.group(1)] = m.group(2)
    return _PARAM_RE.sub(lambda m: _sample_value(m.group(1), m.group(2) or patterns.get(m.group(1))), canonical)


def _iter_all_routes(app: web.Application, prefix: str = "") -> list[dict[str, Any]]:
    """Recursively enumerate every registered route across root and all PrefixedSubAppResources."""
    found: list[dict[str, Any]] = []
    for resource in app.router.resources():
        if isinstance(resource, PrefixedSubAppResource):
            sub_app = resource._app
            sub_prefix = prefix + resource._prefix
            found.extend(_iter_all_routes(sub_app, sub_prefix))
            continue
        canonical = resource.canonical
        if prefix and not canonical.startswith(prefix):
            canonical = prefix + canonical
        for route in resource:
            if route.method in ("HEAD",):
                continue
            found.append(
                {
                    "method": "GET" if route.method == "*" else route.method,
                    "raw_method": route.method,
                    "canonical": canonical,
                    "handler": route.handler,
                    "resource": resource,
                    "app": app,
                    "prefix": prefix,
                }
            )
    return found


def _reload_web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    import downstream.web.sync as sync_mod
    import downstream.web.web as web_mod

    importlib.reload(sync_mod)
    return importlib.reload(web_mod)


def _build_unified_app(
    web_mod: Any,
    tmp_path: Path,
    *,
    api_secret: str = "dl-secret-key-matrix",
    dashboard_key_val: str | None = None,
    enable_docs: bool = False,
    enable_widevine: bool = False,
    enable_playready: bool = False,
) -> web.Application:
    wvd_paths: list[Path] = []
    prd_paths: list[Path] = []
    if enable_widevine:
        wvd_dir = tmp_path / "WVDs"
        wvd_dir.mkdir(exist_ok=True)
        wvd_file = wvd_dir / "my_l3_device.wvd"
        wvd_file.write_bytes(b"WVD\x02\x02\x01" + b"\x00" * 40)
        wvd_paths.append(wvd_file)
    if enable_playready:
        prd_dir = tmp_path / "PRDs"
        prd_dir.mkdir(exist_ok=True)
        prd_file = prd_dir / "my_pr_device.prd"
        prd_file.write_bytes(b"PRD" + b"\x00" * 40)
        prd_paths.append(prd_file)

    serve_cfg: dict[str, Any] = {"api_secret": api_secret}
    if dashboard_key_val:
        serve_cfg["dashboard"] = {"key": dashboard_key_val}

    return create_app(
        ui_routes=web_mod.UI_ROUTES,
        v1_routes=web_mod.V1_ROUTES,
        ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        ui_security_headers=web_mod.security_headers,
        serve_cfg=serve_cfg,
        enable_docs=enable_docs,
        enable_dashboard=bool(dashboard_key_val),
        serve_widevine=enable_widevine,
        serve_playready=enable_playready,
        wvd_devices=wvd_paths,
        prd_devices=prd_paths,
    )


async def test_thin_root_and_exhaustive_route_resolution_no_shadowing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Every route across root + all sibling sub-apps resolves to its exact handler with zero shadowing."""
    web_mod = _reload_web(tmp_path, monkeypatch)
    app = _build_unified_app(
        web_mod,
        tmp_path,
        dashboard_key_val="dash-secret-key",
        enable_docs=True,
        enable_widevine=True,
        enable_playready=True,
    )

    # 1. Thin root middleware contract: ONLY shared_compress and family_dispatch at root.
    root_mw_names = [mw.__name__ for mw in app.middlewares]
    assert root_mw_names == ["shared_compress", "family_dispatch"]
    assert shared_compress in app.middlewares
    assert cors_middleware not in app.middlewares
    assert no_5xx_middleware not in app.middlewares
    assert web_mod.same_origin_only not in app.middlewares
    assert web_mod.password_required not in app.middlewares

    # 2. Verify every sub-app's middleware isolation.
    subapps: dict[str, web.Application] = {}
    for res in app.router.resources():
        if isinstance(res, PrefixedSubAppResource):
            subapps[res._prefix] = res._app

    assert "/api/v1" in subapps
    assert web_mod.same_origin_only in subapps["/api/v1"].middlewares
    assert web_mod.password_required in subapps["/api/v1"].middlewares
    assert cors_middleware not in subapps["/api/v1"].middlewares
    assert no_5xx_middleware not in subapps["/api/v1"].middlewares

    for dl_prefix in ("/api/download/jobs", "/api/session", "/api/cdm/devices", "/api/env", "/api/docs"):
        assert dl_prefix in subapps, f"Missing expected sub-app {dl_prefix}"
        mws = list(subapps[dl_prefix].middlewares)
        assert cors_middleware in mws
        assert no_5xx_middleware in mws
        assert web_mod.same_origin_only not in mws
        assert web_mod.password_required not in mws

    # 3. Exhaustive resolution of every route in root + all sub-apps via app.router.resolve().
    all_routes = _iter_all_routes(app)
    assert len(all_routes) >= 120, f"Expected full route table, got {len(all_routes)}"

    resolved_count = 0
    for entry in all_routes:
        sample = _sample_path(entry["canonical"], entry["resource"])
        req = make_mocked_request(entry["method"], sample, app=app)
        match_info = await app.router.resolve(req)
        assert not isinstance(match_info, MatchInfoError), (
            f"Route {entry['method']} {entry['canonical']} (sample {sample}) failed to resolve: {match_info}"
        )
        assert match_info.handler is entry["handler"], (
            f"Route shadowing detected for {entry['method']} {entry['canonical']} (sample {sample}): "
            f"expected {entry['handler']}, resolved to {match_info.handler}"
        )
        resolved_count += 1

    assert resolved_count == len(all_routes)

    # 4. Specifically verify former colliding paths & Widevine /{device}/* guards never shadow UI/API.
    dist_assets = web_mod.dist_assets()
    sample_js = next(p for p in sorted(dist_assets) if p.endswith(".js"))
    sample_css = next(p for p in sorted(dist_assets) if p.endswith(".css"))
    for method, path, expected_family in (
        ("GET", "/", "ui"),
        ("GET", "/health", "ui"),
        ("GET", sample_js, "ui"),
        ("GET", sample_css, "ui"),
        ("GET", "/assets/open", "ui"),
        ("GET", "/api/session", "ui"),
        ("GET", "/api/ui/health", "ui"),
        ("GET", "/api/ui/config", "ui"),
        ("POST", "/api/ui/download", "ui"),
        ("GET", "/api/health", "downloader_api"),
        ("GET", "/api/config", "downloader_api"),
        ("POST", "/api/download", "downloader_api"),
        ("GET", "/my_l3_device/open", "widevine_cdm"),
    ):
        req = make_mocked_request(method, path, app=app)
        match_info = await app.router.resolve(req)
        assert not isinstance(match_info, MatchInfoError), f"{method} {path} did not resolve"
        if match_info.route and match_info.route.resource in app["_route_families"]:
            assert app["_route_families"][match_info.route.resource] == expected_family, (
                f"{method} {path} routed to wrong family"
            )

    # Widevine /{device}/open must never capture /assets/open (even on POST where /assets/{asset} is GET-only).
    post_assets_open = await app.router.resolve(make_mocked_request("POST", "/assets/open", app=app))
    assert isinstance(post_assets_open, MatchInfoError), (
        f"POST /assets/open must not match Widevine /{{device}}/open, got {post_assets_open}"
    )


async def test_cross_family_auth_cors_csrf_and_5xx_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify valid/wrong keys, cross-family rejection, UI cookie + CSRF, CORS split, and UI 5xx preservation."""
    web_mod = _reload_web(tmp_path, monkeypatch)
    password = secrets.token_hex(12)
    web_mod.write_config(
        {
            **web_mod.read_config(),
            "auth": {
                "password": web_mod.hash_password(password),
                "secret": "session-secret-matrix",
            },
        }
    )

    dl_secret = "dl-secret-key-only"
    dash_secret = "dash-secret-key-only"
    app = _build_unified_app(
        web_mod,
        tmp_path,
        api_secret=dl_secret,
        dashboard_key_val=dash_secret,
        enable_docs=True,
    )

    async def boom_ui(_request: web.Request) -> web.Response:
        raise RuntimeError("simulated ui unhandled failure")

    # Mount one synthetic UI test route on root with family="ui" to verify 5xx preservation.
    boom_route = app.router.add_get("/api/ui/_boom_test", boom_ui)
    app["_route_families"][boom_route.resource] = "ui"

    # Patch one downloader REST handler to raise RuntimeError to verify no_5xx rewrites to 422.
    async def boom_dl(_request: web.Request) -> web.Response:
        raise RuntimeError("simulated downloader unhandled failure")

    dl_boom_route = app.router.add_get("/api/_dl_boom_test", boom_dl)
    app["_route_families"][dl_boom_route.resource] = "downloader_api"

    async with TestClient(TestServer(app)) as browser, TestClient(TestServer(app)) as api_client:
        # Log in browser session and mint a /api/v1 X-Api-Key.
        r_login = await browser.post(
            "/api/login",
            json={"password": password},
            headers={"X-DownStream": "1"},
        )
        assert r_login.status == 200
        r_key = await browser.post(
            "/api/api-key/new",
            json={"password": password},
            headers={"X-DownStream": "1"},
        )
        assert r_key.status == 200
        v1_key = (await r_key.json())["key"]

        # A. Valid vs wrong credentials per family.
        assert (await api_client.get("/api/v1/status", headers={"X-Api-Key": v1_key})).status == 200
        assert (await api_client.get("/api/v1/status", headers={"X-Api-Key": "wrong"})).status == 401
        assert (await api_client.get("/api/health", headers={"X-Secret-Key": dl_secret})).status == 200
        assert (await api_client.get("/api/health", headers={"X-Secret-Key": "wrong"})).status == 401
        assert (await api_client.get("/api/download/jobs", headers={"X-Secret-Key": dl_secret})).status == 200
        assert (await api_client.get("/api/download/jobs", headers={"X-Secret-Key": "wrong"})).status == 401
        assert (await api_client.get("/api/dashboard/status", headers={"X-Secret-Key": dash_secret})).status == 200
        assert (await api_client.get("/api/dashboard/status", headers={"X-Secret-Key": dl_secret})).status == 401
        assert (await api_client.get("/api/dashboard/status", headers={"X-Secret-Key": "wrong"})).status == 401

        # B. Cross-family credential rejection.
        # Downloader X-Secret-Key rejected on /api/v1/* and UI.
        assert (await api_client.get("/api/v1/status", headers={"X-Secret-Key": dl_secret})).status == 401
        assert (await api_client.get("/api/state", headers={"X-Secret-Key": dl_secret})).status == 401
        # /api/v1 X-Api-Key rejected on Downloader REST and UI.
        assert (await api_client.get("/api/health", headers={"X-Api-Key": v1_key})).status == 401
        assert (await api_client.get("/api/download/jobs", headers={"X-Api-Key": v1_key})).status == 401
        assert (await api_client.get("/api/state", headers={"X-Api-Key": v1_key})).status == 401
        # Logged-in UI cookie rejected on Downloader REST and Dashboard.
        assert (await browser.get("/api/health")).status == 401
        assert (await browser.get("/api/download/jobs")).status == 401
        assert (await browser.get("/api/dashboard/status")).status == 401

        # C. CSRF (same_origin_only) applies to UI mutations, NEVER blocks Downloader REST.
        assert (await browser.post("/api/ui/config", json={})).status == 403
        assert (await browser.post("/api/workers/test", json={"url": "http://127.0.0.1:8786"})).status == 403
        assert (
            await api_client.post(
                "/api/workers/test", json={}, headers={"X-Secret-Key": dl_secret, "X-DownStream": "1"}
            )
        ).status == 401
        assert (
            await api_client.post("/api/workers/test", json={}, headers={"X-Api-Key": v1_key, "X-DownStream": "1"})
        ).status == 401
        # Downloader POST with X-Secret-Key and NO X-DownStream header reaches the handler (not 403 CSRF).
        r_dl_post = await api_client.post(
            "/api/search",
            json={},
            headers={"X-Secret-Key": dl_secret},
        )
        assert r_dl_post.status != 403

        # D. CORS absent on UI and /api/v1/*, restricted on Downloader REST (no wildcard for evil origins).
        origin = {"Origin": "https://evil.example"}
        local_origin = {"Origin": "http://localhost:3000"}
        r_ui_home = await browser.get("/", headers=origin)
        assert "Access-Control-Allow-Origin" not in r_ui_home.headers
        assert r_ui_home.headers.get("X-Frame-Options") == "DENY"

        r_ui_health = await browser.get("/api/ui/health", headers=origin)
        assert "Access-Control-Allow-Origin" not in r_ui_health.headers

        r_v1 = await api_client.get("/api/v1/status", headers={"X-Api-Key": v1_key, **origin})
        assert "Access-Control-Allow-Origin" not in r_v1.headers
        assert r_v1.headers.get("X-Frame-Options") == "DENY"

        r_dl_evil = await api_client.get("/api/health", headers={"X-Secret-Key": dl_secret, **origin})
        assert r_dl_evil.status == 200
        assert "Access-Control-Allow-Origin" not in r_dl_evil.headers

        r_dl_local = await api_client.get("/api/health", headers={"X-Secret-Key": dl_secret, **local_origin})
        assert r_dl_local.status == 200
        assert r_dl_local.headers.get("Access-Control-Allow-Origin") == "http://localhost:3000"

        # E. 5xx preserved on UI routes; no_5xx_middleware rewrites 5xx -> 422 on Downloader REST.
        r_ui_500 = await browser.get("/api/ui/_boom_test")
        assert r_ui_500.status == 500
        r_dl_422 = await api_client.get("/api/_dl_boom_test", headers={"X-Secret-Key": dl_secret})
        assert r_dl_422.status == 422


async def test_optional_routes_disabled_vs_enabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Optional /api/docs/, /api/dashboard/*, Widevine /{device}/*, and /playready return 404 when disabled."""
    web_mod = _reload_web(tmp_path, monkeypatch)
    dl_secret = "dl-secret-optional"

    disabled_app = _build_unified_app(
        web_mod,
        tmp_path,
        api_secret=dl_secret,
        dashboard_key_val=None,
        enable_docs=False,
        enable_widevine=False,
        enable_playready=False,
    )
    async with TestClient(TestServer(disabled_app)) as client:
        hdr = {"X-Secret-Key": dl_secret}
        assert (await client.get("/api/docs/", headers=hdr)).status == 404
        assert (await client.get("/api/dashboard/status", headers=hdr)).status == 404
        assert (await client.get("/my_l3_device/open", headers=hdr)).status == 404
        assert (await client.get("/playready", headers=hdr)).status == 404
        # Core UI & Downloader REST still mounted.
        assert (await client.get("/health")).status == 200
        assert (await client.get("/api/health", headers=hdr)).status == 200

    enabled_app = _build_unified_app(
        web_mod,
        tmp_path,
        api_secret=dl_secret,
        dashboard_key_val="dash-key-opt",
        enable_docs=True,
        enable_widevine=False,  # avoid needing valid cryptographic WVD bytes on startup
        enable_playready=False,
    )
    async with TestClient(TestServer(enabled_app)) as client:
        assert (await client.get("/api/docs/swagger.json", headers={"X-Secret-Key": dl_secret})).status == 200
        assert (await client.get("/api/docs/swagger.json")).status == 401
        assert (await client.get("/api/dashboard/status", headers={"X-Secret-Key": "dash-key-opt"})).status == 200
        assert (await client.get("/api/dashboard/status")).status == 401

        # Sub-app 404/405 without X-Secret-Key must never crash into 422 (request_secret_key handles MatchInfoError).
        for path in ("/api/download/jobs/does/not/exist", "/api/dashboard/does-not-exist"):
            r_unauth = await client.get(path)
            assert r_unauth.status in (401, 404), f"Expected 401/404 for {path}, got {r_unauth.status}"
            assert r_unauth.status != 422
        r_405 = await client.put("/api/download/jobs")
        assert r_405.status in (401, 405), f"Expected 401/405 for PUT /api/download/jobs, got {r_405.status}"
        assert r_405.status != 422

        # SSE ?secret_key= query auth works inside sub-apps (/api/download/jobs/{id}/events).
        r_sse_bad = await client.get("/api/download/jobs/missing-job/events?secret_key=wrong")
        assert r_sse_bad.status == 401
        r_sse_ok = await client.get(f"/api/download/jobs/missing-job/events?secret_key={dl_secret}")
        assert r_sse_ok.status == 404  # Passed auth and reached handler (JOB_NOT_FOUND)

        # PlayReady _cdm_route tags sub-app routes as drm="playready" (not "widevine").
        from downstream.downloader.core.api.stats import _cdm_route

        async def _pr_ok(_r: web.Request) -> web.Response:
            return web.Response()

        pr_app = web.Application()
        pr_app["_subapp_prefix"] = "/playready"
        pr_route = pr_app.router.add_get("/{device}/open", _pr_ok)
        pr_req = make_mocked_request("GET", "/my_pr/open", app=pr_app)
        pr_info = await pr_app.router.resolve(pr_req)
        pr_info.add_app(pr_app)
        pr_req._match_info = pr_info
        assert pr_route is not None
        assert _cdm_route(pr_req) == ("playready", "open")


async def test_widevine_per_user_device_allowlist_and_streamed_ui_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Widevine routes enforce pywidevine_serve.authentication per-user device allowlists; streamed UI gets security headers."""
    from pywidevine import serve as pywidevine_serve

    web_mod = _reload_web(tmp_path, monkeypatch)
    wvd_dir = tmp_path / "WVDs"
    wvd_dir.mkdir()
    wvd_file = wvd_dir / "allowed_l3.wvd"
    wvd_file.write_bytes(b"WVD\x02\x02\x01" + b"\x00" * 40)

    app = create_app(
        ui_routes=web_mod.UI_ROUTES,
        v1_routes=web_mod.V1_ROUTES,
        ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        ui_security_headers=web_mod.security_headers,
        serve_cfg={
            "api_secret": "admin-wv-key",
            "users": {
                "restricted-wv-key": {"username": "limited", "devices": []},
            },
        },
        serve_widevine=True,
        wvd_devices=[wvd_file],
    )
    # Replace pywidevine startup/cleanup with lightweight stub so synthetic bytes don't need valid RSA keys.
    app.on_startup.remove(pywidevine_serve._startup)
    app.on_cleanup.remove(pywidevine_serve._cleanup)
    app["cdms"] = {"allowed_l3": object()}

    # Add a synthetic streamed UI route to confirm root on_response_prepare attaches security headers before prepare().
    async def streamed_ui(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(b"data: ok\n\n")
        await resp.write_eof()
        return resp

    stream_route = app.router.add_get("/api/ui/_stream_test", streamed_ui)
    app["_route_families"][stream_route.resource] = "ui"
    stream_pw = secrets.token_hex(12)
    web_mod.write_config(
        {
            **web_mod.read_config(),
            "auth": {"password": web_mod.hash_password(stream_pw), "secret": secrets.token_hex(16)},
        }
    )

    async with TestClient(TestServer(app)) as client:
        # Restricted user key with devices=[] must be rejected (403) by pywidevine_serve.authentication.
        r_denied = await client.get("/allowed_l3/open", headers={"X-Secret-Key": "restricted-wv-key"})
        assert r_denied.status == 403
        assert "pywidevine" in r_denied.headers.get("Server", "")

        # Streamed UI response must carry X-Frame-Options and CSP via on_response_prepare.
        assert (
            await client.post("/api/login", json={"password": stream_pw}, headers={"X-DownStream": "1"})
        ).status == 200
        r_stream = await client.get("/api/ui/_stream_test")
        assert r_stream.status == 200
        assert r_stream.headers.get("X-Frame-Options") == "DENY"
        assert "frame-ancestors 'none'" in r_stream.headers.get("Content-Security-Policy", "")


async def test_numeric_user_key_enforces_policy_and_remote_only_hides_download_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Numeric YAML user keys must never escalate to admin, and remote_only must hide download/maintenance routes."""
    from downstream.downloader.core import config as core_config_mod
    from downstream.downloader.core.api.key_policy import KeyPolicy

    web_mod = _reload_web(tmp_path, monkeypatch)
    wvd_dir = tmp_path / "WVDs"
    wvd_dir.mkdir()
    wvd_file = wvd_dir / "synced_l3.wvd"
    wvd_file.write_bytes(b"WVD\x02\x02\x01" + b"\x00" * 40)

    # 1. Numeric YAML user key (int 123456) must map to restricted KeyPolicy (admin=False) and get 403 on maintenance.
    monkeypatch.setattr(core_config_mod.config.directories, "wvds", wvd_dir)
    monkeypatch.setattr(
        core_config_mod.config,
        "serve",
        {
            "api_secret": "master-secret",
            "users": {123456: {"username": "numuser", "admin": False, "services": ["NF"]}},
        },
    )

    app = create_app(
        ui_routes=web_mod.UI_ROUTES,
        v1_routes=web_mod.V1_ROUTES,
        ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        ui_security_headers=web_mod.security_headers,
        serve_widevine=False,
        serve_playready=False,
    )
    # Discovered WVDs must be synced into config.serve for KeyPolicy device fallback.
    policy_master = KeyPolicy.of("master-secret")
    assert "synced_l3" in policy_master.devices("devices")
    policy_num = KeyPolicy.of("123456")
    assert policy_num.configured is True
    assert policy_num.admin is False
    assert policy_num.services == ["NF"]

    async with TestClient(TestServer(app)) as client:
        assert (await client.get("/api/health", headers={"X-Secret-Key": "123456"})).status == 200
        r_maint = await client.post("/api/maintenance/clear-cache", headers={"X-Secret-Key": "123456"})
        assert r_maint.status == 403
        # Dashboard is pre-mounted when enable_dashboard=None: 404 without key, 200 after live reload adds key.
        assert (await client.get("/api/dashboard/status", headers={"X-Secret-Key": "dash-new"})).status == 404
        core_config_mod.config.serve["dashboard"] = {"key": "dash-new"}
        app["server_runtime"].sync_live_serve_config()
        assert (await client.get("/api/dashboard/status", headers={"X-Secret-Key": "dash-new"})).status == 200

    # 2. serve.remote_only=True must mount /api/health & /api/session/* while returning 404 for download/maintenance/docs.
    remote_app = create_app(
        ui_routes=web_mod.UI_ROUTES,
        v1_routes=web_mod.V1_ROUTES,
        ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        ui_security_headers=web_mod.security_headers,
        serve_cfg={"api_secret": "remote-only-key", "remote_only": True},
        enable_dashboard=False,
    )
    async with TestClient(TestServer(remote_app)) as client:
        assert (await client.get("/api/health", headers={"X-Secret-Key": "remote-only-key"})).status == 200
        assert (await client.post("/api/download", json={}, headers={"X-Secret-Key": "remote-only-key"})).status == 404
        assert (
            await client.post("/api/maintenance/clear-cache", headers={"X-Secret-Key": "remote-only-key"})
        ).status == 404
        assert (await client.get("/api/docs/swagger.json", headers={"X-Secret-Key": "remote-only-key"})).status == 404


async def test_invalid_serve_limits_never_fall_back_to_unlimited_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Issue #89: a mistyped rate limit refuses its key on startup and live sync, and fails a reload."""
    import yaml

    from downstream.downloader.core import config as core_config_mod

    web_mod = _reload_web(tmp_path, monkeypatch)
    monkeypatch.setattr(
        core_config_mod.config,
        "serve",
        {
            "api_secret": "master-secret",
            "tiers": {"gold": {"rate_limit": "100"}},
            "users": {
                "issue89-quoted": {"username": "quoted", "rate_limit": "100"},
                "issue89-tiered": {"username": "tiered", "tier": "gold"},
                "issue89-good": {"username": "good", "rate_limit": 1},
                "issue89-own": {"username": "own", "tier": "gold", "rate_limit": 2},  # its own limit wins
            },
        },
    )
    app = create_app(
        ui_routes=web_mod.UI_ROUTES,
        v1_routes=web_mod.V1_ROUTES,
        ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        ui_security_headers=web_mod.security_headers,
        serve_widevine=False,
        serve_playready=False,
        enable_dashboard=False,
    )
    assert set(app["config"]["users"]) == {"master-secret", "issue89-good", "issue89-own"}

    async with TestClient(TestServer(app)) as client:

        async def health(key: str) -> int:
            return (await client.get("/api/health", headers={"X-Secret-Key": key})).status

        assert await health("issue89-quoted") == 401
        assert await health("issue89-tiered") == 401
        assert await health("issue89-good") == 200
        # Its valid limit of 1 request an hour still holds (health checks are not counted).
        first = await client.get("/api/services", headers={"X-Secret-Key": "issue89-good"})
        assert first.status != 429 and first.headers.get("X-RateLimit-Limit") == "1"
        assert (await client.get("/api/services", headers={"X-Secret-Key": "issue89-good"})).status == 429

        # 1. Live sync after an in-memory edit refuses a key whose limit breaks, and serves a fixed one again.
        users = core_config_mod.config.serve["users"]
        users["issue89-good"]["rate_limit"] = "5"
        users["issue89-quoted"]["rate_limit"] = 5
        app["server_runtime"].sync_live_serve_config()
        assert await health("issue89-good") == 401
        assert await health("issue89-quoted") == 200
        # The api_secret's own broken entry refuses it too, instead of re-adding it as an unlimited default user.
        core_config_mod.config.serve["users"]["master-secret"] = {"username": "master", "rate_limit": "9"}
        app["server_runtime"].sync_live_serve_config()
        assert await health("master-secret") == 401
        assert await health("issue89-quoted") == 200

        # 2. A reload from disk validates the same way and keeps the running config.
        cfg_file = tmp_path / "downstream.yaml"
        cfg_file.write_text(
            yaml.safe_dump(
                {"serve": {"api_secret": "master-secret", "users": {"k": {"username": "u", "rate_limit": "100"}}}}
            ),
            encoding="utf-8",
        )
        outcome = app["server_runtime"].reload_from_path(cfg_file)
        assert outcome.applied is False
        assert "serve.users.u.rate_limit" in (outcome.error or "")
        assert await health("issue89-quoted") == 200


async def test_malformed_grants_refuse_their_key_instead_of_widening_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Issue #233: a grant that is not true, false or a list of tags refuses its key on startup and live sync."""
    import yaml

    from downstream.downloader.core import config as core_config_mod

    web_mod = _reload_web(tmp_path, monkeypatch)
    monkeypatch.setattr(
        core_config_mod.config,
        "serve",
        {
            "api_secret": "master-secret",
            "users": {
                "issue233-int": {"username": "int", "server_cdm": 2},
                "issue233-map": {"username": "map", "server_accounts": {"EXAMPLE": True}},
                "issue233-str": {"username": "str", "server_vault": "false"},
                "issue233-good": {"username": "good", "server_cdm": ["EXAMPLE"], "server_accounts": True},
            },
        },
    )
    app = create_app(
        ui_routes=web_mod.UI_ROUTES,
        v1_routes=web_mod.V1_ROUTES,
        ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        ui_security_headers=web_mod.security_headers,
        serve_widevine=False,
        serve_playready=False,
        enable_dashboard=False,
    )
    assert set(app["config"]["users"]) == {"master-secret", "issue233-good"}

    async with TestClient(TestServer(app)) as client:

        async def health(key: str) -> int:
            return (await client.get("/api/health", headers={"X-Secret-Key": key})).status

        assert [await health(k) for k in ("issue233-int", "issue233-map", "issue233-str")] == [401, 401, 401]
        assert await health("issue233-good") == 200

        # 1. Live sync after an in-memory edit refuses a key whose grant breaks, and serves a fixed one again.
        users = core_config_mod.config.serve["users"]
        users["issue233-good"]["server_cdm"] = {"EXAMPLE": True}
        users["issue233-int"]["server_cdm"] = True
        app["server_runtime"].sync_live_serve_config()
        assert await health("issue233-good") == 401
        assert await health("issue233-int") == 200

        # 2. A reload from disk names the grant and keeps the running config.
        cfg_file = tmp_path / "downstream.yaml"
        cfg_file.write_text(
            yaml.safe_dump(
                {"serve": {"api_secret": "master-secret", "users": {"k": {"username": "u", "server_accounts": 2}}}}
            ),
            encoding="utf-8",
        )
        outcome = app["server_runtime"].reload_from_path(cfg_file)
        assert outcome.applied is False
        assert "serve.users.u.server_accounts must be true, false or a list of service tags" in (outcome.error or "")
        assert await health("issue233-int") == 200

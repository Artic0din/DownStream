"""Unit tests for downstream.downloader.core.api.routes.setup_routes wiring + CORS + auth gating.

We build small aiohttp apps in-test with setup_routes(), mirroring what
downstream/commands/serve.py does. We avoid hitting the real handlers by
stubbing the route table for selected paths.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict

import click
import pytest
from aiohttp import web

from downstream.downloader.core.api import cdm_devices, http, routes, service_catalogue
from downstream.downloader.core.api.compression import compression_middleware
from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.api.routes import api_handler, cors_middleware, setup_routes
from downstream.downloader.core.config import config
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.downloader.core.services import Services

pytestmark = pytest.mark.unit

ABOVE_APP_LIMIT = 2 * 1024 * 1024


@pytest.fixture
def make_app():
    """Factory that builds an aiohttp app for tests."""

    def factory(remote_only: bool = False, with_auth_middleware: bool = False):
        middlewares = [cors_middleware, compression_middleware]
        if with_auth_middleware:
            middlewares.insert(1, no_key_required_auth())
        app = web.Application(middlewares=middlewares)
        app["config"] = {"users": {}}
        app["debug_api"] = False
        setup_routes(app, remote_only=remote_only)
        return app

    return factory


def no_key_required_auth():
    """Mirror serve.py's api_key_authentication middleware: a required X-Secret-Key on every endpoint."""

    @web.middleware
    async def mw(request, handler):
        secret = request.headers.get("X-Secret-Key")
        if not secret:
            return web.json_response({"status": 401, "message": "Secret Key is Empty."}, status=401)
        if secret not in request.app["config"]["users"]:
            return web.json_response({"status": 401, "message": "Secret Key is Invalid."}, status=401)
        return await handler(request)

    return mw


def collect_paths(app: web.Application) -> list[tuple[str, str]]:
    return sorted({(r.method, r.resource.canonical) for r in app.router.routes()})


def test_service_details_reports_pairing_auth_method(monkeypatch: pytest.MonkeyPatch) -> None:
    class PairedService:
        AUTH_METHODS = ("pairing",)

        def authenticate(self) -> None:
            pass

    monkeypatch.setattr(Services, "load", lambda tag: PairedService)
    monkeypatch.setattr(service_catalogue, "SERVICE_DETAILS", {})

    assert service_catalogue.service_details("PAIRED")["auth_methods"] == ["pairing"]


def test_service_details_reports_only_static_option_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    mode = click.Option(["--mode"], flag_value="example-mode", default=True)

    class DemoService:
        AUTH_METHODS = ("pairing",)
        cli = click.Command(
            "demo",
            params=[
                click.Option(["--movie"], is_flag=True),
                click.Option(["--format"]),
                click.Option(["--dynamic"], default=lambda: pytest.fail("API must not call option defaults")),
                mode,
            ],
        )

    monkeypatch.setattr(Services, "load", lambda tag: DemoService)
    monkeypatch.setattr(service_catalogue, "SERVICE_DETAILS", {})

    defaults = {option["name"]: option["default"] for option in service_catalogue.service_details("DEMO")["cli_params"]}
    assert defaults == {"movie": False, "format": None, "dynamic": None, "mode": mode.default}


def test_setup_routes_remote_only_excludes_list_and_download(make_app) -> None:
    app = make_app(remote_only=True)
    paths = set(collect_paths(app))
    assert ("POST", "/api/list-titles") not in paths
    assert ("POST", "/api/list-tracks") not in paths
    assert ("POST", "/api/download") not in paths
    assert ("GET", "/api/download/jobs") not in paths
    # The full remote subset is still registered after the single-table collapse.
    remote_subset = {
        ("GET", "/api/health"),
        ("GET", "/api/services"),
        ("POST", "/api/search"),
        ("POST", "/api/session/create"),
        ("GET", "/api/session/{session_id}/titles"),
        ("POST", "/api/session/{session_id}/tracks"),
        ("POST", "/api/session/{session_id}/segments"),
        ("POST", "/api/session/{session_id}/license"),
        ("GET", "/api/session/{session_id}"),
        ("DELETE", "/api/session/{session_id}"),
    }
    assert remote_subset.issubset(paths)


async def test_api_handler_maps_apierror(aiohttp_client) -> None:
    """The error wrapper turns a raised APIError into the same structured response
    the per-handler except blocks produced (status + code from APIError)."""

    @api_handler
    async def boom(request: web.Request) -> web.Response:
        raise APIError(APIErrorCode.NOT_FOUND, "nope", details={"x": 1})

    app = web.Application()
    app["debug_api"] = False
    app.router.add_get("/boom", boom)
    client = await aiohttp_client(app)

    resp = await client.get("/boom")
    assert resp.status == 404  # NOT_FOUND -> 404 per errors.APIError.default_http_status
    body = await resp.json()
    assert body["status"] == "error"
    assert body["error_code"] == "NOT_FOUND"
    assert body["message"] == f"nope (ref {body['ref']})"
    assert body["details"] == {"x": 1}


async def test_unguarded_route_answers_a_service_exit(aiohttp_client) -> None:
    async def exits(request: web.Request) -> web.Response:
        raise SystemExit(1)

    app = web.Application(middlewares=[routes.no_5xx_middleware])
    app.router.add_get("/exits", exits)
    client = await aiohttp_client(app)

    for _ in range(2):
        resp = await client.get("/exits")
        assert resp.status == 422 and (await resp.json())["error_code"] == "SERVICE_ERROR"


@pytest.mark.usefixtures("example_service")
@pytest.mark.parametrize(("service", "counted_as"), [("EXAMPLE", "EXAMPLE"), ("NOT_INSTALLED", "-")])
async def test_error_is_counted_by_service_and_logged_with_its_ref(
    aiohttp_client, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, service: str, counted_as: str
) -> None:
    """A gzipped error still reaches the stats: counted under an installed service only, and logged with its ref."""
    from downstream.downloader.core.api.stats import stats, stats_middleware

    monkeypatch.setattr(stats, "errors", defaultdict(Counter))

    @api_handler
    async def fail(request: web.Request) -> web.Response:
        await request.json()
        raise APIError(APIErrorCode.SERVICE_ERROR, "denied", details={"pad": "x" * 300})

    app = web.Application(middlewares=[stats_middleware, compression_middleware])
    app["debug_api"] = False
    app.router.add_post("/fail", fail)
    client = await aiohttp_client(app)

    resp = await client.post("/fail", json={"service": service}, headers={"Accept-Encoding": "gzip"})
    body = await resp.json()
    assert resp.headers["Content-Encoding"] == "gzip"
    assert stats.errors == {counted_as: {"SERVICE_ERROR": 1}}
    assert f"Error ref {body['ref']}: SERVICE_ERROR 422 POST /fail service={counted_as}" in caplog.text


async def test_cors_preflight_returns_headers(make_app, aiohttp_client, monkeypatch: pytest.MonkeyPatch) -> None:
    from downstream.downloader.core.config import config

    app = make_app(remote_only=True)
    client = await aiohttp_client(app)

    # Disallowed cross-site origin must NOT receive Access-Control-Allow-Origin.
    evil = await client.options("/api/health", headers={"Origin": "https://evil.example"})
    assert evil.status == 200
    assert "Access-Control-Allow-Origin" not in evil.headers
    assert evil.headers.get("Vary") == "Origin"
    assert "GET" in evil.headers["Access-Control-Allow-Methods"]
    assert "X-Secret-Key" in evil.headers["Access-Control-Allow-Headers"]

    # Requests without an Origin header still carry Vary: Origin so shared caches do not poison cross-origin calls.
    no_origin = await client.options("/api/health")
    assert no_origin.status == 200
    assert "Access-Control-Allow-Origin" not in no_origin.headers
    assert no_origin.headers.get("Vary") == "Origin"

    # Localhost origin is allowed by default.
    local = await client.options("/api/health", headers={"Origin": "http://localhost:3000"})
    assert local.status == 200
    assert local.headers["Access-Control-Allow-Origin"] == "http://localhost:3000"
    assert local.headers.get("Vary") == "Origin"

    # Explicit serve.cors_origins allowlist restricts origins to configured values.
    monkeypatch.setitem(config.serve, "cors_origins", ["https://dash.example"])
    allowed = await client.options("/api/health", headers={"Origin": "https://dash.example"})
    assert allowed.headers["Access-Control-Allow-Origin"] == "https://dash.example"
    blocked_local = await client.options("/api/health", headers={"Origin": "http://localhost:3000"})
    assert "Access-Control-Allow-Origin" not in blocked_local.headers


async def test_every_response_carries_a_generic_server_header(make_app, aiohttp_client) -> None:
    """Returned, raised (404, 405) and streamed responses all lose aiohttp's version banner."""

    async def stream(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        await response.prepare(request)
        await response.write(b"x")
        return response

    app = make_app(remote_only=True)
    app.router.add_get("/stream", stream)
    client = await aiohttp_client(app)
    for method, path in [("GET", "/api/health"), ("DELETE", "/api/health"), ("GET", "/api/nope"), ("GET", "/stream")]:
        resp = await client.request(method, path)
        assert resp.headers["Server"] == "downstream", (method, path, resp.status)


async def test_services_load_errors_go_to_the_admin_key_only(
    make_app, aiohttp_client, monkeypatch: pytest.MonkeyPatch, example_service: None
) -> None:
    from downstream.downloader.core import services as services_module
    from downstream.downloader.core.config import config

    monkeypatch.setattr(services_module, "LOAD_ERRORS", ["BAD: failed to import - ImportError: boom"])
    monkeypatch.setattr(service_catalogue, "service_catalogue", lambda tags: {tag: {"tag": tag} for tag in tags})
    monkeypatch.setattr(config, "serve", {"api_secret": "admin", "users": {"user": {"services": ["EXAMPLE"]}}})
    client = await aiohttp_client(make_app(remote_only=True))
    user = await (await client.get("/api/services", headers={"X-Secret-Key": "user"})).json()
    admin = await (await client.get("/api/services", headers={"X-Secret-Key": "admin"})).json()
    assert user["load_errors"] == []
    assert admin["load_errors"] == ["BAD: failed to import - ImportError: boom"]


@pytest.mark.parametrize(
    "path", ["/api/maintenance/clear-cache", "/api/maintenance/clear-temp", "/api/maintenance/refresh-services"]
)
async def test_maintenance_needs_an_admin_key(make_app, aiohttp_client, monkeypatch: pytest.MonkeyPatch, path) -> None:
    from downstream.downloader.commands import env
    from downstream.downloader.core import services as services_module
    from downstream.downloader.core.config import config

    monkeypatch.setattr(env, "clear_directory", lambda path: (0, 0))
    monkeypatch.setattr(services_module, "refresh_and_reload", lambda busy: [])
    monkeypatch.setattr(config, "serve", {"api_secret": "admin", "users": {"user": {}, "boss": {"admin": True}}})
    client = await aiohttp_client(make_app())
    user = await client.post(path, headers={"X-Secret-Key": "user"})
    assert user.status == 403
    assert (await user.json())["error_code"] == "FORBIDDEN"
    for key in ("admin", "boss"):
        assert (await client.post(path, headers={"X-Secret-Key": key})).status == 200, key


async def test_config_sends_directories_to_an_admin_key_only(
    make_app, aiohttp_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from downstream.downloader.core.config import config

    monkeypatch.setattr(config, "serve", {"api_secret": "admin", "users": {"user": {}}})
    client = await aiohttp_client(make_app())
    user = await (await client.get("/api/config", headers={"X-Secret-Key": "user"})).json()
    admin = await (await client.get("/api/config", headers={"X-Secret-Key": "admin"})).json()
    assert "directories" not in user["config"]
    assert set(admin["config"]["directories"]) == {"downloads", "temp", "cache"}


async def test_storage_marker_compares_a_nonce_file_under_downloads_only(
    make_app, aiohttp_client, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    root = tmp_path / "downloads"
    staging = root / "shows" / ".downstream-staging"
    staging.mkdir(parents=True)
    outside = tmp_path / "outside" / ".downstream-staging"
    outside.mkdir(parents=True)
    marker, nonce = ".storage-probe-" + "a" * 32, "b" * 64
    (staging / marker).write_text(nonce, encoding="ascii")
    (outside / marker).write_text(nonce, encoding="ascii")
    monkeypatch.setattr(config.directories, "downloads", root)
    client = await aiohttp_client(make_app())

    async def verify(**body: object) -> tuple[int, dict]:
        resp = await client.post("/api/storage/marker", json={"marker": marker, "nonce": nonce, **body})
        return resp.status, await resp.json()

    assert await verify(downloads=str(root / "shows")) == (200, {"verified": True})
    assert await verify(downloads="shows") == (200, {"verified": True})
    assert await verify(downloads=str(root / "shows"), nonce="c" * 64) == (200, {"verified": False})
    assert await verify(downloads="") == (200, {"verified": False})
    # A path outside downloads, by name or through a symlinked staging folder, is never read.
    assert await verify(downloads=str(tmp_path / "outside")) == (200, {"verified": False})
    assert await verify(downloads="shows/../../outside") == (200, {"verified": False})
    (root / "linked").mkdir()
    (root / "linked" / ".downstream-staging").symlink_to(outside)
    assert await verify(downloads="linked") == (200, {"verified": False})
    (root / "loop").symlink_to(root / "loop")
    assert await verify(downloads="loop") == (200, {"verified": False})
    bad_bodies: tuple[dict[str, object], ...] = (
        {"marker": "../../etc/passwd"},
        {"marker": "notes.txt"},
        {"nonce": "short"},
        {"downloads": "a\x00b"},
        {"downloads": 0},
        {"downloads": None},
        {"nonce": int("1" * 64)},
    )
    for bad in bad_bodies:
        status, payload = await verify(**bad)
        assert status == 400 and payload["error_code"] == "INVALID_PARAMETERS", bad


def test_storage_marker_is_not_a_remote_only_route() -> None:
    assert ("POST", "/api/storage/marker", routes.catalogue_handlers.storage_marker, False) in routes.ROUTES


async def test_health_needs_an_api_key(make_app, aiohttp_client) -> None:
    app = make_app(remote_only=True, with_auth_middleware=True)
    app["config"]["users"]["good-key"] = {}
    client = await aiohttp_client(app)
    assert (await client.get("/api/health")).status == 401
    assert (await client.get("/api/health", headers={"X-Secret-Key": "good-key"})).status == 200


async def test_auth_middleware_rejects_invalid_key(make_app, aiohttp_client) -> None:
    app = make_app(remote_only=True, with_auth_middleware=True)
    client = await aiohttp_client(app)
    resp = await client.get("/api/session/abc", headers={"X-Secret-Key": "wrong"})
    assert resp.status == 401


@pytest.mark.asyncio
async def test_cdm_device_test_checks_authentication_and_scope_over_http(
    make_app, aiohttp_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_name = "scoped-client"
    users = {key_name: {"server_cdm": True, "devices": ["allowed"]}}
    monkeypatch.setattr(config, "serve", {"users": users})
    app = make_app(with_auth_middleware=True)
    app["config"]["users"] = users
    client = await aiohttp_client(app)
    payload = {"kind": "widevine", "name": "excluded"}

    def unexpected_vendor_test(*args: object) -> None:
        pytest.fail("a denied request must not reach vendor testing")

    monkeypatch.setattr(cdm_devices, "test_widevine", unexpected_vendor_test)
    endpoint = "/api/cdm/devices/test"
    unauthenticated = await client.post(endpoint, json=payload)
    denied = await client.post(endpoint, json=payload, headers={"X-Secret-Key": key_name})

    assert unauthenticated.status == 401
    assert denied.status == 403
    assert (await denied.json())["error_code"] == APIErrorCode.FORBIDDEN.value


def test_setup_routes_cdm_only_keeps_health_and_dashboard_only() -> None:
    """A CDM-only server answers health and the dashboard under /api/, nothing else."""
    app = web.Application()
    setup_routes(app, dashboard=True, cdm_only=True)
    paths = {path for _, path in collect_paths(app)}
    assert "/api/health" in paths
    assert any(path.startswith("/api/dashboard/") for path in paths)
    assert all(path == "/api/health" or path.startswith("/api/dashboard/") for path in paths)


@pytest.mark.parametrize(
    "path, body",
    [
        ("/api/session/create", {"service": "EXAMPLE", "title_id": "t1"}),
        ("/api/search", {"service": "EXAMPLE", "query": "demo"}),
    ],
)
async def test_a_login_route_reads_a_body_above_the_application_limit(
    path: str, body: dict, make_app, aiohttp_client
) -> None:
    from downstream.downloader.core.engine import AuthSessionCreated, AuthStatus, FakeEngine, SearchResult

    seen: list[int] = []
    fake = FakeEngine()

    def _on_create(*_args, **kwargs):
        seen.append(len(kwargs["options"]["cache"]["a"]))
        return AuthSessionCreated(session_id="s1", service="EXAMPLE", status=AuthStatus.AUTHENTICATING)

    def _on_search(*_args, **kwargs):
        seen.append(len(kwargs["options"]["cache"]["a"]))
        return SearchResult(results=[], count=0)

    fake.on_call("auth.create_session", _on_create)
    fake.on_call("catalogue.search", _on_search)
    app = make_app()
    app["engine"] = fake
    client = await aiohttp_client(app)

    taken = await client.post(path, json={**body, "cache": {"a": "x" * ABOVE_APP_LIMIT}})
    refused = await client.post(path, json={**body, "cache": {"a": "x" * http.MAX_LOGIN_BODY_BYTES}})

    assert taken.status == 200
    assert seen == [ABOVE_APP_LIMIT]
    assert (await refused.json())["error_code"] == APIErrorCode.INVALID_INPUT.value


async def test_another_route_keeps_the_application_body_limit(make_app, aiohttp_client) -> None:
    client = await aiohttp_client(make_app())

    refused = await client.post("/api/list-titles", json={"cache": {"a": "x" * ABOVE_APP_LIMIT}})

    assert "Too Large" in (await refused.json())["details"]["error"]


@pytest.mark.parametrize(
    "mode,outcome",
    [("full", "success"), ("remote_only", "success"), ("full", "delete"), ("full", "failure"), ("full", "timeout")],
)
async def test_title_free_provider_access(aiohttp_client, make_app, tmp_path, monkeypatch, mode, outcome):
    import base64
    import logging
    import threading
    import zlib
    from types import SimpleNamespace

    import click

    from downstream.downloader.core import login
    from downstream.downloader.core.api import auth_policy, key_policy, service_launch
    from downstream.downloader.core.api.session_store import get_session_store
    from downstream.downloader.core.api.stats import stats
    from downstream.downloader.core.service import AUTH_ONLY_TITLE, Service

    entered = threading.Event()
    finish = threading.Event()
    material = []
    payload = {"message": "Pair", "code": "AB", "url": "https://tv.example", "expires_at": "2030-01-01T00:00:00Z"}
    local = mode == "full"

    class Provider:
        cache = SimpleNamespace(service_tag="FAKE")
        log = logging.getLogger("pairing-fixture")
        login_cookies = None
        observe_authentication = Service.observe_authentication

        def get_titles(self):
            pytest.fail("auth-only provider queried for titles")

        def authenticate(self, cookies, credential):
            material.append((cookies, credential))

            def check():
                entered.set()
                assert finish.wait(5)
                self._input_bridge.ensure_active()
                if outcome == "failure":
                    raise ValueError("device_code=private-fixture")
                return None if outcome == "timeout" else True

            Service.wait_for_approval(self, **payload, check=check, timeout=0 if outcome == "timeout" else 5)

    @click.command()
    @click.argument("title")
    def cli(title):
        assert title == AUTH_ONLY_TITLE == ""
        return Provider()

    monkeypatch.setattr(stats, "mode", mode)
    monkeypatch.setattr(config, "serve", {})
    monkeypatch.setattr(config.directories, "cache", tmp_path)
    monkeypatch.setattr(auth_policy, "validate_service", lambda *args: "FAKE")
    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {})
    monkeypatch.setattr(service_launch, "load_full_cdm", lambda *_: None)
    monkeypatch.setattr(Services, "load", lambda *_: SimpleNamespace(cli=cli))
    monkeypatch.setattr(login, "get_cookie_jar", lambda *_: "local cookies")
    monkeypatch.setattr(login, "get_credentials", lambda *_: "local credential")
    client = await aiohttp_client(make_app())
    encoded = base64.b64encode(zlib.compress(b'{"data":"test"}')).decode()
    result = await client.post(
        "/api/session/create",
        json={"service": "FAKE", "auth_only": True, "no_proxy": True, "cache": {"fixture": encoded}},
    )
    assert result.status == 200, await result.text()
    body = await result.json()
    assert body["auth_only"] is True
    sid = body["session_id"]
    path = f"/api/session/{sid}"
    store = get_session_store()
    session = store.peek(sid)
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert material == ([("local cookies", "local credential")] if local else [(None, None)])
        assert (await (await client.get(path + "/prompt")).json())["approval"] == payload
        with monkeypatch.context() as patch:
            patch.setattr(session.input_bridge, "get_pending_approval", lambda: {"secret_fixture": "private fixture"})
            invalid = await client.get(path + "/prompt")
            assert invalid.status == 400
            assert "fixture" not in await invalid.text()
        for response in (await client.get(path + "/titles"), await client.post(path + "/tracks", json={})):
            assert response.status == 400 and "Auth-only" in await response.text()
        assert (await (await client.get(path)).json())["auth_only"] is True
        if outcome == "delete":
            assert (await client.delete(path)).status == 200
            assert (await client.get(path + "/prompt")).status == 404
            assert session.input_bridge.get_pending_approval() is None
            return
    finally:
        finish.set()
        await asyncio.gather(*store._logins)
    completed = await (await client.get(path + "/prompt")).json()
    assert "approval" not in completed
    if outcome in {"timeout", "failure"}:
        assert completed["status"] == "failed"
        assert "private-fixture" not in completed["error"]
        if outcome == "timeout":
            assert completed["authentication"]["state"] == "timed_out"
        assert (await client.delete(path)).status == 200
        return
    assert completed["status"] == "authenticated"
    cache_dir = tmp_path / session.service_instance.cache.service_tag
    assert (cache_dir / "fixture.json").exists() is (not local)
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "saved.json").write_text("{}")
    deleted = await client.delete(path)
    assert deleted.status == 200
    result = await deleted.json()
    assert ("saved" in result.get("cache", {})) is (not local)
    assert cache_dir.exists() is local


async def test_openapi_docs_match_registered_routes_from_yaml(aiohttp_client) -> None:
    """/api/docs/swagger.json documents every active route from openapi.yaml (plus cdm_devices docstrings)."""
    from downstream.downloader.core.api.openapi import OPENAPI_SPEC_PATH, build_openapi_spec, openapi_paths
    from downstream.downloader.core.api.routes import DASHBOARD_ROUTES, ROUTES

    assert OPENAPI_SPEC_PATH.is_file()
    yaml_paths = openapi_paths()
    for method, path, _handler, _remote in ROUTES + DASHBOARD_ROUTES:
        if path.startswith("/api/cdm/devices"):
            continue
        assert method.lower() in yaml_paths.get(path, {}), f"Missing {method} {path} in openapi.yaml"

    app = web.Application()
    setup_routes(app, dashboard=True, docs=True)
    client = await aiohttp_client(app)
    resp = await client.get("/api/docs/swagger.json")
    assert resp.status == 200
    spec = await resp.json()
    assert spec["openapi"] == "3.0.0"
    for method, path, _handler, _remote in ROUTES + DASHBOARD_ROUTES:
        assert method.lower() in spec["paths"].get(path, {}), f"Missing {method} {path} in /api/docs/swagger.json"

    remote_spec = build_openapi_spec([entry for entry in ROUTES if entry[3]])
    assert "/api/download" not in remote_spec["paths"]
    assert "/api/health" in remote_spec["paths"]
    assert "/api/session/create" in remote_spec["paths"]


def test_core_api_domain_modules_have_zero_import_cycles() -> None:
    """The split core/api domain modules, routes, openapi, and job_admission form an acyclic graph."""
    import ast
    from pathlib import Path

    api_dir = Path(routes.__file__).parent
    edges: dict[str, set[str]] = {}
    for py_file in sorted(api_dir.glob("*.py")):
        mod = py_file.stem
        targets: set[str] = set()
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.startswith("downstream.downloader.core.api")
            ):
                rest = node.module.removeprefix("downstream.downloader.core.api")
                if rest.startswith("."):
                    targets.add(rest[1:].split(".")[0])
                else:
                    for alias in node.names:
                        targets.add(alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("downstream.downloader.core.api."):
                        targets.add(alias.name.removeprefix("downstream.downloader.core.api.").split(".")[0])
        edges[mod] = targets

    guarded = {
        "routes",
        "openapi",
        "http",
        "auth_policy",
        "request_cache",
        "service_catalogue",
        "service_options",
        "service_launch",
        "relay_pool",
        "catalogue_handlers",
        "job_handlers",
        "session_handlers",
        "session_licensing",
        "dashboard_handlers",
        "job_admission",
        "cdm_devices",
    }

    cycles: list[list[str]] = []

    def _walk(start: str, cur: str, path: list[str]) -> None:
        for nxt in sorted(edges.get(cur, ())):
            if nxt == start:
                cycles.append([*path, nxt])
            elif nxt not in path and nxt in edges and nxt > start:
                _walk(start, nxt, [*path, nxt])

    for mod in sorted(edges):
        _walk(mod, mod, [mod])

    bad = [" -> ".join(c) for c in cycles if set(c) & guarded]
    assert not bad, f"Unexpected core/api import cycle(s): {bad}"


async def test_domain_module_settings_take_effect_at_request_time(
    make_app, aiohttp_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct patches on owning core/api modules take effect at request time without facade proxies."""
    import inspect
    from types import SimpleNamespace

    from downstream.downloader.core.api import service_launch, service_options

    # 1. Patching http.MAX_LOGIN_BODY_BYTES updates request-time limit in search and session_create.
    monkeypatch.setattr(http, "MAX_LOGIN_BODY_BYTES", 64)
    client = await aiohttp_client(make_app())
    for path, payload in (
        ("/api/search", {"service": "EXAMPLE", "query": "x" * 100}),
        ("/api/session/create", {"service": "EXAMPLE", "title_id": "x" * 100}),
    ):
        resp = await client.post(path, json=payload)
        assert resp.status == 400
        assert (await resp.json())["error_code"] == APIErrorCode.INVALID_INPUT.value

    # 2. service_options.service_options propagates to server_device_requested.
    @click.command()
    @click.option("--device", is_flag=True)
    def fake_cli(device: bool) -> bool:
        return device

    fake_mod = SimpleNamespace(SERVER_DEVICE_OPTIONS=("device",), cli=fake_cli)
    assert callable(service_options.service_options)
    assert service_launch.server_device_requested(fake_mod, {"device": True}) is True
    monkeypatch.setattr(service_options, "service_options", lambda *args, **kwargs: {})
    assert service_launch.server_device_requested(fake_mod, {"device": True}) is False

    # 3. launch_served and run_service_search keep their request_cache keyword parameter.
    assert "request_cache" in inspect.signature(service_launch.launch_served).parameters
    assert "request_cache" in inspect.signature(service_launch.run_service_search).parameters


def test_openapi_validation_rejects_invalid_yaml_operations(monkeypatch):
    from downstream.downloader.core.api import openapi

    async def handler(request):
        return web.Response()

    monkeypatch.setattr(openapi, "openapi_paths", lambda: {"/broken": {"get": {"responses": 42}}})
    docs = openapi.DownStreamSwaggerDocs(web.Application(), validate=True)
    with pytest.raises(Exception, match="Invalid schema for handler"):
        docs.add_route("GET", "/broken", handler)


def test_documentation_only_routes_do_not_validate_the_growing_spec(monkeypatch):
    from downstream.downloader.core.api import openapi

    async def handler(request):
        """---
        responses:
          "200":
            description: OK
        """
        return web.Response()

    docs = openapi.DownStreamSwaggerDocs(web.Application(), validate=False)
    monkeypatch.setattr(docs, "spec_validate", lambda spec: pytest.fail("validation during route registration"))
    docs.add_route("GET", "/from-docstring", handler)
    docs.add_route("GET", "/api/health", handler)
    assert docs.spec["paths"]["/from-docstring"]["get"]["responses"]["200"]["description"] == "OK"

"""In-process engine bridge between DownStream's web/Sonarr scheduler and the downloader core.

Both the former local subprocess launcher and remote self-HTTP hop are gone: calls dispatch
directly onto the unified aiohttp server's asyncio event loop against the core API handlers
and DownloadManager while preserving per-job WorkerProcess isolation (job_channel.py killpg).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any

from aiohttp import web
from multidict import CIMultiDict, CIMultiDictProxy, MultiDict, MultiDictProxy

from downstream.web.files import no_credentials

log = logging.getLogger("downstream.engine")

TERMINAL = {"completed", "failed", "cancelled"}

AUTHENTICATION_STATES = {
    "ready",
    "session_present",
    "session_expired",
    "session_rejected",
    "renewing",
    "repairing",
    "fallback",
    "waiting",
    "authenticated",
    "timed_out",
    "cancelled",
    "error",
}
AUTHENTICATION_METHODS = {"cookies", "credentials", "pairing"}
AUTHENTICATION_FAILURES = {
    "authentication_rejected",
    "entitlement",
    "region",
    "concurrency",
    "network",
    "manifest",
    "drm",
    "licence",
    "application",
}
TERMINAL_AUTHENTICATION_STATES = {"authenticated", "timed_out", "cancelled", "error"}

PASSING = (
    "NETWORK_ERROR",
    "SERVICE_UNAVAILABLE",
    "SERVER_DRAINING",
)
PROXY_REFUSED = re.compile(
    r"does not resolve country codes into proxies|in a different region from yours",
    re.IGNORECASE,
)
PROXY_HINT = "DownStream's proxy setting was refused: check proxy_providers and proxy settings in downstream.yaml."


def authentication_observation(value: Any) -> dict[str, Any] | None:
    """Return one strictly allowlisted core lifecycle snapshot."""
    allowed = {"state", "method", "available_methods", "next_method", "failure"}
    if not isinstance(value, dict) or set(value) - allowed:
        return None
    state = value.get("state")
    method = value.get("method")
    next_method = value.get("next_method")
    failure = value.get("failure")
    methods = value.get("available_methods", [])
    if not isinstance(state, str) or state not in AUTHENTICATION_STATES:
        return None
    if method is not None and (not isinstance(method, str) or method not in AUTHENTICATION_METHODS):
        return None
    if next_method is not None and (not isinstance(next_method, str) or next_method not in AUTHENTICATION_METHODS):
        return None
    if failure is not None and (not isinstance(failure, str) or failure not in AUTHENTICATION_FAILURES):
        return None
    if not isinstance(methods, (list, tuple)) or any(
        not isinstance(item, str) or item not in AUTHENTICATION_METHODS for item in methods
    ):
        return None
    if len(set(methods)) != len(methods):
        return None
    if state == "ready":
        if not methods or method or next_method or failure:
            return None
    elif methods:
        return None
    if state == "fallback":
        if not method or not next_method or method == next_method or failure is None:
            return None
    elif next_method is not None:
        return None
    if state == "error":
        if failure is None:
            return None
    elif state != "fallback" and failure is not None:
        return None
    result: dict[str, Any] = {"state": state}
    if method is not None:
        result["method"] = method
    if methods:
        result["available_methods"] = list(methods)
    if next_method is not None:
        result["next_method"] = next_method
    if failure is not None:
        result["failure"] = failure
    return result


class DownloaderError(Exception):
    """The in-process downloader engine refused a request or failed; the message says why."""

    retry_after = 0
    status = 0
    error_code = ""


# ---- Shared server event-loop ownership & thread-safe bridge ----

_loop_lock = threading.Lock()
_server_loop: asyncio.AbstractEventLoop | None = None
_server_app_state: dict[str, Any] | None = None
_fallback_loop: asyncio.AbstractEventLoop | None = None
_fallback_thread: threading.Thread | None = None


def bind_server_loop(loop: asyncio.AbstractEventLoop, app_state: dict[str, Any] | None = None) -> None:
    """Register the unified aiohttp server's running event loop as the owner of async engine tasks."""
    global _server_loop, _server_app_state
    with _loop_lock:
        _server_loop = loop
        if app_state is not None:
            _server_app_state = app_state


def unbind_server_loop(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Release the bound server loop on shutdown."""
    global _server_loop, _server_app_state
    with _loop_lock:
        if loop is None or _server_loop is loop:
            _server_loop = None
            _server_app_state = None


def _ensure_loop() -> asyncio.AbstractEventLoop:
    global _fallback_loop, _fallback_thread
    with _loop_lock:
        if _server_loop is not None and not _server_loop.is_closed():
            return _server_loop
        if _fallback_loop is not None and not _fallback_loop.is_closed():
            return _fallback_loop
        ready = threading.Event()
        holder: dict[str, asyncio.AbstractEventLoop] = {}

        def _run() -> None:
            lp = asyncio.new_event_loop()
            asyncio.set_event_loop(lp)
            holder["loop"] = lp
            ready.set()
            lp.run_forever()

        t = threading.Thread(target=_run, name="downstream-engine-loop", daemon=True)
        t.start()
        ready.wait(timeout=5.0)
        _fallback_loop = holder["loop"]
        _fallback_thread = t
        return _fallback_loop


def run_on_server_loop(coro: Awaitable[Any], timeout: float | None = 60.0) -> Any:
    """Bridge a coroutine from a sync worker thread onto the unified server's event loop."""
    loop = _ensure_loop()
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        raise RuntimeError(
            "run_on_server_loop() called synchronously from the server event loop; await directly or offload to a thread"
        )
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    return future.result(timeout=timeout)


def close_fallback_loop() -> None:
    """Stop the standalone fallback loop if one was started outside the unified server."""
    global _fallback_loop, _fallback_thread
    with _loop_lock:
        lp = _fallback_loop
        th = _fallback_thread
        _fallback_loop = None
        _fallback_thread = None
    if lp is not None and not lp.is_closed():
        lp.call_soon_threadsafe(lp.stop)
        if th is not None and th.is_alive():
            th.join(timeout=5.0)
        with suppress(RuntimeError):
            lp.close()


# ---- Lightweight in-process request adapter (zero HTTP, zero sockets) ----


class _FakeResource:
    def __init__(self, canonical: str) -> None:
        self.canonical = canonical


class _FakeRoute:
    def __init__(self, canonical: str) -> None:
        self.resource = _FakeResource(canonical)


class _FakeMatchInfo(dict[str, str]):
    def __init__(self, values: dict[str, str], canonical: str) -> None:
        super().__init__(values)
        self.route = _FakeRoute(canonical)


class _InternalRequest:
    """Minimal aiohttp.web.Request-compatible object for direct in-process core handler calls."""

    def __init__(
        self,
        method: str,
        path: str,
        canonical: str,
        match_params: dict[str, str],
        *,
        body_json: Any = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        app_state: dict[str, Any],
        internal_policy: Any,
    ) -> None:
        self.method = method.upper()
        self.path = path
        self.match_info = _FakeMatchInfo(match_params, canonical)
        self.headers = CIMultiDictProxy(CIMultiDict(headers or {}))
        q = MultiDict()
        for k, v in (params or {}).items():
            if v is None:
                continue
            if isinstance(v, (list, tuple)):
                for item in v:
                    q.add(str(k), str(item))
            else:
                q.add(str(k), str(v))
        self.query = MultiDictProxy(q)
        self.app = app_state
        self._internal_policy = internal_policy
        self._body_json = body_json
        self._raw_bytes = b"" if body_json is None else json.dumps(body_json).encode("utf-8")
        self.can_read_body = body_json is not None
        self.body_exists = body_json is not None
        self.content_type = "application/json" if body_json is not None else "application/octet-stream"
        self.remote = "127.0.0.1"
        self._is_internal = True
        self._state: dict[str, Any] = {}

    def clone(self, **kwargs: Any) -> _InternalRequest:
        cloned = _InternalRequest(
            str(kwargs.get("method", self.method)),
            self.path,
            self.match_info.route.resource.canonical,
            dict(self.match_info),
            body_json=self._body_json,
            headers=dict(self.headers),
            app_state=self.app,
            internal_policy=self._internal_policy,
        )
        cloned.query = self.query
        cloned._state = self._state
        return cloned

    def __getitem__(self, key: str) -> Any:
        return self._state[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self._state[key] = value

    def __delitem__(self, key: str) -> None:
        del self._state[key]

    def __contains__(self, key: object) -> bool:
        return key in self._state

    def get(self, key: str, default: Any = None) -> Any:
        return self._state.get(key, default)

    def setdefault(self, key: str, default: Any = None) -> Any:
        return self._state.setdefault(key, default)

    async def json(self) -> Any:
        if self._body_json is None:
            raise ValueError("No JSON body")
        return self._body_json

    async def read(self) -> bytes:
        return self._raw_bytes

    async def text(self) -> str:
        return self._raw_bytes.decode("utf-8")


_route_table_lock = threading.Lock()
_route_table: list[tuple[str, str, re.Pattern[str], Callable[..., Awaitable[web.StreamResponse]]]] | None = None
_default_app_state: dict[str, Any] | None = None


def _compile_route_pattern(template: str) -> re.Pattern[str]:
    parts: list[str] = []
    pos = 0
    for match in re.finditer(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::([^}]+))?\}", template):
        parts.append(re.escape(template[pos : match.start()]))
        name = match.group(1)
        expr = match.group(2) or r"[^/]+"
        parts.append(f"(?P<{name}>{expr})")
        pos = match.end()
    parts.append(re.escape(template[pos:]))
    return re.compile("^" + "".join(parts) + "$")


def _get_route_table() -> list[tuple[str, str, re.Pattern[str], Callable[..., Awaitable[web.StreamResponse]]]]:
    global _route_table
    if _route_table is not None:
        return _route_table
    with _route_table_lock:
        if _route_table is not None:
            return _route_table
        from downstream.downloader.core.api.routes import DASHBOARD_ROUTES, ROUTES

        compiled = []
        for method, path, handler, _remote in [*ROUTES, *DASHBOARD_ROUTES]:
            compiled.append((method.upper(), path, _compile_route_pattern(path), handler))
        _route_table = compiled
        return _route_table


def _get_app_state() -> dict[str, Any]:
    global _default_app_state
    with _loop_lock:
        if _server_app_state is not None:
            return _server_app_state
    if _default_app_state is None:
        from downstream.downloader.core.api.handlers import RelayStop

        _default_app_state = {"relay_stop": RelayStop(), "config": {"users": {}}, "debug_api": False}
    return _default_app_state


def internal_policy() -> Any:
    """Full in-process policy granting local web/scheduler calls access to proxies, CDMs, vaults, and accounts."""
    from downstream.downloader.core.api.key_policy import KeyPolicy
    from downstream.downloader.core.config import config as core_config

    def _device_names(folder: Path, pattern: str) -> list[str]:
        try:
            return sorted(p.stem for p in Path(folder).glob(pattern))
        except OSError:
            return []

    return KeyPolicy(
        {
            "username": "downstream",
            "admin": True,
            "server_cdm": True,
            "server_vault": True,
            "server_accounts": True,
            "server_proxy": True,
            "devices": _device_names(core_config.directories.wvds, "*.wvd"),
            "playready_devices": _device_names(core_config.directories.prds, "*.prd"),
        },
        core_config.serve or {},
    )


def _response_payload_error(status: int, raw_text: str, headers: dict[str, str]) -> DownloaderError:
    try:
        payload = json.loads(raw_text) if raw_text else {}
    except ValueError:
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    if status == 429:
        err = DownloaderError("DownStream engine is busy: rate limit reached")
        asked = str(headers.get("Retry-After") or "60")
        err.retry_after = max(1, int(asked)) if asked.isdigit() else 60
        err.status = 429
        return err

    raw_stripped = raw_text.strip()
    is_html = raw_stripped.startswith("<") or "<html" in raw_stripped[:200].lower()
    try:
        fallback_phrase = HTTPStatus(status).phrase
    except ValueError:
        fallback_phrase = f"Request failed ({status})"
    default_msg = fallback_phrase if (not raw_stripped or is_html) else raw_stripped
    message = next(
        (
            value.strip()
            for key in ("message", "error", "detail")
            if isinstance((value := payload.get(key)), str) and value.strip()
        ),
        default_msg,
    )
    message = no_credentials(message)[:500]
    reference = no_credentials(str(payload.get("ref") or "").strip())[:490]
    if reference and reference not in message:
        suffix = f" (ref {reference})"
        message = f"{message[: 500 - len(suffix)].rstrip()}{suffix}"
    details = payload.get("details") or {}
    service = str(details.get("service") or "").strip() if isinstance(details, dict) else ""
    provider_auth_failed = payload.get("error_code") == "AUTH_FAILED"
    code = str(payload.get("error_code") or "")
    proxy_refused = False
    if code in PASSING:
        message = f"{message.strip()[:480]} ({code})"
    if status == 401:
        if provider_auth_failed:
            message = f"{message}. Check this service's sign-in/session in DownStream."
        else:
            message = "Downloader rejected the internal API key — check Settings › Downloader."
    if not provider_auth_failed and PROXY_REFUSED.search(message):
        proxy_refused = True
        message = f"{message} ({PROXY_HINT})"
    if not provider_auth_failed and "requested CDM is not permitted" in message:
        message = (
            "DownStream refused to pick the CDM device named in --cdm: allow it in downstream.yaml "
            "with serve: cdm_overrides: true (or a list of devices)."
        )
    owner = f"{service} through Downloader" if service else "Downloader"
    err = DownloaderError(no_credentials(f"{owner}: HTTP {status}: {message}"))
    err.status = status
    err.error_code = "AUTH_FAILED" if provider_auth_failed else code
    err.proxy_refused = proxy_refused  # type: ignore[attr-defined]
    return err


def _extract_timeout(raw_timeout: Any) -> float | None:
    if raw_timeout is None:
        return 120.0
    if isinstance(raw_timeout, (tuple, list)) and raw_timeout:
        return float(raw_timeout[-1])
    return float(raw_timeout)


async def _dispatch_in_process(
    method: str,
    path: str,
    *,
    body_json: Any = None,
    params: dict[str, Any] | None = None,
    secret: str | None = None,
) -> dict[str, Any]:
    from downstream.downloader.core.api.errors import APIError, build_error_response, handle_api_exception

    from downstream.downloader.core import config as core_config_module

    if core_config_module.config_load_error and not path.startswith("/api/dashboard/drain"):
        err = DownloaderError(core_config_module.config_load_error)
        err.status = 503
        raise err

    upper = method.upper()
    clean_path, _, query_str = path.partition("?")
    merged_params: dict[str, Any] = dict(params or {})
    if query_str:
        from urllib.parse import parse_qsl

        for k, v in parse_qsl(query_str, keep_blank_values=True):
            merged_params.setdefault(k, v)

    matched_handler = None
    canonical = clean_path
    match_params: dict[str, str] = {}
    for route_method, route_canonical, pattern, handler in _get_route_table():
        if route_method != upper:
            continue
        if m := pattern.match(clean_path):
            matched_handler = handler
            canonical = route_canonical
            match_params = m.groupdict()
            break
    if matched_handler is None:
        err = DownloaderError(f"Downloader: HTTP 404: Unknown internal route {upper} {clean_path}")
        err.status = 404
        raise err

    headers: dict[str, str] = {}
    if secret:
        headers["X-Secret-Key"] = secret
    req = _InternalRequest(
        upper,
        clean_path,
        canonical,
        match_params,
        body_json=body_json,
        params=merged_params,
        headers=headers,
        app_state=_get_app_state(),
        internal_policy=internal_policy(),
    )
    try:
        response = await matched_handler(req)
    except APIError as api_err:
        response = build_error_response(api_err)
    except web.HTTPException as http_err:
        text = http_err.text or http_err.reason or ""
        raise _response_payload_error(http_err.status, text, dict(http_err.headers)) from None
    except Exception as exc:
        response = handle_api_exception(exc)

    status = getattr(response, "status", 200)
    raw_body = getattr(response, "body", b"")
    text = (
        raw_body.decode("utf-8", errors="replace") if isinstance(raw_body, (bytes, bytearray)) else str(raw_body or "")
    )
    if status >= 400:
        raise _response_payload_error(status, text, dict(getattr(response, "headers", {})))
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {"data": parsed}


def engine_paths() -> dict[str, Path]:
    """Return the live in-process downloader directories directly from core.config."""
    from downstream.downloader.core import config as core_config_module

    cfg = core_config_module.config
    cfg_path = core_config_module.get_config_path() or (cfg.directories.user_configs / cfg._Filenames.root_config)
    return {
        "config": Path(cfg_path),
        "cookies": Path(cfg.directories.cookies),
        "cache": Path(cfg.directories.cache),
        "temp": Path(cfg.directories.temp),
        "downloads": Path(cfg.directories.downloads),
        "wvds": Path(cfg.directories.wvds),
        "prds": Path(cfg.directories.prds),
    }


def engine_tail(lines: int = 400, sep: str = "\n") -> str:
    """Return the most recent in-process downloader log lines from the shared RingLogHandler."""
    from downstream.downloader.core.api.stats import ring

    records = ring.since(0)[-lines:]
    formatted = [
        f"{r.get('ts', '')} {r.get('level', '')} {r.get('logger', '')}: {r.get('msg', '')}".strip() for r in records
    ]
    return sep.join(formatted)


class Downloader:
    """In-process engine facade replacing both local subprocess and remote HTTP backend modes."""

    name = ""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.started = datetime.now(timezone.utc)
        self.settings: dict[str, Any] = {}
        self._services: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._remote: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._config: tuple[float, dict[str, Any]] = (0.0, {})
        self._down: dict[str, tuple[float, DownloaderError]] = {}
        self._cache_lock = threading.Lock()
        self.proxy_refused = ""

    @property
    def mode(self) -> str:
        explicit = str(self.settings.get("downloader_mode") or "").strip().lower()
        if explicit in ("local", "remote"):
            return explicit
        return "remote" if self.settings.get("downloader_url") else "local"

    def configure(self, settings: dict[str, Any]) -> None:
        self.settings = settings if isinstance(settings, dict) else {}
        self._services = (0.0, [])
        self._remote = (0.0, [])
        with self._cache_lock:
            self._config = (0.0, {})
            self._down = {}

    def paths(self) -> dict[str, Path]:
        return engine_paths()

    def cookies_dir(self) -> Path:
        return engine_paths()["cookies"]

    def tail(self, lines: int = 400, sep: str = "\n") -> str:
        return engine_tail(lines, sep)

    def cached_get(self, path: str, *, cache_404: bool = False) -> dict[str, Any]:
        down = self._down
        at, error = down.get(path, (0.0, None))
        if error and time.monotonic() - at < 60:
            raise error
        try:
            payload = self.call("GET", path)
            down.pop(path, None)
            return payload
        except DownloaderError as e:
            if "unreachable" in str(e) or (cache_404 and getattr(e, "status", None) == 404):
                down[path] = (time.monotonic(), e)
            raise

    def _reject_remote_backend(self) -> None:
        if self.name or self.mode == "remote":
            raise DownloaderError(
                "Remote downloader backends are not supported in single-process DownStream: "
                "use the embedded engine or configure a remote_services relay in downstream.yaml"
            )

    def call(self, method: str, path: str, secret: str | None = None, **kwargs: Any) -> dict[str, Any]:
        self._reject_remote_backend()
        if path in (
            "/api/search",
            "/api/list-titles",
            "/api/list-tracks",
        ) and isinstance(kwargs.get("json"), dict):
            kwargs["json"] = self.relayed(kwargs["json"])
        timeout = _extract_timeout(kwargs.pop("timeout", 120.0))
        body_json = kwargs.pop("json", None)
        params = kwargs.pop("params", None)
        coro = _dispatch_in_process(
            method,
            path,
            body_json=body_json,
            params=params,
            secret=secret,
        )
        try:
            return run_on_server_loop(coro, timeout=timeout)
        except DownloaderError as exc:
            if getattr(exc, "proxy_refused", False):
                self.proxy_refused = PROXY_HINT
            raise
        except TimeoutError as exc:
            raise DownloaderError(f"Downloader timed out handling {method} {path}") from exc

    async def acall(self, method: str, path: str, secret: str | None = None, **kwargs: Any) -> dict[str, Any]:
        """Async entry point for aiohttp handlers already running on the unified server event loop."""
        self._reject_remote_backend()
        if path in (
            "/api/search",
            "/api/list-titles",
            "/api/list-tracks",
        ) and isinstance(kwargs.get("json"), dict):
            kwargs["json"] = await asyncio.to_thread(self.relayed, kwargs["json"])
        return await _dispatch_in_process(
            method,
            path,
            body_json=kwargs.pop("json", None),
            params=kwargs.pop("params", None),
            secret=secret,
        )

    def logins(self) -> list[dict[str, Any]]:
        try:
            payload = self.call("GET", "/api/remote/logins", timeout=(2, 4))
        except DownloaderError:
            return []
        logins = payload.get("logins") or [] if isinstance(payload, dict) else []
        result: list[dict[str, Any]] = []
        for login in logins if isinstance(logins, list) else []:
            if not isinstance(login, dict):
                continue
            approval = login.get("approval")
            message = approval.get("message") if isinstance(approval, dict) else None
            observation = authentication_observation(login.get("authentication"))
            item: dict[str, Any] = {
                "id": str(login.get("id") or "")[:128],
                "service": str(login.get("service") or "")[:64],
            }
            if isinstance(message, str) and message:
                item["approval"] = {"message": message[:2000]}
            if observation is not None:
                item["authentication"] = observation
            if (item.get("approval") or observation is not None) and item["service"]:
                result.append(item)
        return result

    def approvals(self) -> list[dict[str, str]]:
        return [
            {"service": login["service"], "message": login["approval"]["message"]}
            for login in self.logins()
            if login.get("approval")
        ]

    def services(self) -> list[dict[str, Any]]:
        fetched, services = self._services
        if not services or time.monotonic() - fetched > 600:
            services = self.cached_get("/api/services")["services"]
            self._services = (time.monotonic(), services)
        return services

    def remote_services(self) -> list[dict[str, Any]]:
        until, servers = self._remote
        if time.monotonic() >= until:
            servers, keep = [], 600
            try:
                names = self.config().get("remote_services")
            except DownloaderError:
                names, keep = None, 60
            for name in names if isinstance(names, list) else []:
                try:
                    servers.append(
                        {
                            "name": name,
                            "services": self.call("GET", "/api/services", params={"remote": name}).get("services")
                            or [],
                        }
                    )
                except DownloaderError:
                    keep = 60
            self._remote = (time.monotonic() + keep, servers)
        return servers

    def health(self) -> dict[str, Any]:
        return self.call("GET", "/api/health")

    def tools(self) -> list[dict[str, Any]]:
        return self.call("GET", "/api/env/check")["checks"]

    def jobs(self) -> list[dict[str, Any]]:
        return self.call("GET", "/api/download/jobs")["jobs"]

    def restart(self, dashboard_key: str = "") -> None:
        """Reload downstream.yaml in-process and refresh caches without restarting a subprocess."""
        from downstream.downloader.core import config as core_config_module
        from downstream.downloader.core.api.download_manager import get_download_manager
        from downstream.downloader.core.api.handlers import reset_remote_pool
        from downstream.downloader.core.api.session_store import get_session_store
        from downstream.downloader.core.proxies.proxy import CATALOGUES

        if self.name or self.mode == "remote":
            raise DownloaderError("A remote downloader serve is restarted where it runs")

        drain_via_api = False
        local_drain = False
        store = get_session_store()
        try:
            if dashboard_key:
                try:
                    drained = self.call("POST", "/api/dashboard/drain", secret=dashboard_key)
                except DownloaderError:
                    drained = None
                if isinstance(drained, dict):
                    drain_via_api = True
                    if (drained.get("jobs") or {}).get("downloading") or drained.get("sessions"):
                        raise DownloaderError("Downloader is still downloading: restart it once it is done")
            if not drain_via_api:
                if hasattr(store, "start_drain"):
                    store.start_drain()
                    local_drain = True

            manager = get_download_manager()
            active_jobs = sum(
                1
                for j in manager.list_jobs()
                if getattr(getattr(j, "status", None), "value", str(getattr(j, "status", "")))
                in ("downloading", "queued")
            )
            active_sessions = len(store.list())
            if active_jobs or active_sessions:
                raise DownloaderError("Downloader is still downloading: restart it once it is done")

            from downstream.downloader.core import services as services_module

            cfg_path = core_config_module.get_config_path()
            reloaded = None
            if cfg_path and cfg_path.is_file():
                try:
                    reloaded = core_config_module.Config.from_yaml(cfg_path)
                except (Exception, SystemExit) as exc:
                    raise DownloaderError(f"Could not reload downstream.yaml: {no_credentials(exc)}") from None

            async def _apply_on_loop() -> None:
                app_state = _get_app_state()
                if reloaded is not None:
                    check_topology = app_state.get("_check_reload_topology")
                    if callable(check_topology):
                        reasons = check_topology(reloaded)
                        if reasons:
                            raise DownloaderError(
                                "Restart the DownStream server process to apply changes to: " + ", ".join(reasons)
                            )
                    core_config_module.config.__dict__.update(reloaded.__dict__)
                    core_config_module.config_path = cfg_path
                    core_config_module.config_load_error = None
                elif cfg_path is None:
                    core_config_module.config_load_error = None
                CATALOGUES.clear()
                reload_serve = app_state.get("_reload_serve_config")
                if callable(reload_serve):
                    reload_serve()
                with suppress(Exception):
                    reset_remote_pool()

            run_on_server_loop(_apply_on_loop(), timeout=10.0)
            # Re-discover and reload changed services off the event loop (still drained) so git/import I/O never blocks aiohttp.
            with services_module.RELOAD_LOCK:
                from downstream.downloader.core import service_repo

                old_paths = {p.parent.stem: p for p in services_module.SERVICES}
                old_tags = set(old_paths) | set(services_module.MODULES)
                old_commits = dict(services_module.LOADED_COMMITS)
                new_paths_list, new_shadowed = services_module.discover_services()
                new_paths = {p.parent.stem: p for p in new_paths_list}
                changed_tags = (old_tags ^ set(new_paths)) | {
                    t for t in (set(old_paths) & set(new_paths)) if old_paths[t] != new_paths[t]
                }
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
            self.started = datetime.now(timezone.utc)
            self.configure(self.settings)
        finally:
            if drain_via_api and dashboard_key:
                with suppress(DownloaderError):
                    self.call("DELETE", "/api/dashboard/drain", secret=dashboard_key)
            if local_drain and hasattr(store, "stop_drain"):
                with suppress(Exception):
                    store.stop_drain()

    def dashboard(self, dashboard_key: str, what: str = "status", **params: Any) -> dict[str, Any] | None:
        if not dashboard_key:
            return None
        try:
            return self.call(
                "GET",
                f"/api/dashboard/{what}",
                secret=dashboard_key or None,
                params=params or None,
            )
        except DownloaderError:
            return None

    def remote_logins(self) -> list[dict[str, Any]]:
        return self.call("GET", "/api/remote/logins").get("logins") or []

    def dl_config(self) -> dict[str, Any]:
        dl = self.config().get("dl")
        return dl if isinstance(dl, dict) else {}

    def cdm_config(self) -> dict[str, Any]:
        from downstream.downloader.core.config import config as core_config

        cfg_cdm = self.config().get("cdm")
        if isinstance(cfg_cdm, dict) and cfg_cdm:
            return cfg_cdm
        return dict(core_config.cdm or {}) if isinstance(core_config.cdm, dict) else {}

    def config(self) -> dict[str, Any]:
        with self._cache_lock:
            fetched, cfg = self._config
            down = self._down
        if not fetched or time.monotonic() - fetched > 600:
            payload = self.cached_get("/api/config", cache_404=True)
            if not isinstance(payload, dict) or not isinstance(payload.get("config"), dict):
                return {}
            cfg = payload["config"]
            now = time.monotonic()
            with self._cache_lock:
                if self._down is down:
                    self._config = (now, cfg)
        return cfg

    def relayed(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("remote") is not True:
            return payload
        names = self.config().get("remote_services")
        names = names if isinstance(names, list) else []
        server = payload.get("server") or (names[0] if len(names) == 1 else None)
        if not server:
            raise DownloaderError(
                "--remote needs --server: name one of remote_services in downstream.yaml"
                if names
                else "--remote needs a server in remote_services of downstream.yaml"
            )
        return {**{k: v for k, v in payload.items() if k != "server"}, "remote": server}

    def download(self, payload: dict[str, Any]) -> str:
        payload = self.relayed(payload)
        if not payload.get("remote"):
            catalogue = self.call("GET", "/api/services")
            tag = str(payload.get("service") or "")
            for error in catalogue.get("load_errors") or []:
                if isinstance(error, str) and error.partition(":")[0].casefold() == tag.casefold():
                    if module := re.search(r"No module named '([A-Za-z0-9_.]+)'", error):
                        raise DownloaderError(
                            f"{tag} did not load in DownStream: the Python module {module[1]} is missing. "
                            "Check the startup log for details."
                        )
                    raise DownloaderError(f"{tag} did not load in DownStream: check the startup log for details.")
        return self.call("POST", "/api/download", json=payload)["job_id"]

    def job(self, job_id: str) -> dict[str, Any]:
        return self.call("GET", f"/api/download/jobs/{job_id}")

    def cancel(self, job_id: str) -> None:
        self.call("DELETE", f"/api/download/jobs/{job_id}")

    def close(self) -> None:
        return None

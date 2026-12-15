"""Shared HTTP transport primitives, middleware, decorators, and request parsing for core/api."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from aiohttp import web
from aiohttp.http import SERVER_SOFTWARE

from downstream.downloader.core.api.errors import (
    APIError,
    build_error_response,
    categorize_exception,
    handle_api_exception,
)
from downstream.downloader.core.api.sanitize import sanitize_log
from downstream.downloader.core.remote_protocol import APIErrorCode

if TYPE_CHECKING:
    from downstream.downloader.core.engine import Engine

log = logging.getLogger("api")

# Route handler signature: takes the request, returns a response (streamed or complete).
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

JOB_EVENTS_ROUTE = "/api/download/jobs/{job_id}/events"
DASHBOARD_PREFIX = "/api/dashboard/"
DASHBOARD_EVENTS_ROUTE = DASHBOARD_PREFIX + "events"
SSE_QUERY_KEY_ROUTES = {JOB_EVENTS_ROUTE, DASHBOARD_EVENTS_ROUTE}

CORS_HEADERS = {
    "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, X-Secret-Key, Authorization",
    "Access-Control-Max-Age": "3600",
    "Access-Control-Expose-Headers": "Retry-After, X-RateLimit-Limit, X-RateLimit-Remaining, X-RateLimit-Reset",
}


def _configured_cors_origins(request: web.Request) -> list[str] | None:
    """Read optional ``serve.cors_origins`` from the request's runtime or global config."""
    app = getattr(request, "app", None)
    runtime = app.get("server_runtime") if isinstance(app, Mapping) else None
    raw_serve = getattr(runtime, "raw_serve", None) if runtime is not None else None
    if not isinstance(raw_serve, Mapping):
        from downstream.downloader.core.config import config

        raw_serve = config.serve if isinstance(config.serve, Mapping) else {}
    raw = raw_serve.get("cors_origins")
    if raw is None:
        return None
    if isinstance(raw, str):
        return [part.strip().rstrip("/") for part in raw.split(",") if part.strip()]
    if isinstance(raw, (list, tuple, set)):
        return [str(part).strip().rstrip("/") for part in raw if isinstance(part, str) and part.strip()]
    return []


def _is_loopback_origin(origin: str) -> bool:
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    return (
        parts.scheme in ("http", "https")
        and parts.hostname in ("localhost", "127.0.0.1", "::1")
        and not parts.path
        and not parts.query
        and not parts.fragment
        and parts.username is None
        and parts.password is None
    )


def _is_same_origin(request: web.Request, origin: str) -> bool:
    host = getattr(request, "host", "") or ""
    scheme = getattr(request, "scheme", "") or ""
    return bool(host and scheme and origin.rstrip("/") == f"{scheme}://{host}")


def cors_headers_for(request: web.Request) -> dict[str, str]:
    """Return CORS response headers scoped to ``serve.cors_origins`` or loopback/same-origin by default."""
    headers = dict(CORS_HEADERS)
    origin = (request.headers.get("Origin") or "").strip()
    configured = _configured_cors_origins(request)
    if configured is not None:
        if "*" in configured:
            headers["Access-Control-Allow-Origin"] = "*"
            return headers
        headers["Vary"] = "Origin"
        if origin and origin.rstrip("/") in configured:
            headers["Access-Control-Allow-Origin"] = origin
        return headers
    headers["Vary"] = "Origin"
    if origin and (_is_loopback_origin(origin) or _is_same_origin(request, origin)):
        headers["Access-Control-Allow-Origin"] = origin
    return headers


MAX_LOGIN_BODY_BYTES = 8 * 1024 * 1024
HEARTBEAT_INTERVAL = 30.0
PROFILE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def request_secret_key(request: web.Request) -> str | None:
    """The caller's API key: the X-Secret-Key header, or the SSE secret_key query param."""
    key = request.headers.get("X-Secret-Key")
    if not key:
        route = getattr(request.match_info, "route", None)
        resource = route.resource if route is not None else None
        if resource is not None:
            canonical = resource.canonical
            try:
                prefix = str(request.app.get("_subapp_prefix") or "")
            except AssertionError:
                prefix = ""
            full_canonical = f"{prefix}{canonical}" if prefix and not canonical.startswith(prefix) else canonical
            if canonical in SSE_QUERY_KEY_ROUTES or full_canonical in SSE_QUERY_KEY_ROUTES:
                key = request.query.get("secret_key")
    return key


@web.middleware
async def cors_middleware(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    """Add origin-restricted CORS headers to API responses."""
    response: web.StreamResponse
    if request.method == "OPTIONS":
        response = web.Response()
    else:
        response = await handler(request)

    if not response.prepared:
        response.headers.update(cors_headers_for(request))
    return response


@web.middleware
async def no_5xx_middleware(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    """Answer an uncaught exception or any unsent 5xx (a CDM subapplication's own) as a 422; see errors.py."""
    try:
        response = await handler(request)
    except (Exception, SystemExit) as e:
        if isinstance(e, web.HTTPException) and e.status < 500:
            raise
        # the exception text can hold a caller's key, so the answer gets a generic message
        log.exception(f"Unhandled error in {sanitize_log(request.path)}")
        error = categorize_exception(e) if isinstance(e, SystemExit) else None
        response = build_error_response(error or APIError(APIErrorCode.INTERNAL_ERROR, "Internal server error"))
    if response.status >= 500 and not response.prepared:
        response.set_status(APIError.default_http_status(APIErrorCode.INTERNAL_ERROR))
    return response


async def generic_server_header(request: web.Request, response: web.StreamResponse) -> None:
    """Replace aiohttp's default Server header, which names the Python and aiohttp versions.

    A prepare signal also reaches raised and streamed responses, which a middleware never sees.
    API routes drop the CDM middleware's stamp too; the CDM routes keep it for their clients.
    """
    if request.path.startswith("/api/") or response.headers.get("Server") == SERVER_SOFTWARE:
        response.headers["Server"] = "downstream"


def api_handler(handler: Handler) -> Handler:
    """Wrap a route handler so any raised APIError becomes a structured error response."""

    @functools.wraps(handler)
    async def wrapper(request: web.Request) -> web.StreamResponse:
        try:
            return await handler(request)
        except APIError as e:
            return build_error_response(e, request.app.get("debug_api", False))

    return wrapper


def categorized(handler: Handler) -> Handler:
    """Answer an exception that is not an APIError as its category, with the route name as the operation."""
    operation = handler.__name__
    label = f"Error in {operation.replace('_', ' ')}"

    @functools.wraps(handler)
    async def wrapper(request: web.Request) -> web.StreamResponse:
        try:
            return await handler(request)
        except APIError:
            raise
        except Exception as e:
            log.exception(label)
            return handle_api_exception(
                e, context={"operation": operation}, debug_mode=request.app.get("debug_api", False)
            )

    return wrapper


async def json_body(request: web.Request, max_size: int | None = None) -> Any:
    """The request's JSON object; raises INVALID_INPUT when it does not parse or is not an object.

    ``max_size`` replaces the body limit of the application for this read.
    """
    try:
        data = await (request.clone(client_max_size=max_size) if max_size else request).json()
    except Exception as e:
        raise APIError(APIErrorCode.INVALID_INPUT, "Invalid JSON request body", details={"error": str(e)}) from e
    if not isinstance(data, dict):
        raise APIError(APIErrorCode.INVALID_INPUT, "The request body must be a JSON object")
    request["json_body"] = data
    return data


_detached_tasks: set[asyncio.Task[Any]] = set()


def _detach_heartbeat_task(task: asyncio.Task[Any], path: str) -> None:
    """Keep a detached handler task referenced until done and consume any late exception."""
    _detached_tasks.add(task)

    def _on_done(done_task: asyncio.Task[Any]) -> None:
        _detached_tasks.discard(done_task)
        if done_task.cancelled():
            return
        exc = done_task.exception()
        if exc is not None:
            log.debug("Detached handler for %s ended with %s: %s", sanitize_log(path), type(exc).__name__, exc)

    task.add_done_callback(_on_done)


def heartbeat(handler: Handler) -> Handler:
    """Keep the connection alive through reverse proxies during a long-running handler.

    Wait up to ``HEARTBEAT_INTERVAL`` seconds for ``handler`` to finish. When it does,
    return its response untouched (same status code and headers). When it does not, open
    a 200 chunked ``application/json`` stream and write a JSON-whitespace newline every
    ``HEARTBEAT_INTERVAL`` seconds until it finishes, then write the final JSON body.
    """

    async def guarded(request: web.Request) -> web.StreamResponse:
        # a SystemExit leaving any task is re-raised into the event loop, so it must stop inside the task
        try:
            return await handler(request)
        except SystemExit as e:
            log.exception(f"Service exited in {sanitize_log(request.path)}")
            raise categorize_exception(e) from e

    @functools.wraps(handler)
    async def wrapper(request: web.Request) -> web.StreamResponse:
        task = asyncio.ensure_future(guarded(request))
        try:
            done, _ = await asyncio.wait({task}, timeout=HEARTBEAT_INTERVAL)
            if done:
                return task.result()

            headers = {"Content-Type": "application/json", "X-Accel-Buffering": "no", **cors_headers_for(request)}
            response = web.StreamResponse(headers=headers)
            try:
                await response.prepare(request)
                while not done:
                    await response.write(b"\n")
                    done, _ = await asyncio.wait({task}, timeout=HEARTBEAT_INTERVAL)
            except ConnectionResetError:
                _detach_heartbeat_task(task, request.path)
                log.info(f"Client left {request.path} before the response was ready; the work continues")
                return response
        except asyncio.CancelledError:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            raise
        debug_mode = request.app.get("debug_api", False)
        try:
            result = task.result()
        except APIError as e:
            result = build_error_response(e, debug_mode)
        except Exception as e:
            log.exception(f"Error in {request.path}")
            result = handle_api_exception(e, debug_mode=debug_mode)
        response["late_status"] = result.status
        response["error"] = result.get("error")
        body = result.body if isinstance(result, web.Response) else None
        try:
            await response.write(bytes(body) if isinstance(body, (bytes, bytearray)) else b"{}")
            await response.write_eof()
        except ConnectionResetError:
            log.info(f"Client left {request.path} before the final response was written")
        return response

    return wrapper


def request_engine(request: web.Request) -> Engine:
    """Resolve the Engine attached to *request.app*, creating one backed by app['relay_stop'] if needed."""
    from downstream.downloader.core.engine import EmbeddedEngine, get_default_engine

    app = getattr(request, "app", None)
    if not isinstance(app, Mapping):
        return get_default_engine()
    if "engine" in app and app["engine"] is not None:
        return app["engine"]
    if "relay_stop" in app:
        engine = EmbeddedEngine(relay_stop=app["relay_stop"])
        if isinstance(app, web.Application):
            app["engine"] = engine
        return engine
    return get_default_engine()


def client_profile(data: dict[str, Any]) -> str | None:
    """The request's ``profile``, or an INVALID_INPUT error when it could name a path."""
    profile = data.get("profile")
    if profile is None or profile == "":
        return None
    if not isinstance(profile, str) or not PROFILE_RE.fullmatch(profile) or profile in (".", ".."):
        raise APIError(APIErrorCode.INVALID_INPUT, "profile must be a plain name: letters, digits, '_', '-' or '.'.")
    return profile


def require_fields(data: dict[str, Any], *names: str) -> None:
    """Raise INVALID_INPUT for the first missing/falsy required field."""
    for name in names:
        if not data.get(name):
            raise APIError(
                APIErrorCode.INVALID_INPUT,
                f"Missing required parameter: {name}",
                details={"missing_parameter": name},
            )


def _poll_cursor(before: int, items: list[dict[str, Any]]) -> int:
    """Cursor for the next poll, from the buffer's seq read *before* its ``since()`` call.

    This poll or the next one returns a record added between the two reads; no poll skips it.
    """
    return max(before, items[-1]["seq"]) if items else before


def _since(request: web.Request) -> int:
    """The ``since`` cursor of a poll; 0 (everything) when it is missing or not a number."""
    try:
        return int(request.query.get("since", 0))
    except ValueError:
        return 0

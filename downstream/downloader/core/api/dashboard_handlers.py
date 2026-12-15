"""HTTP adapters and preflight health probes for the ``/api/dashboard/*`` developer dashboard."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter
from collections.abc import Iterable
from typing import Any

from aiohttp import web

from downstream.downloader.core.api import auth_policy, job_handlers, service_catalogue
from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.api.http import _poll_cursor, _since, api_handler, cors_headers_for, request_engine
from downstream.downloader.core.api.key_policy import KeyPolicy, api_keys, named_services
from downstream.downloader.core.binaries import binary_version
from downstream.downloader.core.config import config
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.downloader.core.services import Services
from downstream.downloader.core.utils.redact import redact_text

log = logging.getLogger("api")

HEALTH_CACHE_TTL = 30.0
HEALTH_PROBE_KID = "00000000000000000000000000000000"
HEALTH_DETAIL_MAX = 256
HEALTH_PROBE_TIMEOUT = 15.0
HEALTH_SECRET_MIN = 4
SECRET_KEYS = ("password", "passwd", "pwd", "token", "api_key", "apikey", "secret", "auth", "ssl_key_password")
_health_cache: dict[str, Any] = {}
_health_lock: asyncio.Lock | None = None


def configured_service_tags() -> list[str]:
    """The installed services this server names in its config, for the dashboard."""
    tags = Services.get_tags()
    allowed = named_services()
    if not allowed:
        return tags
    named = set(allowed)
    return [tag for tag in tags if tag in named]


def dashboard_status() -> dict[str, Any]:
    """Server-wide stats for the developer dashboard."""
    from downstream.downloader.core.api.download_manager import get_download_manager
    from downstream.downloader.core.api.session_store import get_session_store
    from downstream.downloader.core.api.stats import stats

    store = get_session_store()
    jobs = Counter(job.status.value for job in get_download_manager().list_jobs())
    return {
        **stats.to_dict(),
        "services": len(configured_service_tags()),
        "sessions": store.session_count,
        "max_sessions": store.max_sessions,
        "session_ttl": store.ttl,
        "jobs": dict(jobs),
        "draining": store.draining,
        **job_handlers.speed_limits(),
    }


@api_handler
async def dashboard_status_route(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/dashboard/status``."""
    status_payload = await request_engine(request).system.status(policy=KeyPolicy.internal())
    return web.json_response(status_payload)


async def dashboard_drain_start_handler(request: web.Request) -> web.Response:
    """Start a drain before a restart; answer with the status body."""
    from downstream.downloader.core.api.session_store import get_session_store

    get_session_store().start_drain()
    return web.json_response(dashboard_status())


@api_handler
async def dashboard_drain_start(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/dashboard/drain``."""
    return await dashboard_drain_start_handler(request)


async def dashboard_drain_stop_handler(request: web.Request) -> web.Response:
    """Cancel the drain; answer with the status body."""
    from downstream.downloader.core.api.session_store import get_session_store

    get_session_store().stop_drain()
    return web.json_response(dashboard_status())


@api_handler
async def dashboard_drain_stop(request: web.Request) -> web.Response:
    """HTTP adapter for ``DELETE /api/dashboard/drain``."""
    return await dashboard_drain_stop_handler(request)


@api_handler
async def dashboard_sessions(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/dashboard/sessions``."""
    sessions_payload = await request_engine(request).system.sessions(policy=KeyPolicy.internal())
    return web.json_response(sessions_payload)


async def dashboard_jobs_handler(request: web.Request) -> web.Response:
    """Every download job, not owner-scoped, so without the fields only a job's owner sees."""
    from downstream.downloader.core.api.download_manager import dashboard_job_view, get_download_manager

    return web.json_response(
        [dashboard_job_view(job.to_dict(include_full_details=True)) for job in get_download_manager().list_jobs()]
    )


@api_handler
async def dashboard_jobs(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/dashboard/jobs``."""
    return await dashboard_jobs_handler(request)


@api_handler
async def dashboard_logs(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/dashboard/logs``."""
    since = _since(request)
    page = await request_engine(request).system.logs(
        since=since,
        level=request.query.get("level"),
        logger=request.query.get("logger"),
        policy=KeyPolicy.internal(),
    )
    return web.json_response(page.to_dict())


async def dashboard_cdm_logs_handler(request: web.Request) -> web.Response:
    """CDM calls after `since` (seq), plus a snapshot of the open sessions of each live Cdm."""
    from downstream.downloader.core.api.stats import cdm_calls, cdm_sessions

    since = _since(request)
    before = cdm_calls.seq
    records = cdm_calls.since(since)
    return web.json_response(
        {"seq": _poll_cursor(before, records), "records": records, "sessions": cdm_sessions(request.app)}
    )


@api_handler
async def dashboard_cdm_logs(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/dashboard/cdm-logs``."""
    return await dashboard_cdm_logs_handler(request)


async def dashboard_session_logs_handler(request: web.Request) -> web.Response:
    """One remote session's mirrored service log, for an operator watching a failing auth."""
    from downstream.downloader.core.api.session_store import get_session_store

    session_id = request.match_info["session_id"]
    session = get_session_store().peek(session_id)
    if session is None:
        raise APIError(APIErrorCode.SESSION_NOT_FOUND, f"Remote session not found: {session_id}")
    since = _since(request)
    buffer = session.log_buffer
    before = buffer.last_seq if buffer else 0
    records = buffer.since(since) if buffer else []
    return web.json_response({"session_id": session_id, "records": records, "last_seq": _poll_cursor(before, records)})


@api_handler
async def dashboard_session_logs(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/dashboard/sessions/{session_id}/logs``."""
    return await dashboard_session_logs_handler(request)


async def dashboard_keys_handler(request: web.Request) -> web.Response:
    """Every configured API key: which key it is, what it may do, and what it has done."""
    from downstream.downloader.core.api.stats import key_id, mask_key, stats

    api_secret = str(config.serve.get("api_secret") or "")
    dashboard = auth_policy.dashboard_key() or ""

    def row(secret_key: str, role: str) -> dict[str, Any]:
        entry = stats.keys.get(key_id(secret_key))
        policy = KeyPolicy.of(secret_key)
        api_access = role != "dashboard" or policy.configured
        return {
            "id": key_id(secret_key),
            "role": role,
            "label": mask_key(secret_key),
            "services": policy.services if api_access else [],
            "server_cdm": policy.grant("server_cdm") if api_access else False,
            "server_cdm_max_height": policy.max_height_setting if api_access else None,
            "server_accounts": policy.grant("server_accounts") if api_access else False,
            "server_proxy": policy.grant("server_proxy") if api_access else False,
            "tier": policy.tier,
            "rate_limit": policy.rate_limit,
            "window_used": entry.window_used if entry else 0,
            "requests": entry.requests if entry else 0,
            "rejected": entry.rejected if entry else 0,
            "bytes_out": entry.bytes_out if entry else 0,
            "last_seen": entry.last_seen if entry else None,
        }

    def role_of(secret_key: str) -> str:
        if dashboard and secret_key == dashboard:
            return "dashboard"
        return "admin" if secret_key == api_secret else "user"

    keys = api_keys()
    for extra in (api_secret, dashboard):
        if extra and extra not in keys:
            keys.append(extra)
    return web.json_response([row(k, role_of(k)) for k in keys])


@api_handler
async def dashboard_keys(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/dashboard/keys``."""
    return await dashboard_keys_handler(request)


async def dashboard_services_handler(request: web.Request) -> web.Response:
    """Every service configured on this server, or every installed one with ``?all=1``, and its load state."""
    from downstream.downloader.core import services as services_module
    from downstream.downloader.core.api.download_manager import TERMINAL_STATUSES, get_download_manager
    from downstream.downloader.core.api.session_store import get_session_store
    from downstream.downloader.core.service_repo import head

    sessions = Counter(entry.service_tag for entry in get_session_store().list())
    jobs = Counter(job.service for job in get_download_manager().list_jobs() if job.status not in TERMINAL_STATUSES)
    errors = {err.split(":", 1)[0]: err for err in services_module.LOAD_ERRORS if ":" in err}

    tags = Services.get_tags() if request.query.get("all") == "1" else configured_service_tags()
    catalogue = await asyncio.to_thread(
        service_catalogue.service_catalogue, [tag for tag in tags if tag in services_module.MODULES]
    )
    staged_sources = {
        source
        for tag in tags
        if tag in services_module.PENDING and (source := services_module.service_source_dir(tag)) is not None
    }

    def _read_staged_commits() -> dict[Any, str | None]:
        return {source: head(source) if (source / ".git").exists() else None for source in staged_sources}

    staged_commits: dict[Any, str | None] = await asyncio.to_thread(_read_staged_commits) if staged_sources else {}
    rows = []
    for tag in tags:
        error = errors.get(tag)
        staged = tag in services_module.PENDING
        row: dict[str, Any] = {
            **catalogue.get(tag, service_catalogue.SERVICE_DEFAULTS),
            "tag": tag,
            "state": "failed" if error else "staged" if staged else "loaded",
            "error": error,
            "commit": services_module.LOADED_COMMITS.get(tag),
            "staged_commit": None,
            "staged_since": services_module.PENDING_SINCE.get(tag),
            "sessions": sessions.get(tag, 0),
            "jobs": jobs.get(tag, 0),
        }
        if staged:
            source = services_module.service_source_dir(tag)
            row["staged_commit"] = staged_commits.get(source)
        if (accounts := auth_policy.server_account_regions(tag)) is not None:
            row["server_accounts"] = accounts
        rows.append(row)
    return web.json_response(rows)


@api_handler
async def dashboard_services(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/dashboard/services``."""
    return await dashboard_services_handler(request)


def config_secrets(section: Any, nested: bool = False) -> list[str]:
    """Values in a vault or proxy config that must never reach a health detail."""
    if isinstance(section, dict):
        items: Iterable[tuple[Any, Any]] = section.items()
    elif isinstance(section, (list, tuple)):
        items = [(None, value) for value in section]
    else:
        return [str(section)] if nested and section is not None else []

    found: list[str] = []
    for key, value in items:
        if isinstance(value, (dict, list, tuple)):
            found += config_secrets(value, nested=True)
        elif value is not None and (nested or (isinstance(key, str) and key.lower() in SECRET_KEYS)):
            found.append(str(value))
    return [secret for secret in found if len(secret) >= HEALTH_SECRET_MIN]


def health_check(check_id: str, label: str, probe: Any, secrets: Iterable[str] = ()) -> dict[str, Any]:
    """Time one health probe and turn any exception into a failed check."""
    started = time.perf_counter()
    try:
        status, detail = probe()
    except Exception as e:
        status, detail = "fail", f"{type(e).__name__}: {e}"
    masked = redact_text(detail, secrets) or ""
    if len(masked) > HEALTH_DETAIL_MAX:
        masked = masked[:HEALTH_DETAIL_MAX] + "…"
    return {
        "id": check_id,
        "label": label,
        "status": status,
        "detail": masked,
        "ms": round((time.perf_counter() - started) * 1000, 1),
    }


def run_health_checks(checks: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Probe binaries, CDM devices, key vaults and proxy providers. Blocking; run in a thread."""
    from downstream.downloader.commands.env import get_dependencies
    from downstream.downloader.core.proxies.resolve import initialize_proxy_providers

    if checks is None:
        checks = []

    for dep in (d for d in get_dependencies() if d["cat"] != "Player"):
        binary = dep["binary"]

        def probe(binary: Any = binary, dep: Any = dep) -> tuple[str, str]:
            if not binary:
                return ("fail" if dep["required"] else "warn", "not found on PATH")
            version = binary_version(binary) or "unknown version"
            return "ok", f"{version} · {binary}"

        checks.append(health_check(dep["name"].lower(), dep["name"], probe))

    def cdm_probe() -> tuple[str, str]:
        wvds = list(config.directories.wvds.glob("*.wvd"))
        prds = list(config.directories.prds.glob("*.prd"))
        if not wvds and not prds:
            return ("fail" if config.cdm else "warn", "no .wvd or .prd device files found")
        return "ok", f"{len(wvds)} Widevine, {len(prds)} PlayReady"

    checks.append(health_check("cdm", "CDM devices", cdm_probe))

    probe_service = next(iter(Services.get_tags()), "health")
    for vault_config in config.key_vaults or []:
        name = vault_config.get("name") or vault_config.get("type", "vault")

        def vault_probe(vault_config: Any = vault_config) -> tuple[str, str]:
            from downstream.downloader.core.vaults import load_config_vaults

            vaults, failed = load_config_vaults(probe_service, [vault_config])
            try:
                if failed:
                    raise next(iter(failed.values()))
                return "ok", vaults.probe(HEALTH_PROBE_KID)
            finally:
                vaults.close()

        checks.append(health_check(f"vault:{name}", f"vault {name}", vault_probe, config_secrets(vault_config)))

    def bad_keys_probe() -> tuple[str, str]:
        from downstream.downloader.core.vaults import flag_stores

        if not config.key_vaults:
            return "ok", "no vaults configured"
        local = flag_stores(config.key_vaults)
        if local:
            return "ok", f"flags stored in {', '.join(local)}"
        return "warn", "no SQLite vault, so a content key a client proves wrong cannot be flagged"

    checks.append(health_check("bad_keys", "bad content key flags", bad_keys_probe))

    def proxy_probe() -> tuple[str, str]:
        providers = initialize_proxy_providers(raise_errors=True, quiet=True)
        if not providers:
            return "ok", "none configured"
        return "ok", ", ".join(f"{type(p).__name__} ({p!r})" for p in providers)

    if config.proxy_providers:
        checks.append(health_check("proxies", "proxy providers", proxy_probe, config_secrets(config.proxy_providers)))

    return checks


async def dashboard_health_handler(request: web.Request) -> web.Response:
    """Preflight: can this instance finish a download?"""
    global _health_lock
    if _health_lock is None:
        _health_lock = asyncio.Lock()
    async with _health_lock:
        now = time.time()
        cached = _health_cache.get("payload")
        if cached and now - _health_cache.get("at", 0.0) < HEALTH_CACHE_TTL:
            return web.json_response(cached)

        checks: list[dict[str, Any]] = []
        try:
            await asyncio.wait_for(asyncio.to_thread(run_health_checks, checks), HEALTH_PROBE_TIMEOUT)
        except TimeoutError:
            checks = list(checks)
            checks.append(
                {
                    "id": "probe",
                    "label": "health probe",
                    "status": "fail",
                    "detail": f"timed out after {HEALTH_PROBE_TIMEOUT:.0f}s with {len(checks)} checks done",
                    "ms": round(HEALTH_PROBE_TIMEOUT * 1000, 1),
                }
            )
        statuses = {c["status"] for c in checks}
        payload = {
            "generated_at": now,
            "status": "failing" if "fail" in statuses else "degraded" if "warn" in statuses else "ok",
            "checks": checks,
        }
        _health_cache.update(at=now, payload=payload)
        return web.json_response(payload)


@api_handler
async def dashboard_health(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/dashboard/health``."""
    return await dashboard_health_handler(request)


async def dashboard_events_handler(request: web.Request) -> web.StreamResponse:
    """Server-wide SSE event stream: `log`, `session` and `job` events, plus `stats` every 5 s."""
    from downstream.downloader.core.api.events import bus

    if "since" in request.query:
        since = _since(request)
        status = dashboard_status()
        before = bus.seq
        events = bus.since(since)
        return web.json_response({"seq": _poll_cursor(before, events), "stats": status, "events": events})

    response = web.StreamResponse(
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            **cors_headers_for(request),
        }
    )
    await response.prepare(request)

    async def send(event: str, data: dict[str, Any], event_id: int | None = None) -> None:
        payload = json.dumps(data, separators=(",", ":"), default=str)
        head = f"id: {event_id}\n" if event_id is not None else ""
        await response.write(f"{head}event: {event}\ndata: {payload}\n\n".encode())

    async def send_stats() -> None:
        await send("stats", dashboard_status())

    opened_with = auth_policy.dashboard_key()
    queue = bus.subscribe()
    get_task: asyncio.Task[Any] | None = None
    loop = asyncio.get_running_loop()
    try:
        await send_stats()
        next_stats = loop.time() + 5
        try:
            last_id = int(request.headers.get("Last-Event-ID", 0))
        except ValueError:
            last_id = 0
        for item in bus.since(last_id) if last_id else []:
            await send(item["event"], item["data"], item["seq"])
        while True:
            if get_task is None:
                get_task = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait({get_task}, timeout=max(0.0, next_stats - loop.time()))
            if auth_policy.dashboard_key() != opened_with:
                break
            if not done:
                await send_stats()
                next_stats = loop.time() + 5
                continue
            item = get_task.result()
            get_task = None
            if item is None:
                break
            await send(item["event"], item["data"], item["seq"])
    except (ConnectionResetError, asyncio.CancelledError):
        log.debug("SSE dashboard client disconnected")
    finally:
        if get_task is not None:
            get_task.cancel()
        bus.unsubscribe(queue)

    return response


@api_handler
async def dashboard_events(request: web.Request) -> web.StreamResponse:
    """HTTP adapter for ``GET /api/dashboard/events``."""
    return await dashboard_events_handler(request)

"""Deep server runtime module shared by the unified server, CLI ``serve``, and Engine reload.

Owns all server-runtime mechanics behind a single interface:
- ``serve`` config preparation, device discovery, and validation (``api_secret``,
  ``global_speed_limit``, ``tiers``, ``users``, ``server_accounts``),
- atomic hot-reload with startup-only topology checks and off-loop identity-cache eviction,
- shared ``X-Secret-Key``, CDM, integrated, and dashboard auth middleware factories,
- Widevine and PlayReady CDM mounting,
- periodic Service-repo refresh loop, session-store SIGTERM lifecycle, ring-logger attachment,
  and ``aiohttp.access`` query-string secret masking.
"""

from __future__ import annotations

import asyncio
import copy
import hmac
import logging
import os
import re
import signal
import sys
import threading
import weakref
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from aiohttp import web

from downstream.downloader.core import config as core_config_module
from downstream.downloader.core import services as services_module
from downstream.downloader.core.api import cors_middleware, no_5xx_middleware
from downstream.downloader.core.api.download_manager import (
    configured_max_concurrent_downloads,
    get_download_manager,
    shutdown_download_manager,
    sync_download_manager_retention,
)
from downstream.downloader.core.api.events import (
    close_event_streams,
    publish_refresh_events,
    publish_service_event,
)
from downstream.downloader.core.api.auth_policy import (
    add_rate_limit_headers,
    dashboard_key,
    rate_limit_response,
    validate_server_accounts,
)
from downstream.downloader.core.api.http import DASHBOARD_PREFIX, request_secret_key
from downstream.downloader.core.api.relay_pool import (
    RelayStop,
    close_remote_pool,
    end_remote_pool,
    reset_remote_pool,
)
from downstream.downloader.core.api.request_cache import drop_identity_cache
from downstream.downloader.core.api.key_policy import (
    KeyPolicy,
    api_keys,
    invalidate_internal_policy,
    rate_limit_error,
    users_table,
)
from downstream.downloader.core.api.session_channel import close_channels
from downstream.downloader.core.api.session_store import get_session_store, record_cache_move
from downstream.downloader.core.api.stats import cdm_log_middleware, key_id, ring, stats, stats_middleware
from downstream.downloader.core.cdm.choice import quality_key
from downstream.downloader.core.downloaders import parse_speed_limit
from downstream.downloader.core.proxies.proxy import CATALOGUES
from downstream.downloader.core.remote_protocol import HEALTH_ROUTE
from downstream.downloader.core.tunnel import close_tunnels, keep_tunnels_readable

if TYPE_CHECKING:
    from downstream.downloader.core.engine.types import Engine

log = logging.getLogger("downstream.server_runtime")

RESTART_KEYS: tuple[str, ...] = ("remote_only", "services_refresh_interval", "max_concurrent_downloads")
"""``serve.*`` keys a hot-reload cannot apply because they fix startup routes or background tasks."""

WIDEVINE_DEVICE_PATTERN: str = r"(?!(?:api|js|css|assets|playready|health)(?=/|$))[^/]+"
"""Regex guard for Widevine ``/{device}/*`` routes so they never shadow UI or API prefixes."""

RING_LOGGERS: tuple[str, ...] = (
    "api",
    "serve",
    "download_manager",
    "download_worker",
    "job_channel",
    "services",
    "session_store",
    "remote_service",
    "downstream.engine",
    "downstream.server",
    "downstream.server_runtime",
)

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


class MaskAccessKey(logging.Filter):
    """Mask ``secret_key`` and other sensitive query parameters before access log lines are stored."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "?" in record.msg:
            from downstream.downloader.core.utils.redact import redact_query_string

            record.msg = re.sub(
                r"\?([^\s\"]+)",
                lambda m: f"?{redact_query_string(m.group(1))}",
                record.msg,
            )
        return True


def install_access_key_mask() -> None:
    """Idempotently attach :class:`MaskAccessKey` to the ``aiohttp.access`` logger."""
    access_logger = logging.getLogger("aiohttp.access")
    if not any(isinstance(f, MaskAccessKey) for f in access_logger.filters):
        access_logger.addFilter(MaskAccessKey())


def attach_ring_logger() -> None:
    """Attach the in-memory stats ring handler to DownStream's runtime loggers."""
    if ring.formatter is None:
        ring.setFormatter(logging.Formatter("%(message)s"))
    for name in RING_LOGGERS:
        logger = logging.getLogger(name)
        if ring not in logger.handlers:
            logger.addHandler(ring)


@dataclass(frozen=True)
class ServerRuntimeOptions:
    """Immutable startup topology and validation policy for a server instance."""

    no_key: bool = False
    require_api_secret: bool = False
    validate_server_accounts: bool = True
    strict_devices: bool = False
    remote_only: bool = False
    cdm_only: bool = False
    serve_widevine: bool | None = None
    serve_playready: bool | None = None
    enable_docs: bool = True
    enable_dashboard: bool | None = None
    restart_on_last_playready_removed: bool = False
    headless: bool = False
    explicit_serve_cfg: dict[str, Any] | None = None
    explicit_wvd_devices: tuple[Path, ...] | None = None
    explicit_prd_devices: tuple[Path, ...] | None = None


@dataclass(frozen=True)
class PreparedServeConfig:
    """Validated and normalized ``serve`` configuration plus derived aiohttp runtime dicts."""

    serve: dict[str, Any]
    api_secret: str | None
    wvd_devices: tuple[Path, ...]
    prd_devices: tuple[Path, ...]
    serve_config: dict[str, Any]
    playready_config: dict[str, Any]
    refresh_interval: int
    remote_only: bool
    server_accounts: dict[str, Any]


@dataclass(frozen=True)
class ConfigReloadOutcome:
    """Structured result of an atomic configuration hot-reload attempt."""

    applied: bool
    error: str | None = None
    restart_required: tuple[str, ...] = ()
    keys_added: tuple[str, ...] = ()
    keys_removed: tuple[str, ...] = ()
    devices_added: tuple[str, ...] = ()
    devices_removed: tuple[str, ...] = ()


def parse_refresh_interval(raw_serve: Mapping[str, Any], *, logger: logging.Logger | None = None) -> int:
    """Parse ``serve.services_refresh_interval`` safely without raising on non-numeric values."""
    active_log = logger or log
    val = raw_serve.get("services_refresh_interval", 0)
    if val in (None, ""):
        return 0
    if isinstance(val, bool):
        if val:
            active_log.warning("Ignoring invalid serve.services_refresh_interval: %r", val)
        return 0
    try:
        parsed = int(val)
    except (TypeError, ValueError, OverflowError):
        active_log.warning("Ignoring invalid serve.services_refresh_interval: %r", val)
        return 0
    return max(0, parsed)


def resolve_device_paths(
    explicit: Sequence[Path] | None,
    configured: Any,
    folder: Path,
    pattern: str,
    *,
    strict_missing: bool = False,
    allow_cwd_fallback: bool = False,
    field_name: str = "devices",
) -> list[Path]:
    """Resolve explicit or configured+globbed CDM device files, deduplicated by resolved path.

    Relative configured paths always resolve against ``folder`` first so a same-named file in the
    process working directory can never shadow a device inside ``folder``.
    """
    if explicit is not None:
        return [Path(p) for p in explicit]
    out: list[Path] = []
    seen_stems: set[str] = set()
    if configured is not None:
        if not isinstance(configured, (list, tuple)):
            if strict_missing:
                raise ValueError(f"serve.{field_name} must be a list of device paths")
        else:
            for item in configured:
                raw = Path(str(item)).expanduser()
                if raw.is_absolute():
                    p = raw
                else:
                    folder_path = folder / raw
                    p = (
                        folder_path
                        if folder_path.is_file()
                        else (raw if allow_cwd_fallback and raw.is_file() else folder_path)
                    )
                if p.is_file():
                    if p.stem not in seen_stems:
                        seen_stems.add(p.stem)
                        out.append(p)
                elif strict_missing:
                    raise ValueError(f"serve.{field_name}: device file does not exist: {item}")
    if folder.is_dir():
        for p in sorted(folder.glob(pattern)):
            if p.is_file() and p.stem not in seen_stems:
                seen_stems.add(p.stem)
                out.append(p)
    return out


def _sync_serve_policy_fields(
    serve_dict: dict[str, Any],
    *,
    wvd_devices: Sequence[Path],
    prd_devices: Sequence[Path],
) -> None:
    """Normalize ``serve.users`` keys to ``str`` and sync discovered CDM devices as ``Path`` lists."""
    users = serve_dict.get("users")
    if isinstance(users, dict):
        serve_dict["users"] = {str(k): v for k, v in users.items()}
    serve_dict["devices"] = [Path(p) for p in wvd_devices]
    serve_dict["playready_devices"] = [Path(p) for p in prd_devices]


def _device_map(devices: Iterable[Any]) -> dict[str, Path]:
    """The ``{stem: Path}`` mapping pywidevine and pyplayready install on ``app['config']['devices']``."""
    return {Path(d).stem: Path(d) for d in devices}


def _device_stems(serve: Mapping[str, Any] | None) -> set[str]:
    if not isinstance(serve, Mapping):
        return set()
    wvds = serve.get("devices") or []
    prds = serve.get("playready_devices") or []
    return {Path(d).stem for d in [*wvds, *prds]}


def _configured_user_keys(serve: Mapping[str, Any] | None, *, no_key: bool = False) -> set[str]:
    if no_key or not isinstance(serve, Mapping):
        return set()
    keys = set(users_table(dict(serve)))
    secret = serve.get("api_secret")
    if secret:
        keys.add(str(secret))
    return keys


_identity_evict_lock = threading.Lock()
_CONFIG_RELOAD_LOCK = threading.RLock()


def _service_dir_entries(cfg_obj: Any) -> tuple[str, ...]:
    raw_dirs = getattr(getattr(cfg_obj, "directories", None), "services", None)
    if raw_dirs is None:
        return ()
    dirs_list = raw_dirs if isinstance(raw_dirs, (list, tuple)) else [raw_dirs]
    return tuple(str(entry) for entry in dirs_list)


def is_active_config_path(config_path: Path) -> bool:
    """Whether ``config_path`` belongs to the active config directory (or matches the canonical config path)."""
    canonical_path = core_config_module.get_config_path()
    active_path = core_config_module.config_path or canonical_path
    if active_path is None or not active_path.is_file():
        return True
    if config_path.parent.resolve() == active_path.parent.resolve():
        return True
    return canonical_path is not None and config_path.resolve() == canonical_path.resolve()


def _evict_identity_cache_off_loop(
    removed_keys: Iterable[str],
    *,
    cache_roots: Iterable[Path] = (),
    is_revoked: Callable[[str], bool] | None = None,
) -> None:
    removed = frozenset(removed_keys)
    if not removed:
        return
    roots: list[Path] = []
    seen: set[Path] = set()
    for root in cache_roots:
        resolved = Path(root)
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)

    def _evict() -> None:
        with _identity_evict_lock:
            still_removed = frozenset(k for k in removed if is_revoked is None or is_revoked(k))
            if not still_removed:
                return
            if not roots:
                drop_identity_cache(still_removed)
                return
            for root in roots:
                drop_identity_cache(still_removed, cache_root=root)

    # PBKDF2 key derivation + recursive directory removal: always keep off the event loop.
    threading.Thread(target=_evict, daemon=True).start()


def _build_cdm_configs(
    serve: dict[str, Any],
    *,
    api_secret: str | None,
    wvd_devices: Sequence[Path],
    prd_devices: Sequence[Path],
    serve_widevine: bool,
    serve_playready: bool,
    no_key: bool,
    log_missing_playready: bool = False,
    logger: logging.Logger | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build ``app['config']`` and ``playready_app['config']`` from a prepared ``serve`` mapping."""
    active_log = logger or log
    active_wvds = list(wvd_devices) if serve_widevine else []
    active_prds = list(prd_devices) if serve_playready else []
    wvd_names = [p.stem for p in active_wvds]
    prd_names = [p.stem for p in active_prds]

    users: dict[str, dict[str, Any]] = {}
    for user_key, entry in users_table(serve).items():
        entry_dict = dict(entry) if isinstance(entry, dict) else {}
        raw_devices = entry_dict.get("devices")
        entry_dict["devices"] = [str(d) for d in raw_devices] if isinstance(raw_devices, list) else []
        entry_dict.setdefault("username", "api_user")
        if "playready_devices" not in entry_dict:
            entry_dict["playready_devices"] = []
            if log_missing_playready and serve_playready:
                active_log.warning(
                    'User "%s" has no "playready_devices", PlayReady is off for this user (available: %s)',
                    key_id(user_key),
                    prd_names,
                )
        elif isinstance(entry_dict["playready_devices"], list):
            entry_dict["playready_devices"] = [str(d) for d in entry_dict["playready_devices"]]
        else:
            entry_dict["playready_devices"] = []
        users[user_key] = entry_dict
    if api_secret and api_secret not in users:
        users[api_secret] = {
            "devices": wvd_names,
            "playready_devices": prd_names,
            "username": "api_user",
        }

    serve_config: dict[str, Any] = {
        **serve,
        "devices": [str(p) for p in active_wvds],
        "playready_devices": [str(p) for p in active_prds],
        "users": users,
        "no_key": no_key,
    }
    playready_config: dict[str, Any] = {
        "devices": [str(p) for p in active_prds],
        "users": {
            user_key: {
                "devices": list(user_cfg.get("playready_devices") or []),
                "username": str(user_cfg.get("username") or "api_user"),
            }
            for user_key, user_cfg in users.items()
        },
    }
    return serve_config, playready_config


def _user_policy_error(user_key: str, serve: dict[str, Any], cfg: Any) -> str | None:
    """Why ``serve.users[user_key]`` cannot be enforced as written, or None when it can.

    :attr:`KeyPolicy.rate_limit` reads a malformed own or tier limit as "no limit", so such an entry must not be served.
    """
    entry = users_table(serve).get(user_key)
    if not isinstance(entry, dict):
        return f"serve.users.{key_id(user_key)} must be a mapping"
    policy = KeyPolicy.of(user_key, serve)
    username = policy.username or user_key[:8] + "..."
    tier = entry.get("tier")
    if tier is not None and not isinstance(tier, str):
        return f"serve.users.{username}.tier must be a string, not {tier!r}"
    if tier:
        tiers = serve.get("tiers") or {}
        if not isinstance(tiers, dict):
            return "serve.tiers must be a mapping of tier name to settings"
        if tier in tiers and entry.get("rate_limit") is None:  # an own limit wins over the tier's
            if not isinstance(tiers[tier], dict):
                return f"serve.tiers.{tier} must be a mapping of setting to value"
            if problem := rate_limit_error(f"serve.tiers.{tier}", tiers[tier].get("rate_limit")):
                return problem
    return policy.entry_error(f"serve.users.{username}", cfg)


def prepare_serve_config(
    serve: dict[str, Any],
    *,
    app_config: Any = None,
    no_key: bool = False,
    require_api_secret: bool = False,
    validate_accounts: bool = True,
    strict_devices: bool = False,
    serve_widevine: bool | None = None,
    serve_playready: bool | None = None,
    remote_only_override: bool = False,
    explicit_wvd_devices: Sequence[Path] | None = None,
    explicit_prd_devices: Sequence[Path] | None = None,
    validate: bool = True,
    resolve_candidate_services: bool = False,
    candidate_services: services_module.CandidateServiceMetadata | None = None,
    log_policies: bool = False,
    logger: logging.Logger | None = None,
) -> PreparedServeConfig:
    """Resolve CDM devices, normalize ``serve`` in place, validate policy fields, and build runtime dicts.

    Raises :class:`ValueError` on any invalid ``serve.*`` configuration when ``validate=True``.
    """
    active_log = logger or log
    cfg = core_config_module.config if app_config is None else app_config

    raw_secret = None if no_key else serve.get("api_secret")
    api_secret = str(raw_secret) if raw_secret else None
    if validate and require_api_secret and not no_key and not api_secret:
        raise ValueError("No 'api_secret' in the 'serve' section of your config")

    for field_name in ("devices", "playready_devices"):
        configured_val = serve.get(field_name)
        if validate and configured_val is not None and not isinstance(configured_val, (list, tuple)):
            raise ValueError(f"serve.{field_name} must be a list of device paths")

    wvd_devices = resolve_device_paths(
        explicit_wvd_devices,
        serve.get("devices"),
        cfg.directories.wvds,
        "*.wvd",
        strict_missing=validate and strict_devices,
        allow_cwd_fallback=strict_devices,
        field_name="devices",
    )
    prd_devices = resolve_device_paths(
        explicit_prd_devices,
        serve.get("playready_devices"),
        cfg.directories.prds,
        "*.prd",
        strict_missing=validate and strict_devices,
        allow_cwd_fallback=strict_devices,
        field_name="playready_devices",
    )

    users = serve.get("users")
    if validate and users is not None and not isinstance(users, dict):
        raise ValueError("serve.users must be a mapping of API key to settings")
    _sync_serve_policy_fields(serve, wvd_devices=wvd_devices, prd_devices=prd_devices)

    server_accounts: dict[str, Any] = {}
    if validate:
        raw_speed_limit = serve.get("global_speed_limit")
        if raw_speed_limit is not None and (
            isinstance(raw_speed_limit, bool) or not isinstance(raw_speed_limit, (int, float, str))
        ):
            raise ValueError(f"serve.global_speed_limit: invalid speed limit {raw_speed_limit!r}")
        try:
            parse_speed_limit(raw_speed_limit)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError(f"serve.global_speed_limit: {exc}") from exc

        tiers = serve.get("tiers") or {}
        if not isinstance(tiers, dict):
            raise ValueError("serve.tiers must be a mapping of tier name to settings")
        for tier_name, tier_cfg in tiers.items():
            if not isinstance(tier_cfg, dict):
                raise ValueError(f"serve.tiers.{tier_name} must be a mapping of setting to value")
            if problem := rate_limit_error(f"serve.tiers.{tier_name}", tier_cfg.get("rate_limit")):
                raise ValueError(problem)
        raw_cdm = getattr(cfg, "cdm", None)
        if raw_cdm is not None and not isinstance(raw_cdm, dict):
            raise ValueError("cdm must be a mapping")
        for tag, cdm_entry in (raw_cdm or {}).items():
            if isinstance(cdm_entry, dict):
                try:
                    quality_key(cdm_entry, 1)
                except ValueError as e:
                    active_log.warning(f"Remote sessions ignore the quality keys of cdm.{tag}: {e}")

        for user_key in api_keys(serve):
            if problem := _user_policy_error(user_key, serve, cfg):
                raise ValueError(problem)
            policy = KeyPolicy.of(user_key, serve)
            username = policy.username or user_key[:8] + "..."
            for dev_field in ("devices", "playready_devices"):  # unvalidated, a bad grant reads as no devices
                dev_grants = (policy.entry or {}).get(dev_field)
                if dev_grants is not None and not isinstance(dev_grants, list):
                    raise ValueError(f"serve.users.{username}.{dev_field} must be a list of device names")
            if log_policies and (user_services := (policy.entry or {}).get("services")):
                active_log.info("User '%s' restricted to services: %s", username, ", ".join(user_services))
            if log_policies and (limit := policy.rate_limit):
                active_log.info("User '%s' rate limited to %s requests/hour", username, limit)

        if validate_accounts:
            check_cfg = (
                cfg
                if getattr(cfg, "serve", None) is serve
                else SimpleNamespace(
                    serve=serve,
                    credentials=getattr(cfg, "credentials", {}),
                    directories=cfg.directories,
                )
            )
            server_accounts = validate_server_accounts(
                check_cfg,
                resolve_candidate_services=resolve_candidate_services,
                candidate_services=candidate_services,
            )
    else:
        raw_accounts = serve.get("server_accounts")
        if isinstance(raw_accounts, dict):
            server_accounts = raw_accounts

    # Unvalidated (unified startup fallback, live sync): still never serve a key whose policy reads as unlimited.
    auth_serve = serve
    refused: dict[str, str] = {}
    if not validate and not no_key:
        refused = {k: problem for k in api_keys(serve) if (problem := _user_policy_error(k, serve, cfg))}
        for problem in refused.values():
            active_log.error("API key refused until its serve.users entry is fixed: %s", problem)
        if refused:
            auth_serve = {**serve, "users": {k: v for k, v in users_table(serve).items() if k not in refused}}

    remote_only = remote_only_override or bool(serve.get("remote_only", False))
    eff_widevine = (
        False
        if remote_only
        else (bool(wvd_devices) if serve_widevine is None else (serve_widevine and bool(wvd_devices)))
    )
    eff_playready = (
        False
        if remote_only
        else (bool(prd_devices) if serve_playready is None else (serve_playready and bool(prd_devices)))
    )
    serve_config, playready_config = _build_cdm_configs(
        auth_serve,
        api_secret=None if api_secret in refused else api_secret,  # never re-added as a default user
        wvd_devices=wvd_devices,
        prd_devices=prd_devices,
        serve_widevine=eff_widevine,
        serve_playready=eff_playready,
        no_key=no_key,
        log_missing_playready=log_policies,
        logger=active_log,
    )
    refresh_interval = parse_refresh_interval(serve, logger=active_log)
    return PreparedServeConfig(
        serve=serve,
        api_secret=api_secret,
        wvd_devices=tuple(wvd_devices),
        prd_devices=tuple(prd_devices),
        serve_config=serve_config,
        playready_config=playready_config,
        refresh_interval=refresh_interval,
        remote_only=remote_only,
        server_accounts=server_accounts,
    )


def _is_known_key(request: web.Request, secret_key: str) -> bool:
    users = (request.app.get("config") or {}).get("users") or {}
    return any(hmac.compare_digest(secret_key, str(k)) for k in users)


def _request_serve_map(request: web.Request) -> dict[str, Any] | None:
    runtime = request.app.get("server_runtime")
    raw = getattr(runtime, "raw_serve", None) if runtime is not None else None
    return raw if isinstance(raw, dict) else None


def _stamp_playready_server_header(response: web.StreamResponse) -> None:
    with suppress(Exception):
        from pyplayready import __version__ as pyplayready_version

        response.headers["Server"] = f"https://git.gay/ready-dl/pyplayready serve v{pyplayready_version}"


def make_api_auth_middleware(*, no_key: bool = False, skip_dashboard_prefix: bool = False) -> Any:
    """Create ``X-Secret-Key`` authentication + rate-limit middleware for Downloader REST routes."""

    @web.middleware
    async def downloader_api_auth(request: web.Request, handler: Handler) -> web.StreamResponse:
        if core_config_module.config_load_error:
            return web.json_response(
                {"status": 503, "message": "Server configuration could not be loaded."},
                status=503,
            )
        if skip_dashboard_prefix and request.path.startswith(DASHBOARD_PREFIX):
            return await handler(request)
        if no_key:
            return await handler(request)
        secret_key = request_secret_key(request)
        if not secret_key:
            return web.json_response({"status": 401, "message": "Secret Key is Empty."}, status=401)
        if not _is_known_key(request, secret_key):
            return web.json_response({"status": 401, "message": "Secret Key is Invalid."}, status=401)
        serve_map = _request_serve_map(request)
        if request.path != HEALTH_ROUTE:
            limited = rate_limit_response(secret_key, serve=serve_map)
            if limited is not None:
                return limited
        response = await handler(request)
        if request.path != HEALTH_ROUTE:
            add_rate_limit_headers(response, secret_key, serve=serve_map)
        return response

    return downloader_api_auth


def make_dashboard_auth_middleware(
    serve_cfg: dict[str, Any] | None = None,
    *,
    prefix_only: bool = False,
) -> Any:
    """Gate ``/api/dashboard/*`` behind ``serve.dashboard.key`` only (404 when disabled)."""
    from downstream.downloader.core.api.auth_policy import authenticate_dashboard_request

    @web.middleware
    async def dashboard_auth(request: web.Request, handler: Handler) -> web.StreamResponse:
        if prefix_only and not request.path.startswith(DASHBOARD_PREFIX):
            return await handler(request)
        effective_serve = _request_serve_map(request) if serve_cfg is None else serve_cfg
        return await authenticate_dashboard_request(request, handler, serve=effective_serve)

    return dashboard_auth


def make_cdm_auth_middleware(*, no_key: bool = False, is_playready: bool = False) -> Any:
    """Create ``X-Secret-Key`` authentication + rate-limit middleware for isolated CDM endpoints."""

    @web.middleware
    async def cdm_auth(request: web.Request, handler: Handler) -> web.StreamResponse:
        if is_playready and request.path in ("/playready", "/playready/"):
            response = await handler(request)
        elif no_key:
            response = await handler(request)
        else:
            secret_key = request_secret_key(request)
            if not secret_key:
                return web.json_response({"status": 401, "message": "Secret Key is Empty."}, status=401)
            if not _is_known_key(request, secret_key):
                return web.json_response({"status": 401, "message": "Secret Key is Invalid."}, status=401)
            serve_map = _request_serve_map(request)
            limited = rate_limit_response(secret_key, serve=serve_map)
            if limited is not None:
                return limited
            response = await handler(request)
            add_rate_limit_headers(response, secret_key, serve=serve_map)

        if is_playready and request.path.startswith("/playready"):
            _stamp_playready_server_header(response)
        return response

    return cdm_auth


def make_integrated_auth_middleware(*, serve_playready: bool = False) -> Any:
    """Shared auth middleware for standalone ``downstream-dl serve`` combining REST API + Widevine + PlayReady."""
    from pywidevine import serve as pywidevine_serve

    @web.middleware
    async def serve_authentication(request: web.Request, handler: Handler) -> web.StreamResponse:
        if core_config_module.config_load_error:
            return web.json_response(
                {"status": 503, "message": "Server configuration could not be loaded."},
                status=503,
            )
        if request.path.startswith(DASHBOARD_PREFIX):
            return await handler(request)
        secret_key = request_secret_key(request)
        known = _is_known_key(request, secret_key) if secret_key else False
        serve_map = _request_serve_map(request)
        if request.path != HEALTH_ROUTE and secret_key and known:
            limited = rate_limit_response(secret_key, serve=serve_map)
            if limited is not None:
                return limited
        if serve_playready and request.path in ("/playready", "/playready/"):
            response = await handler(request)
        elif secret_key and not known:
            return web.json_response({"status": 401, "message": "Secret Key is Invalid."}, status=401)
        elif secret_key and (request.path.startswith("/api/") or not request.headers.get("X-Secret-Key")):
            response = await handler(request)
        else:
            response = await pywidevine_serve.authentication(request, handler)

        if serve_playready and request.path.startswith("/playready"):
            _stamp_playready_server_header(response)
        if request.path != HEALTH_ROUTE and secret_key and known:
            add_rate_limit_headers(response, secret_key, serve=serve_map)
        return response

    return serve_authentication


def mount_widevine_routes(
    app: web.Application,
    *,
    guard_ui_prefixes: bool = False,
) -> list[web.AbstractRoute]:
    """Register pywidevine startup/cleanup hooks and routes on ``app``."""
    from pywidevine import serve as pywidevine_serve

    app.on_startup.append(pywidevine_serve._startup)
    app.on_cleanup.append(pywidevine_serve._cleanup)
    if not guard_ui_prefixes:
        return list(app.add_routes(pywidevine_serve.routes))

    registered: list[web.AbstractRoute] = []
    for route_def in pywidevine_serve.routes:
        if not isinstance(route_def, web.RouteDef) or route_def.path == "/":
            continue
        guarded_path = route_def.path.replace("{device}", f"{{device:{WIDEVINE_DEVICE_PATTERN}}}")
        registered.extend(
            app.add_routes([web.RouteDef(route_def.method, guarded_path, route_def.handler, route_def.kwargs)])
        )
    return registered


def mount_playready_subapp(
    root: web.Application,
    playready_config: dict[str, Any],
    *,
    no_key: bool = False,
    isolated: bool = True,
) -> web.Application:
    """Build and mount the ``/playready`` sub-application on ``root``."""
    from pyplayready.remote import serve as pyplayready_serve

    pr_middlewares: list[Any] = []
    if isolated:
        pr_middlewares.extend(
            [
                cors_middleware,
                no_5xx_middleware,
                stats_middleware,
                cdm_log_middleware,
                make_cdm_auth_middleware(no_key=no_key, is_playready=True),
            ]
        )
        if not no_key:

            @web.middleware
            async def _playready_auth(request: web.Request, handler: Handler) -> web.StreamResponse:
                if request.path in ("/playready", "/playready/"):
                    return await handler(request)
                return await pyplayready_serve.authentication(request, handler)

            pr_middlewares.append(_playready_auth)
    elif not no_key:
        pr_middlewares.append(pyplayready_serve.authentication)

    playready_app = web.Application(middlewares=pr_middlewares)
    playready_app["_subapp_prefix"] = "/playready"
    playready_app["config"] = playready_config
    playready_app.on_startup.append(pyplayready_serve._startup)
    playready_app.on_cleanup.append(pyplayready_serve._cleanup)

    async def _playready_ping(_request: web.Request) -> web.Response:
        response = web.json_response({"message": "OK"})
        if not isolated:
            _stamp_playready_server_header(response)
        return response

    if isolated:
        playready_app.router.add_route("*", "", _playready_ping)
    else:
        root.router.add_route("*", "/playready", _playready_ping)

    playready_app.add_routes(pyplayready_serve.routes)
    root.add_subapp("/playready", playready_app)
    root["playready_app"] = playready_app
    return playready_app


def install_session_store(app: web.Application, *, handle_sigterm: bool = True) -> None:
    """Start the remote session store's idle sweep with the app and close it ahead of tunnels on shutdown.

    Closing ahead of ``close_tunnels`` lets Service ``close()`` hooks reach a ``--local-proxy`` tunnel
    before tunnels disconnect. Double-SIGTERM protection prevents a second signal from cutting cleanup short.
    """
    session_store = get_session_store()
    stopping = False

    def stop_once() -> None:
        nonlocal stopping
        if not stopping:
            stopping = True
            raise web.GracefulExit

    async def start(_app: web.Application) -> None:
        if handle_sigterm:
            with suppress(NotImplementedError):
                asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop_once)
        await session_store.start_cleanup_loop()

    async def shutdown(_app: web.Application) -> None:
        with keep_tunnels_readable():
            await session_store.close()

    async def cleanup(_app: web.Application) -> None:
        if handle_sigterm and stopping:
            asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)

    app.on_startup.append(start)
    app.on_shutdown.insert(0, shutdown)
    app.on_cleanup.append(cleanup)


async def _service_refresh_loop(interval: int, active_log: logging.Logger) -> None:
    from downstream.downloader.core.api.download_manager import busy_services, schedule_pending_reload

    while True:
        await asyncio.sleep(interval)
        try:
            applied = await asyncio.to_thread(services_module.apply_pending, busy_services())
            if applied:
                active_log.info("Services reloaded: %s", ", ".join(applied))
                publish_service_event("applied", applied)
            repos = await asyncio.to_thread(services_module.refresh_and_reload, busy_services())
            for repo in repos:
                if repo["changes"]:
                    active_log.info("Services refreshed %s: %s", repo["spec"], ", ".join(repo["changes"]))
                if repo["deferred"]:
                    active_log.info(
                        "Services staged until their jobs and sessions finish: %s",
                        ", ".join(repo["deferred"]),
                    )
                for err in repo["load_errors"]:
                    active_log.error("Service reload failed: %s", err)
            publish_refresh_events(repos)
            # Busy set was read before the pull; re-check so tags idle after pull still apply.
            schedule_pending_reload()
        except asyncio.CancelledError:
            raise
        except Exception:
            active_log.exception("Service refresh failed")


def load_services_for_runtime() -> None:
    """Load all Services, report load issues, and snapshot loaded git commits."""
    services_module.load_all()
    services_module.log_load_issues()
    services_module.record_loaded_commits()


def install_service_refresh(
    app: web.Application,
    interval: int | None = None,
    *,
    logger: logging.Logger | None = None,
    eager_load: bool = False,
) -> None:
    """Load Services and schedule the periodic git-repo refresh task when configured."""
    active_log = logger or log
    if eager_load:
        load_services_for_runtime()

    resolved_interval = (
        parse_refresh_interval(core_config_module.config.serve or {}, logger=active_log)
        if interval is None
        else max(0, int(interval))
    )

    async def start(_app: web.Application) -> None:
        if not eager_load:
            await asyncio.to_thread(load_services_for_runtime)
        if resolved_interval > 0 and services_module.repo_specs():
            _app["service_refresh_task"] = asyncio.create_task(_service_refresh_loop(resolved_interval, active_log))
            active_log.info("Service repos refresh every %ss", resolved_interval)

    async def stop(_app: web.Application) -> None:
        task = _app.pop("service_refresh_task", None)
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app.on_startup.append(start)
    app.on_shutdown.append(stop)


class ServerRuntime:
    """Deep shared runtime coordinator owning config prep, hot-reload, CDM state, and lifecycle."""

    reload_lock: threading.RLock = _CONFIG_RELOAD_LOCK

    def __init__(
        self,
        options: ServerRuntimeOptions,
        *,
        logger: logging.Logger | None = None,
        strict_startup: bool = True,
        log_policies: bool = False,
        sync_live_config: bool = True,
    ) -> None:
        self._options = options
        self._logger = logger or log
        self._explicit_serve = options.explicit_serve_cfg is not None
        self._explicit_serve_source: dict[str, Any] | None = (
            copy.deepcopy(options.explicit_serve_cfg) if options.explicit_serve_cfg is not None else None
        )
        raw_serve = (
            copy.deepcopy(options.explicit_serve_cfg)
            if options.explicit_serve_cfg is not None
            else dict(core_config_module.config.serve or {})
        )
        self._startup_yaml_remote_only: bool = bool(raw_serve.get("remote_only", False))
        self._raw_serve: dict[str, Any] = raw_serve

        effective_strict_startup = False if options.headless else strict_startup
        effective_sync_live = False if options.headless else sync_live_config

        try:
            prepared = prepare_serve_config(
                self._raw_serve,
                app_config=core_config_module.config,
                no_key=options.no_key,
                require_api_secret=options.require_api_secret,
                validate_accounts=options.validate_server_accounts,
                strict_devices=options.strict_devices,
                serve_widevine=options.serve_widevine,
                serve_playready=options.serve_playready,
                remote_only_override=options.remote_only,
                explicit_wvd_devices=options.explicit_wvd_devices,
                explicit_prd_devices=options.explicit_prd_devices,
                validate=not options.headless,
                log_policies=log_policies and not options.headless,
                logger=self._logger,
            )
        except ValueError as exc:
            if effective_strict_startup:
                raise
            self._logger.error("Invalid serve configuration at startup: %s", exc)
            prepared = prepare_serve_config(
                self._raw_serve,
                app_config=core_config_module.config,
                no_key=options.no_key,
                require_api_secret=False,
                validate_accounts=False,
                strict_devices=False,
                serve_widevine=options.serve_widevine,
                serve_playready=options.serve_playready,
                remote_only_override=options.remote_only,
                explicit_wvd_devices=options.explicit_wvd_devices,
                explicit_prd_devices=options.explicit_prd_devices,
                validate=False,
                log_policies=False,
                logger=self._logger,
            )

        if effective_sync_live and not self._explicit_serve and isinstance(core_config_module.config.serve, dict):
            _sync_serve_policy_fields(
                core_config_module.config.serve,
                wvd_devices=prepared.wvd_devices,
                prd_devices=prepared.prd_devices,
            )

        self._prepared: PreparedServeConfig = prepared
        self._serve_config: dict[str, Any] = prepared.serve_config
        self._playready_config: dict[str, Any] = prepared.playready_config
        self._remote_only: bool = prepared.remote_only
        self._startup_refresh_interval: int = prepared.refresh_interval
        self._startup_max_concurrent_downloads: int = configured_max_concurrent_downloads(
            self._raw_serve, core_config_module.config
        )
        self._widevine_enabled: bool = (
            False
            if self._remote_only
            else (
                bool(prepared.wvd_devices)
                if options.serve_widevine is None
                else (options.serve_widevine and bool(prepared.wvd_devices))
            )
        )
        self._playready_enabled: bool = (
            False
            if self._remote_only
            else (
                bool(prepared.prd_devices)
                if options.serve_playready is None
                else (options.serve_playready and bool(prepared.prd_devices))
            )
        )
        self._docs_enabled: bool = options.enable_docs and not (self._remote_only or options.cdm_only)
        self._dashboard_mounted: bool = options.enable_dashboard is not False
        self._dashboard_enabled: bool = (
            bool(dashboard_key(self._raw_serve)) if options.enable_dashboard is None else options.enable_dashboard
        )
        self._widevine_mounted: bool = self._widevine_enabled
        self._playready_mounted: bool = self._playready_enabled
        self._relay_stop: RelayStop = RelayStop()
        self._root: web.Application | None = None
        self._playready_app: web.Application | None = None
        self._dashboard_app: web.Application | None = None
        self._services_reload_pending: bool = False
        self._async_reload_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
            weakref.WeakKeyDictionary()
        )
        self._async_locks_guard = threading.Lock()

    @classmethod
    def standalone(
        cls,
        *,
        strict_devices: bool = True,
        require_api_secret: bool = False,
        validate_server_accounts: bool = True,
        logger: logging.Logger | None = None,
    ) -> ServerRuntime:
        """Create a headless runtime coordinator for EmbeddedEngine instances without an attached aiohttp app."""
        return cls(
            ServerRuntimeOptions(
                no_key=False,
                require_api_secret=require_api_secret,
                validate_server_accounts=validate_server_accounts,
                strict_devices=strict_devices,
                headless=True,
            ),
            logger=logger,
            strict_startup=False,
            sync_live_config=False,
        )

    def async_reload_lock(self) -> asyncio.Lock:
        """Return the per-event-loop ``asyncio.Lock`` serializing async Engine reloads."""
        loop = asyncio.get_running_loop()
        with self._async_locks_guard:
            lock = self._async_reload_locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._async_reload_locks[loop] = lock
            return lock

    @classmethod
    def for_existing_app(
        cls,
        app: web.Application,
        *,
        no_key: bool,
        serve_widevine: bool,
        serve_playready: bool,
        require_api_secret: bool = True,
        validate_server_accounts: bool = True,
        logger: logging.Logger | None = None,
    ) -> ServerRuntime:
        """Wrap a pre-existing ``web.Application`` (e.g. direct test fixtures) for hot-reload."""
        dashboard_mounted = any(r.canonical.startswith(DASHBOARD_PREFIX) for r in app.router.resources())
        options = ServerRuntimeOptions(
            no_key=no_key,
            require_api_secret=require_api_secret,
            validate_server_accounts=validate_server_accounts,
            strict_devices=True,
            serve_widevine=serve_widevine,
            serve_playready=serve_playready,
            enable_dashboard=dashboard_mounted,
            restart_on_last_playready_removed=True,
        )
        runtime = cls(options, logger=logger, strict_startup=False, sync_live_config=False)
        existing_cfg = app.get("config")
        if isinstance(existing_cfg, dict):
            runtime._serve_config = existing_cfg
        playready_app = app.get("playready_app")
        runtime.attach(
            app,
            playready_app=playready_app if isinstance(playready_app, web.Application) else None,
            widevine_mounted=serve_widevine,
            playready_mounted=isinstance(playready_app, web.Application),
            dashboard_mounted=dashboard_mounted,
        )
        return runtime

    @property
    def options(self) -> ServerRuntimeOptions:
        return self._options

    @property
    def prepared(self) -> PreparedServeConfig:
        return self._prepared

    @property
    def raw_serve(self) -> dict[str, Any]:
        return self._raw_serve

    @property
    def serve_config(self) -> dict[str, Any]:
        return self._serve_config

    @property
    def playready_config(self) -> dict[str, Any]:
        return self._playready_config

    @property
    def remote_only(self) -> bool:
        return self._remote_only

    @property
    def refresh_interval(self) -> int:
        return self._startup_refresh_interval

    @property
    def widevine_enabled(self) -> bool:
        return self._widevine_enabled

    @property
    def playready_enabled(self) -> bool:
        return self._playready_enabled

    @property
    def docs_enabled(self) -> bool:
        return self._docs_enabled

    @property
    def dashboard_mounted(self) -> bool:
        return self._dashboard_mounted

    @property
    def dashboard_enabled(self) -> bool:
        return self._dashboard_enabled

    @property
    def relay_stop(self) -> RelayStop:
        return self._relay_stop

    @property
    def server_accounts(self) -> dict[str, Any]:
        return self._prepared.server_accounts

    def attach(
        self,
        root: web.Application,
        *,
        playready_app: web.Application | None = None,
        dashboard_app: web.Application | None = None,
        widevine_mounted: bool | None = None,
        playready_mounted: bool | None = None,
        dashboard_mounted: bool | None = None,
        engine: Engine | None = None,
    ) -> None:
        """Bind the assembled aiohttp root/sub-apps and Engine to this runtime."""
        self._root = root
        self._playready_app = playready_app
        self._dashboard_app = dashboard_app
        if widevine_mounted is not None:
            self._widevine_mounted = widevine_mounted
        if playready_mounted is not None:
            self._playready_mounted = playready_mounted
        else:
            self._playready_mounted = playready_app is not None
        if dashboard_mounted is not None:
            self._dashboard_mounted = dashboard_mounted

        if not root.frozen:
            root["server_runtime"] = self
        if playready_app is not None and not playready_app.frozen:
            playready_app["server_runtime"] = self
        existing_relay_stop = root.get("relay_stop")
        if isinstance(existing_relay_stop, RelayStop):
            self._relay_stop = existing_relay_stop
        if playready_app is not None and dashboard_app is not None and not dashboard_app.frozen:
            dashboard_app["playready_app"] = playready_app

        if engine is not None:
            from downstream.downloader.core.engine.embedded import EmbeddedEngine

            if isinstance(engine, EmbeddedEngine):
                engine.configure_hooks(relay_stop=self._relay_stop, server_runtime=self)

    def _classify_reload_topology(
        self,
        candidate_config: Any | None = None,
        *,
        prepared: PreparedServeConfig | None = None,
        deferred_transitions_only: bool = False,
    ) -> tuple[list[str], list[str]]:
        """Classify startup-only topology changes into ``(blocking, deferred_mounts)``.

        ``blocking`` changes cannot be applied safely without a process restart (they abort the reload
        and keep the running config). ``deferred_mounts`` indicate optional CDM HTTP endpoints that were
        not mounted at startup: the config itself can still be applied live for local jobs while
        informing callers that a restart is needed to expose the new HTTP CDM routes. When
        ``deferred_transitions_only`` is True, deferred-mount notices fire only on the reload that
        introduces the first WVD/PRD device rather than nagging on every later unrelated save.
        """
        if self._options.headless:
            return [], []
        cfg_obj = core_config_module.config if candidate_config is None else candidate_config
        if self._explicit_serve:
            fresh_raw = dict(prepared.serve if prepared is not None else self._raw_serve)
        else:
            fresh_raw = dict(prepared.serve if prepared is not None else (cfg_obj.serve or {}))
        blocking: list[str] = []
        deferred: list[str] = []

        if bool(fresh_raw.get("remote_only", False)) != self._startup_yaml_remote_only:
            blocking.append("serve.remote_only")
        if parse_refresh_interval(fresh_raw, logger=self._logger) != self._startup_refresh_interval:
            blocking.append("serve.services_refresh_interval")
        if (
            not self._options.cdm_only
            and not self._remote_only
            and configured_max_concurrent_downloads(fresh_raw, cfg_obj) != self._startup_max_concurrent_downloads
        ):
            blocking.append("serve.max_concurrent_downloads")
        if (
            not self._options.cdm_only
            and self._root is not None
            and self._startup_refresh_interval > 0
            and "service_refresh_task" not in self._root
        ):
            from downstream.downloader.core.service_repo import is_repo_spec

            raw_dirs = cfg_obj.directories.services
            dirs_list = raw_dirs if isinstance(raw_dirs, list) else [raw_dirs]
            if any(isinstance(entry, str) and is_repo_spec(entry) for entry in dirs_list):
                blocking.append("directories.services (periodic git repo refresh task)")
        if not self._dashboard_mounted and dashboard_key(fresh_raw):
            blocking.append("serve.dashboard.key (dashboard off at startup)")

        if not self._remote_only:
            if prepared is not None:
                cand_wvds: Sequence[Path] = prepared.wvd_devices
                cand_prds: Sequence[Path] = prepared.prd_devices
            else:
                cand_wvds = resolve_device_paths(
                    self._options.explicit_wvd_devices,
                    fresh_raw.get("devices"),
                    cfg_obj.directories.wvds,
                    "*.wvd",
                )
                cand_prds = resolve_device_paths(
                    self._options.explicit_prd_devices,
                    fresh_raw.get("playready_devices"),
                    cfg_obj.directories.prds,
                    "*.prd",
                )
            wvd_first_added = not deferred_transitions_only or not self._prepared.wvd_devices
            prd_first_added = not deferred_transitions_only or not self._prepared.prd_devices
            if (
                self._options.serve_widevine is not False
                and cand_wvds
                and not self._widevine_mounted
                and wvd_first_added
            ):
                deferred.append("Widevine CDM endpoints (first WVD device added)")
            if self._options.serve_playready is not False:
                if cand_prds and not self._playready_mounted and prd_first_added:
                    deferred.append("PlayReady CDM endpoints (first PRD device added)")
                elif self._options.restart_on_last_playready_removed and not cand_prds and self._playready_mounted:
                    blocking.append("playready_devices (last PRD device removed)")
        return blocking, deferred

    def check_reload_topology(
        self,
        candidate_config: Any | None = None,
        *,
        prepared: PreparedServeConfig | None = None,
    ) -> list[str]:
        """Return startup-only mount/task changes that require a process restart."""
        blocking, deferred = self._classify_reload_topology(candidate_config, prepared=prepared)
        return [*blocking, *deferred]

    def _swap_runtime_state(self, prepared: PreparedServeConfig) -> tuple[set[str], set[str], set[str], set[str]]:
        old_users = set(self._serve_config.get("users") or {})
        old_devices = _device_stems(self._raw_serve)

        for stale_key in set(self._raw_serve) - set(prepared.serve):
            self._raw_serve.pop(stale_key, None)
        self._raw_serve.update(prepared.serve)

        new_serve_cfg = dict(prepared.serve_config)
        # Preserve pywidevine post-_startup {stem: Path} device mapping without clearing keys mid-flight.
        if isinstance(self._serve_config.get("devices"), dict):
            wvd_active = (
                prepared.wvd_devices if not self._remote_only and self._options.serve_widevine is not False else ()
            )
            new_serve_cfg["devices"] = _device_map(wvd_active)
        for stale_key in set(self._serve_config) - set(new_serve_cfg):
            self._serve_config.pop(stale_key, None)
        self._serve_config.update(new_serve_cfg)
        if self._root is not None and "config" not in self._root and not self._root.frozen:
            self._root["config"] = self._serve_config
        self._prepared = prepared

        if self._root is not None and isinstance(self._root.get("_optional_features"), dict):
            self._root["_optional_features"]["dashboard"] = self._dashboard_mounted and bool(
                dashboard_key(self._raw_serve)
            )

        if self._playready_app is not None:
            pr_cfg = self._playready_app["config"]
            pr_cfg["users"] = prepared.playready_config["users"]
            prd_active = (
                prepared.prd_devices if not self._remote_only and self._options.serve_playready is not False else ()
            )
            pr_cfg["devices"] = (
                _device_map(prd_active)
                if isinstance(pr_cfg.get("devices"), dict)
                else list(prepared.playready_config["devices"])
            )

        new_users = set(self._serve_config.get("users") or {})
        new_devices = _device_stems(prepared.serve)
        return old_users, new_users, old_devices, new_devices

    def apply_config_reload(
        self,
        candidate_config: Any,
        *,
        config_path: Path | None = None,
        resolve_candidate_services: bool = False,
        candidate_services: services_module.CandidateServiceMetadata | None = None,
        before_apply: Callable[[], None] | None = None,
        logger: logging.Logger | None = None,
    ) -> ConfigReloadOutcome:
        """Validate ``candidate_config``, verify topology, swap live state atomically, and evict revoked keys.

        ``before_apply`` runs once the candidate is accepted and before any live state changes; an
        exception from it propagates and leaves the running config in place.
        """
        active_log = logger or self._logger
        with _CONFIG_RELOAD_LOCK:
            raw_serve = candidate_config.serve
            if raw_serve is not None and not isinstance(raw_serve, dict):
                err = "serve must be a mapping"
                active_log.error("Config reload rejected, keeping the running config: %s", err)
                return ConfigReloadOutcome(applied=False, error=err)
            disk_serve: dict[str, Any] = {} if raw_serve is None else raw_serve
            candidate_config.serve = disk_serve

            effective_serve = (
                copy.deepcopy(self._explicit_serve_source) if self._explicit_serve_source is not None else disk_serve
            )
            try:
                if self._explicit_serve:
                    # Validate candidate disk serve too so malformed YAML is still rejected.
                    prepare_serve_config(
                        disk_serve,
                        app_config=candidate_config,
                        no_key=self._options.no_key,
                        require_api_secret=self._options.require_api_secret,
                        validate_accounts=self._options.validate_server_accounts,
                        resolve_candidate_services=resolve_candidate_services,
                        candidate_services=candidate_services,
                        strict_devices=self._options.strict_devices,
                        serve_widevine=self._options.serve_widevine,
                        serve_playready=self._options.serve_playready,
                        remote_only_override=self._options.remote_only,
                        validate=True,
                        log_policies=False,
                        logger=active_log,
                    )
                prepared = prepare_serve_config(
                    effective_serve,
                    app_config=candidate_config,
                    no_key=self._options.no_key,
                    require_api_secret=self._options.require_api_secret,
                    validate_accounts=self._options.validate_server_accounts,
                    resolve_candidate_services=resolve_candidate_services,
                    candidate_services=candidate_services,
                    strict_devices=self._options.strict_devices,
                    serve_widevine=self._options.serve_widevine,
                    serve_playready=self._options.serve_playready,
                    remote_only_override=self._options.remote_only,
                    explicit_wvd_devices=self._options.explicit_wvd_devices,
                    explicit_prd_devices=self._options.explicit_prd_devices,
                    validate=True,
                    log_policies=False,
                    logger=active_log,
                )
            except ValueError as exc:
                err = str(exc).removeprefix("ERROR: ")
                active_log.error("Config reload rejected, keeping the running config: %s", err)
                return ConfigReloadOutcome(applied=False, error=err)

            blocking, deferred = self._classify_reload_topology(
                candidate_config,
                prepared=prepared,
                deferred_transitions_only=not resolve_candidate_services,
            )
            if blocking:
                all_reasons = (*blocking, *deferred)
                active_log.warning("Config reload skipped, restart to apply: %s", ", ".join(all_reasons))
                return ConfigReloadOutcome(applied=False, restart_required=all_reasons)
            services_dirs_changed = (
                not resolve_candidate_services
                and not self._options.cdm_only
                and _service_dir_entries(core_config_module.config) != _service_dir_entries(candidate_config)
            )
            if (
                not resolve_candidate_services
                and not self._options.cdm_only
                and (services_dirs_changed or self._services_reload_pending)
            ):
                deferred.append("directories.services")
            if before_apply is not None:
                before_apply()

            old_cache_root = Path(core_config_module.config.directories.cache)
            old_devices = _device_stems(core_config_module.config.serve)
            old_live_users = _configured_user_keys(core_config_module.config.serve, no_key=self._options.no_key)
            vars(core_config_module.config).update(vars(candidate_config))
            if self._explicit_serve:
                core_config_module.config.serve = dict(prepared.serve)
            if config_path is not None:
                core_config_module.config_path = config_path
            core_config_module.config_load_error = None
            if resolve_candidate_services:
                self._services_reload_pending = False
            elif services_dirs_changed:
                self._services_reload_pending = True
            new_cache_root = Path(core_config_module.config.directories.cache)
            if new_cache_root != old_cache_root:
                record_cache_move(new_cache_root)

            old_runtime_users, new_runtime_users, _raw_old_devices, new_devices = self._swap_runtime_state(prepared)
            sync_download_manager_retention(prepared.serve, core_config_module.config)
            if self._options.headless:
                old_users = old_live_users
                new_users = _configured_user_keys(prepared.serve, no_key=self._options.no_key)

                def _is_revoked(key: str) -> bool:
                    return key not in _configured_user_keys(
                        core_config_module.config.serve, no_key=self._options.no_key
                    )
            else:
                old_users = old_runtime_users
                new_users = new_runtime_users

                def _is_revoked(key: str) -> bool:
                    return key not in set(self._serve_config.get("users") or {})

            with suppress(Exception):
                reset_remote_pool()
            CATALOGUES.clear()
            invalidate_internal_policy()
            _evict_identity_cache_off_loop(
                old_users - new_users,
                cache_roots=(old_cache_root, new_cache_root),
                is_revoked=_is_revoked,
            )

            keys_added = tuple(sorted(key_id(k) for k in new_users - old_users))
            keys_removed = tuple(sorted(key_id(k) for k in old_users - new_users))
            devices_added = tuple(sorted(new_devices - old_devices))
            devices_removed = tuple(sorted(old_devices - new_devices))
            if deferred:
                active_log.warning("Config reloaded; restart to apply: %s", ", ".join(deferred))
            active_log.info(
                "Config reloaded: keys added %s, removed %s; devices added %s, removed %s",
                list(keys_added),
                list(keys_removed),
                list(devices_added),
                list(devices_removed),
            )
            return ConfigReloadOutcome(
                applied=True,
                restart_required=tuple(deferred),
                keys_added=keys_added,
                keys_removed=keys_removed,
                devices_added=devices_added,
                devices_removed=devices_removed,
            )

    def reload_from_path(
        self,
        config_path: Path | None = None,
        *,
        logger: logging.Logger | None = None,
    ) -> ConfigReloadOutcome:
        """Read ``downstream.yaml`` from disk and apply an atomic hot-reload."""
        active_log = logger or self._logger
        with _CONFIG_RELOAD_LOCK:
            path = (
                Path(config_path)
                if config_path is not None
                else (core_config_module.config_path or core_config_module.get_config_path())
            )
            try:
                if not path:
                    raise ValueError("no config file found")
                fresh = core_config_module.Config.from_yaml(path)
            except (Exception, SystemExit) as exc:
                err = str(exc).removeprefix("ERROR: ")
                active_log.error("Config reload rejected, keeping the running config: %s", err)
                return ConfigReloadOutcome(applied=False, error=err)
            return self.apply_config_reload(fresh, config_path=path, logger=active_log)

    def sync_live_serve_config(
        self,
        *,
        check_topology: bool = False,
        clear_caches: bool = False,
        logger: logging.Logger | None = None,
    ) -> ConfigReloadOutcome:
        """Re-sync runtime auth/CDM dicts from the current in-memory ``config.serve`` and evict revoked keys."""
        active_log = logger or self._logger
        with _CONFIG_RELOAD_LOCK:
            fresh_raw = (
                copy.deepcopy(self._explicit_serve_source)
                if self._explicit_serve_source is not None
                else dict(core_config_module.config.serve or {})
            )
            prepared = prepare_serve_config(
                fresh_raw,
                app_config=core_config_module.config,
                no_key=self._options.no_key,
                require_api_secret=False,
                validate_accounts=False,
                strict_devices=False,
                serve_widevine=self._options.serve_widevine,
                serve_playready=self._options.serve_playready,
                remote_only_override=self._options.remote_only,
                explicit_wvd_devices=self._options.explicit_wvd_devices,
                explicit_prd_devices=self._options.explicit_prd_devices,
                validate=False,
                log_policies=False,
                logger=active_log,
            )
            deferred: list[str] = []
            if check_topology:
                blocking, deferred = self._classify_reload_topology(
                    core_config_module.config, prepared=prepared, deferred_transitions_only=True
                )
                if blocking:
                    all_reasons = (*blocking, *deferred)
                    active_log.warning("Config reload skipped, restart to apply: %s", ", ".join(all_reasons))
                    return ConfigReloadOutcome(applied=False, restart_required=all_reasons)
            if not self._explicit_serve and isinstance(core_config_module.config.serve, dict):
                _sync_serve_policy_fields(
                    core_config_module.config.serve,
                    wvd_devices=prepared.wvd_devices,
                    prd_devices=prepared.prd_devices,
                )
            old_users, new_users, old_devices, new_devices = self._swap_runtime_state(prepared)
            if clear_caches:
                CATALOGUES.clear()
                with suppress(Exception):
                    reset_remote_pool()
            invalidate_internal_policy()
            _evict_identity_cache_off_loop(
                old_users - new_users,
                cache_roots=(Path(core_config_module.config.directories.cache),),
                is_revoked=lambda k: k not in set(self._serve_config.get("users") or {}),
            )
            return ConfigReloadOutcome(
                applied=True,
                restart_required=tuple(deferred),
                keys_added=tuple(sorted(key_id(k) for k in new_users - old_users)),
                keys_removed=tuple(sorted(key_id(k) for k in old_users - new_users)),
                devices_added=tuple(sorted(new_devices - old_devices)),
                devices_removed=tuple(sorted(old_devices - new_devices)),
            )

    def install_sighup_reload(self, app: web.Application, *, logger: logging.Logger | None = None) -> None:
        """Register a ``SIGHUP`` handler so ``systemctl reload`` hot-reloads ``downstream.yaml`` off the event loop."""
        active_log = logger or self._logger
        active_task: asyncio.Task[None] | None = None
        reload_again = False
        shutting_down = False
        registered = False

        def _unregister_signal() -> None:
            nonlocal registered
            if registered and sys.platform != "win32":
                with suppress(AttributeError, NotImplementedError, RuntimeError):
                    asyncio.get_running_loop().remove_signal_handler(signal.SIGHUP)
                registered = False

        async def start(_app: web.Application) -> None:
            nonlocal active_task, reload_again, registered
            if sys.platform == "win32":
                return
            loop = asyncio.get_running_loop()

            async def _run_reload() -> None:
                nonlocal active_task, reload_again
                try:
                    while not shutting_down:
                        reload_again = False
                        try:
                            await asyncio.to_thread(self.reload_from_path, logger=active_log)
                        except Exception:
                            active_log.exception("Config hot-reload failed")
                        if not reload_again or shutting_down:
                            return
                finally:
                    active_task = None

            def _schedule_reload() -> None:
                nonlocal active_task, reload_again
                if shutting_down:
                    return
                if active_task is not None and not active_task.done():
                    reload_again = True
                    return
                active_task = loop.create_task(_run_reload(), name="sighup-config-reload")

            try:
                loop.add_signal_handler(signal.SIGHUP, _schedule_reload)
            except (AttributeError, NotImplementedError):
                return
            registered = True
            active_log.info("Config hot-reload: send SIGHUP (systemctl reload) after editing downstream.yaml")

        async def shutdown(_app: web.Application) -> None:
            nonlocal shutting_down
            shutting_down = True
            _unregister_signal()
            task = active_task
            if task is None or task.done():
                return
            cancelled = False
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
                except Exception:
                    break
            if cancelled:
                raise asyncio.CancelledError

        async def cleanup(_app: web.Application) -> None:
            _unregister_signal()

        app.on_startup.append(start)
        app.on_shutdown.append(shutdown)
        app.on_cleanup.append(cleanup)

    def install_unified_lifecycle(
        self,
        app: web.Application,
        *,
        engine: Engine,
        on_engine_bind: Callable[[Engine], Callable[[], None]] | None = None,
        ui_on_startup: Sequence[Any] = (),
        ui_cleanup_ctx: Sequence[Any] = (),
        logger: logging.Logger | None = None,
    ) -> None:
        """Install unified server startup, periodic Service refresh, shutdown, and cleanup hooks."""
        from downstream.downloader.core.engine import (
            get_default_engine,
            get_default_loop_bridge,
            set_default_engine,
        )
        from downstream.migration import warn_deprecated_env

        active_log = logger or self._logger
        prev_default: list[Engine | None] = []
        unbind_callbacks: list[Callable[[], None]] = []

        async def _engine_startup(started_app: web.Application) -> None:
            loop = asyncio.get_running_loop()
            if on_engine_bind is not None:
                # Bind external callers before swapping the process-wide default Engine.
                unbind_callbacks.append(on_engine_bind(engine))
            prev_default.append(set_default_engine(engine))
            get_default_loop_bridge().bind(loop)
            attach_ring_logger()
            install_access_key_mask()
            stats.mode = "remote_only" if self._remote_only else "full"
            stats.host = os.environ.get("HOST", "0.0.0.0")  # nosec B104 - telemetry display of listener address
            try:
                stats.port = int(os.environ.get("PORT", "8788"))
            except ValueError:
                stats.port = 8788
            if self._dashboard_app is not None and "cdms" in started_app:
                self._dashboard_app["cdms"] = started_app["cdms"]
            warn_deprecated_env()
            await asyncio.to_thread(load_services_for_runtime)
            if self._startup_refresh_interval > 0 and services_module.repo_specs():
                started_app["service_refresh_task"] = asyncio.create_task(
                    _service_refresh_loop(self._startup_refresh_interval, active_log)
                )
                active_log.info("Service repos refresh every %ss", self._startup_refresh_interval)
            await get_session_store().start_cleanup_loop()
            await get_download_manager().start_workers()

        async def _engine_shutdown(stopping_app: web.Application) -> None:
            task = stopping_app.pop("service_refresh_task", None)
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            with keep_tunnels_readable():
                await get_session_store().close()
            await close_tunnels(stopping_app)
            await close_channels(stopping_app)
            await end_remote_pool(stopping_app)
            await shutdown_download_manager(stopping_app)
            await close_event_streams(stopping_app)

        async def _engine_cleanup(cleaning_app: web.Application) -> None:
            await close_remote_pool(cleaning_app)
            while unbind_callbacks:
                unbind_callbacks.pop()()
            if prev_default and get_default_engine() is engine:
                set_default_engine(prev_default.pop())
            get_default_loop_bridge().unbind(asyncio.get_running_loop())

        app.on_startup.append(_engine_startup)
        for hook in ui_on_startup:
            app.on_startup.append(hook)
        for ctx in ui_cleanup_ctx:
            app.cleanup_ctx.append(ctx)
        app.on_shutdown.append(_engine_shutdown)
        app.on_cleanup.append(_engine_cleanup)

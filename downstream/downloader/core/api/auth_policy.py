"""Request authentication, KeyPolicy lookup, rate-limit replies, proxy grants, and server accounts."""

from __future__ import annotations

import base64
import hmac
import ipaddress
import logging
import re
import time
import weakref
import zlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.cookiejar import CookieJar
from typing import Any

from aiohttp import web

from downstream.downloader.core import login
from downstream.downloader.core.api import api_proxy, http
from downstream.downloader.core.api.compression import safe_inflate
from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.api.http import DASHBOARD_PREFIX, request_secret_key
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.config import config
from downstream.downloader.core.remote_protocol import HEALTH_ROUTE, APIErrorCode
from downstream.downloader.core.services import CandidateServiceMetadata, Services

_account_counters: dict[str, int] = {}
log = logging.getLogger("api")


def request_policy(request: KeyPolicy | web.Request | None) -> KeyPolicy:
    """The calling API key's policy; passes through a KeyPolicy directly or resolves from a web.Request."""
    if isinstance(request, KeyPolicy):
        return request
    if request is None:
        return KeyPolicy.of(None)
    headers = getattr(request, "headers", None)
    client_id = (headers.get("X-Client-Id", "")[:64] or None) if headers is not None else None
    app = getattr(request, "app", None)
    debug_api = bool(app.get("debug_api", False)) if isinstance(app, Mapping) else False
    runtime = app.get("server_runtime") if isinstance(app, Mapping) else None
    effective_serve = getattr(runtime, "raw_serve", None) if runtime is not None else None
    return KeyPolicy.of(
        http.request_secret_key(request),
        serve=effective_serve if isinstance(effective_serve, dict) else None,
        remote_addr=getattr(request, "remote", None),
        client_id=client_id,
        debug_api=debug_api,
    )


def require_admin(request: KeyPolicy | web.Request | None) -> None:
    """FORBIDDEN unless the calling key is the admin secret or has ``admin: true`` in ``serve.users``."""
    if request_policy(request).admin:
        return
    raise APIError(APIErrorCode.FORBIDDEN, "This API key may not run server maintenance.")


def remote_addr_of(request: KeyPolicy | web.Request | None) -> str | None:
    """Client IP address carried by a KeyPolicy or aiohttp Request."""
    if isinstance(request, KeyPolicy):
        return request.remote_addr
    return request.remote if request is not None else None


def debug_api_of(request: KeyPolicy | web.Request | None) -> bool:
    """Whether debug_api mode is enabled for this caller."""
    if isinstance(request, KeyPolicy):
        return request.debug_api
    return bool(request.app.get("debug_api", False)) if request is not None else False


DASHBOARD_AUTH_FAIL_LIMIT = 5
DASHBOARD_AUTH_EMPTY_LIMIT = 30
DASHBOARD_AUTH_FAIL_WINDOW = 300.0
DASHBOARD_AUTH_MAX_IPS = 4096


@dataclass
class _AuthFailureBucket:
    wrong: list[float] = field(default_factory=list)
    empty: list[float] = field(default_factory=list)

    def prune(self, now: float, window: float) -> None:
        self.wrong = [t for t in self.wrong if now - t < window]
        self.empty = [t for t in self.empty if now - t < window]

    def is_empty(self) -> bool:
        return not self.wrong and not self.empty


_dashboard_auth_failures: weakref.WeakKeyDictionary[Any, dict[str, _AuthFailureBucket]] = weakref.WeakKeyDictionary()


def dashboard_key(serve: dict[str, Any] | None = None) -> str | None:
    """The developer dashboard key from serve.dashboard.key (of *serve*, else the live config), or None when off."""
    dashboard = ((config.serve if serve is None else serve) or {}).get("dashboard")
    key = dashboard.get("key") if isinstance(dashboard, dict) else None
    return str(key) if key else None


def _trusted_proxy_networks(serve: dict[str, Any] | None = None) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw = ((config.serve if serve is None else serve) or {}).get("trusted_proxies")
    if isinstance(raw, str):
        entries = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple, set)):
        entries = [str(part).strip() for part in raw if isinstance(part, str) and part.strip()]
    else:
        return []
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for entry in entries:
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            log.warning("Ignoring invalid serve.trusted_proxies entry: %r", entry)
            continue
    return networks


def _dashboard_client_ip(request: web.Request, serve: dict[str, Any] | None = None) -> str:
    remote = str(getattr(request, "remote", None) or "?")
    candidate = remote
    try:
        peer = ipaddress.ip_address(remote)
    except ValueError:
        peer = None
    if peer is not None:
        networks = _trusted_proxy_networks(serve)
        if any(peer in net for net in networks if net.version == peer.version):
            real_ip = (request.headers.get("X-Real-IP") or "").strip()
            if real_ip:
                candidate = real_ip
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return candidate
    if addr.version == 6 and addr.ipv4_mapped:
        return str(addr.ipv4_mapped)
    return str(ipaddress.ip_network(f"{addr}/64", strict=False)) if addr.version == 6 else candidate


async def authenticate_dashboard_request(
    request: web.Request,
    handler: Any,
    *,
    serve: dict[str, Any] | None = None,
) -> web.StreamResponse:
    """Validate ``serve.dashboard.key`` with per-IP brute-force throttling."""
    expected = dashboard_key(serve)
    if not expected:
        raise web.HTTPNotFound()

    now = time.monotonic()
    ip = _dashboard_client_ip(request, serve)
    failures = _dashboard_auth_failures.setdefault(request.app, {})
    for key_ip in list(failures):
        failures[key_ip].prune(now, DASHBOARD_AUTH_FAIL_WINDOW)
        if failures[key_ip].is_empty():
            failures.pop(key_ip, None)

    bucket = failures.get(ip)
    if bucket is not None and (
        len(bucket.wrong) >= DASHBOARD_AUTH_FAIL_LIMIT or len(bucket.empty) >= DASHBOARD_AUTH_EMPTY_LIMIT
    ):
        oldest = min(bucket.wrong if len(bucket.wrong) >= DASHBOARD_AUTH_FAIL_LIMIT else bucket.empty)
        retry_after = max(1, int(oldest + DASHBOARD_AUTH_FAIL_WINDOW - now))
        return web.json_response(
            {"status": 429, "message": "Too many invalid dashboard key attempts."},
            status=429,
            headers={"Retry-After": str(retry_after)},
        )

    provided = http.request_secret_key(request)
    if not provided or not hmac.compare_digest(provided.encode(), expected.encode()):
        if ip not in failures and len(failures) >= DASHBOARD_AUTH_MAX_IPS:
            failures.pop(next(iter(failures)), None)
        target = failures.setdefault(ip, _AuthFailureBucket())
        (target.wrong if provided else target.empty).append(now)
        return web.json_response({"status": 401, "message": "Dashboard key is invalid."}, status=401)

    failures.pop(ip, None)
    return await handler(request)


@web.middleware
async def dashboard_authentication(request: web.Request, handler: Any) -> web.StreamResponse:
    """Gate /api/dashboard/ behind serve.dashboard.key only; user and tier keys never pass, and with no dashboard key set it answers 404."""
    if not request.path.startswith(DASHBOARD_PREFIX):
        return await handler(request)
    return await authenticate_dashboard_request(request, handler)


def rate_limit_response(secret_key: str, serve: dict[str, Any] | None = None) -> web.Response | None:
    """A 429 when *secret_key* is over its hourly limit, else None after counting the request."""
    from downstream.downloader.core.api.stats import stats

    retry_after = stats.check_rate_limit(secret_key, serve=serve)
    if retry_after is None:
        return None
    return web.json_response(
        {"status": 429, "message": "Rate limit exceeded."},
        status=429,
        headers={"Retry-After": str(retry_after), **stats.rate_limit_headers(secret_key, serve=serve)},
    )


def add_rate_limit_headers(
    response: web.StreamResponse, secret_key: str, serve: dict[str, Any] | None = None
) -> web.StreamResponse:
    """Put *secret_key*'s rate-limit headers on *response*; a streamed response has sent its headers already."""
    from downstream.downloader.core.api.stats import stats

    if not response.prepared:
        response.headers.update(stats.rate_limit_headers(secret_key, serve=serve))
    return response


@web.middleware
async def api_key_authentication(request: web.Request, handler: Any) -> web.StreamResponse:
    """Gate every non-dashboard route behind an API key in ``app["config"]["users"]``, then rate limit it."""
    if request.path.startswith(DASHBOARD_PREFIX):
        return await handler(request)
    secret_key = http.request_secret_key(request)
    if not secret_key:
        return web.json_response({"status": 401, "message": "Secret Key is Empty."}, status=401)
    if not any(hmac.compare_digest(secret_key, k) for k in request.app["config"]["users"]):
        return web.json_response({"status": 401, "message": "Secret Key is Invalid."}, status=401)
    if request.path == HEALTH_ROUTE:
        return await handler(request)
    return rate_limit_response(secret_key) or add_rate_limit_headers(await handler(request), secret_key)


def caller_key(request: KeyPolicy | web.Request | None = None) -> str:
    """The authenticating API key for a caller, or 'anonymous' when unauthenticated."""
    if isinstance(request, KeyPolicy):
        return request.owner_key
    if not request:
        return "anonymous"
    return http.request_secret_key(request) or "anonymous"


def owns_job(job: Any, request: KeyPolicy | web.Request | None = None) -> bool:
    """Whether the calling API key owns this job."""
    owner = getattr(job, "owner_key", None)
    if owner is None:
        return True
    return hmac.compare_digest(owner, caller_key(request))


def validate_service(service_tag: str, request: KeyPolicy | web.Request | None = None) -> str | None:
    """Validate and normalise the service tag, and examine the allowlist."""
    if not isinstance(service_tag, str):
        return None
    try:
        normalized = Services.get_tag(service_tag)
        service_path = Services.get_path(normalized)
        if not service_path.exists():
            return None
        allowed = request_policy(request).services
        if allowed is not None and normalized not in allowed:
            return None
        return normalized
    except KeyError:
        return None


def shared_key_client(request: KeyPolicy | web.Request) -> str | None:
    """The person behind a ``shared: true`` API key, from the ``X-Client-Id`` its gateway sets; None for other keys."""
    policy = request_policy(request)
    if not policy.shared:
        return None
    if isinstance(request, KeyPolicy):
        return request.client_id
    return request.headers.get("X-Client-Id", "")[:64] or None


def validate_server_accounts(
    app_config: Any = None,
    *,
    resolve_candidate_services: bool | None = None,
    candidate_services: CandidateServiceMetadata | None = None,
) -> dict[str, Any]:
    """Check ``serve.server_accounts`` at startup or reload; raise ValueError on a bad shape or unknown profile."""
    cfg = config if app_config is None else app_config
    accounts = (cfg.serve or {}).get("server_accounts") or {}
    if not isinstance(accounts, dict):
        raise ValueError("serve.server_accounts must be a mapping of service tag to accounts")
    candidate_metadata: CandidateServiceMetadata | None = candidate_services
    has_candidate_dirs = getattr(getattr(cfg, "directories", None), "services", None) is not None
    if candidate_services is not None:
        use_candidate = True
    elif resolve_candidate_services is False:
        use_candidate = False
    elif resolve_candidate_services is True:
        use_candidate = has_candidate_dirs
    else:
        use_candidate = (
            app_config is not None
            and getattr(cfg, "directories", None) is not config.directories
            and has_candidate_dirs
        )
    for tag, spec in accounts.items():
        if spec is True:
            continue
        if not isinstance(spec, dict) or not spec:
            raise ValueError(f"serve.server_accounts.{tag}: expected true or a mapping of profile to regions")
        if use_candidate:
            if candidate_metadata is None:
                candidate_metadata = CandidateServiceMetadata.from_directories(cfg.directories)
            canonical_tag = candidate_metadata.get_tag(str(tag))
        else:
            canonical_tag = Services.get_tag(str(tag))
        creds = (cfg.credentials or {}).get(canonical_tag)
        for profile, regions in spec.items():
            members = [regions] if isinstance(regions, str) else regions if isinstance(regions, list) else []
            if not members or not all(
                isinstance(m, str) and (m.lower() == "global" or re.fullmatch(r"[A-Za-z]{2}", m)) for m in members
            ):
                raise ValueError(
                    f"serve.server_accounts.{tag}.{profile}: expected a two-letter country code, a list of them, "
                    "or global (quote codes like 'no')"
                )
            cookie_file = cfg.directories.cookies / canonical_tag / f"{profile}.txt"
            if not (isinstance(creds, dict) and profile in creds) and not cookie_file.exists():
                raise ValueError(
                    f"serve.server_accounts.{tag}.{profile}: no such profile under credentials.{canonical_tag} "
                    f"and no cookie file at {cookie_file}"
                )
    return accounts


def server_account_spec(service: str, serve: dict[str, Any] | None = None) -> Any:
    """The ``serve.server_accounts`` entry for ``service`` (``True`` or a profile->regions map), else None."""
    accounts = ((config.serve if serve is None else serve) or {}).get("server_accounts") or {}
    tag = Services.get_tag(service).upper()
    spec = next((v for k, v in accounts.items() if Services.get_tag(str(k)).upper() == tag), None)
    return spec if spec is True or (isinstance(spec, dict) and spec) else None


def _regions(value: Any) -> set[str]:
    values = [value] if isinstance(value, str) else list(value) if isinstance(value, (list, tuple)) else []
    return {str(v).lower() for v in values}


def server_account_cookies(service: str, profile: str | None) -> Any:
    """Cookies for a server account: the profile's own file only, so a bare ``cookies/{service}.txt`` cannot shadow it."""
    if profile is None:
        return login.get_cookie_jar(service, None)
    path = config.directories.cookies / service / f"{profile}.txt"
    return login.load_cookie_file(path) if path.exists() else None


def load_client_cookies(cookie_text: Any) -> CookieJar | None:
    """Read the cookie jar a client sent with its request, or None when it sent none."""
    if not cookie_text or not isinstance(cookie_text, str):
        return None

    try:
        cookie_str = safe_inflate(base64.b64decode(cookie_text)).decode("utf-8-sig")
        return login.parse_cookie_text(cookie_str, "client cookies")
    except (ValueError, zlib.error, OSError) as e:
        raise APIError(APIErrorCode.INVALID_INPUT, f"cookies is not a compressed Netscape cookie file: {e}") from e


def server_account_regions(service: str) -> dict[str, Any] | None:
    """What ``GET /api/services`` advertises: the union of regions the server's accounts cover."""
    spec = server_account_spec(service)
    if not spec:
        return None
    if spec is True:
        return {"regions": [], "global": True}
    union: set[str] = set()
    for value in spec.values():
        union |= _regions(value)
    return {"regions": sorted(union - {"global"}), "global": "global" in union}


def server_region() -> str | None:
    """The server's own country code, from the cached IP lookup; None when unknown."""
    try:
        from downstream.downloader.core.utils.ip_info import get_ip_info

        info = get_ip_info(None, cached=True)
        return (info.get("country") or "").lower() or None if info else None
    except Exception:
        return None


def server_account_pool(service: str, region: str | None) -> list[str | None] | None:
    """Profiles of the server's own accounts usable in ``region``; None when the service is client-managed."""
    spec = server_account_spec(service)
    if not spec:
        return None
    creds = config.credentials.get(service)
    if spec is True:
        return sorted(creds) if isinstance(creds, dict) else [None]
    region = (region or "").lower()
    return sorted(p for p, v in spec.items() if {"global", region} & _regions(v))


def next_server_profile(service: str, region: str | None) -> str | None:
    """Round-robin the next server account profile for ``region``."""
    pool = server_account_pool(service, region) or []
    if not pool:
        covered = server_account_regions(service) or {}
        regions = ", ".join(covered.get("regions") or []) or "none"
        raise APIError(
            APIErrorCode.INVALID_INPUT,
            f"No server account for {service} in region '{region or 'unknown'}', accounts cover: {regions}",
            details={"service": service, "region": region, "regions": covered.get("regions") or []},
        )
    key = f"{service}:{','.join(p or '' for p in pool)}"
    n = _account_counters.get(key, 0)
    _account_counters[key] = n + 1
    return pool[n % len(pool)]


def resolve_server_account(policy: KeyPolicy, service: str, region: Any) -> str | None:
    """Profile of the server account a search or list call runs on; None when the service is client-managed."""
    if server_account_spec(service) is None:
        return None
    if not policy.allows("server_accounts", service):
        raise APIError(
            APIErrorCode.FORBIDDEN,
            f"Your API key may not use the server's accounts for {service}.",
            details={"service": service},
        )
    return next_server_profile(service, region if isinstance(region, str) else None) or "default"


def server_account_for(policy: KeyPolicy, service: str) -> bool:
    """True when this API key's remote session for ``service`` should run on a server account."""
    policy_serve = getattr(policy, "serve", None)
    spec = server_account_spec(service) if policy_serve is None else server_account_spec(service, policy_serve)
    return spec is not None and policy.allows("server_accounts", service)


def proxy_grant(request: KeyPolicy | web.Request | None = None) -> api_proxy.ProxyGrant:
    """The proxy grant of the caller's API key."""
    policy = request_policy(request)
    return api_proxy.ProxyGrant(
        server_proxy=policy.allows("server_proxy"),
        local_proxy=policy.local_proxy,
        owner=http.request_secret_key(request) if request is not None else None,
    )


def resolve_handler_proxy(
    data: dict[str, Any],
    normalized_service: str,
    request: KeyPolicy | web.Request | None = None,
    server_login: bool | None = None,
) -> api_proxy.ProxyDecision:
    """The proxy and the proxy providers for an API request, from :func:`api_proxy.decide`."""
    internal_request = request_policy(request).is_internal
    return api_proxy.decide(
        proxy_grant(request),
        normalized_service,
        data.get("proxy"),
        data.get("client_region"),
        data.get("no_proxy", False),
        server_account=lambda: (
            False
            if internal_request
            else (
                server_account_for(request_policy(request), normalized_service)
                if server_login is None
                else server_login
            )
        ),
    )


__all__ = (
    "add_rate_limit_headers",
    "api_key_authentication",
    "caller_key",
    "dashboard_authentication",
    "dashboard_key",
    "debug_api_of",
    "load_client_cookies",
    "next_server_profile",
    "owns_job",
    "proxy_grant",
    "rate_limit_response",
    "remote_addr_of",
    "request_policy",
    "request_secret_key",
    "require_admin",
    "resolve_handler_proxy",
    "resolve_server_account",
    "server_account_cookies",
    "server_account_for",
    "server_account_pool",
    "server_account_regions",
    "server_account_spec",
    "server_region",
    "shared_key_client",
    "validate_server_accounts",
    "validate_service",
)

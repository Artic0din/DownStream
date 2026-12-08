"""Relay target lookup, pooled RemoteService leasing, interactive Relay logins, and HTTP adapters."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from collections.abc import Set as AbstractSet
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from typing import Any

import click
from aiohttp import web

from downstream.downloader.core.api import api_proxy, auth_policy, http, service_options
from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.api.http import api_handler, json_body, request_engine
from downstream.downloader.core.api.input_bridge import InputBridge, NoUserBridge
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.api.sanitize import sanitize_log
from downstream.downloader.core.api.session_store import LOGIN_WAIT
from downstream.downloader.core.approval import ApprovalNotice
from downstream.downloader.core.config import config
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.downloader.core.run_plan import SESSION_DL_KEYS
from downstream.downloader.core.utils.click_types import ContextData

REMOTE_SESSION_IDLE = 120.0


def remote_list(name: Any) -> list[dict[str, Any]]:
    """The services of a configured ``remote_services`` server; an APIError for an unknown or unreachable one."""
    from downstream.downloader.core.api.stats import stats
    from downstream.downloader.core.remote_service import remote_service_list

    if stats.mode == "remote_only":
        raise APIError(APIErrorCode.INVALID_PARAMETERS, "A remote-only server does not relay to other servers")
    if not isinstance(name, str) or name not in (config.remote_services or {}):
        raise APIError(APIErrorCode.INVALID_PARAMETERS, f"Unknown remote server: {sanitize_log(str(name))}")
    try:
        services = remote_service_list(name)
    except click.ClickException as e:
        raise APIError(getattr(e, "error_code", APIErrorCode.AUTH_FAILED), e.message, http_status=424) from None
    if services is None:
        raise APIError(APIErrorCode.SERVICE_UNAVAILABLE, f"Remote server '{name}' is unreachable")
    return services


def remote_server(
    data: dict[str, Any], request: KeyPolicy | web.Request | None = None
) -> tuple[str, dict[str, Any]] | None:
    """The ``remote_services`` server and service a request names in ``remote``; None for a local service."""
    from downstream.downloader.core.remote_service import find_remote_service

    name = data.get("remote")
    if not name:
        return None
    service = data.get("service")
    info = find_remote_service(remote_list(name), str(service or ""))
    allowed = auth_policy.request_policy(request).services
    if info is None or (allowed is not None and info["tag"] not in allowed):
        raise APIError(
            APIErrorCode.INVALID_SERVICE,
            f"Remote server '{name}' does not offer {sanitize_log(str(service))}",
            details={"service": service, "remote": name},
        )
    return name, info


async def relay_target(
    data: dict[str, Any], request: KeyPolicy | web.Request | None = None
) -> tuple[str | None, dict[str, Any] | None, dict[str, Any]]:
    """``(server, info, data)`` for a request naming ``remote``, with resolved tag and any geofence proxy."""
    if not data.get("remote"):
        return None, None, data
    relay = await asyncio.to_thread(remote_server, data, request)
    if relay is None:
        return None, None, data
    server, info = relay
    fence = api_proxy.geofence_proxy(auth_policy.proxy_grant(request), data, info)
    return server, info, {**data, "service": info["tag"], **fence}


def relay_error(exc: Any, service: str) -> APIError:
    """The APIError for a RemoteError: the remote server's own reason, not a bare exit."""
    return APIError(APIErrorCode.SERVICE_ERROR, exc.message, details={"service": service, "remote_code": exc.kind})


def relay_service(
    data: dict[str, Any],
    server: str,
    profile: str | None,
    title_id: str,
    request: KeyPolicy | web.Request | None = None,
    skip_locale: AbstractSet[str] = frozenset(),
) -> Any:
    """A RemoteService for ``data["service"]`` on a ``remote_services`` server, with this server's login files."""
    from downstream.downloader.core.remote_service import make_remote_service

    proxy_param, providers = auth_policy.resolve_handler_proxy(data, data["service"], request)
    parent_ctx = service_options.served_parent(
        ContextData(config={}, cdm=None, proxy_providers=providers, profile=profile),
        data,
        {"client_argv": service_options.relay_label(data)},
        proxy_param,
        profile,
        locale=service_options.request_locale(data, skip_locale),
    )
    ctx = click.Context(click.Command(data["service"]), parent=parent_ctx, obj=parent_ctx.obj)
    return make_remote_service(ctx, server, data["service"], title_id, data, apply_overrides=False)


@dataclass
class RelayStop:
    """The stop of one app: whether it has started, and the threads that end its remote sessions."""

    started: bool = False
    ends: list[threading.Thread] = field(default_factory=list)

    def end(self, *services: Any) -> None:
        """Start the ends, each on a daemon thread, because the logins can fill the default executor."""
        for service in services:
            self.ends.append(threading.Thread(target=close_remote_services, args=([service],), daemon=True))
            self.ends[-1].start()


def refuse_stopped_relay(
    request: web.Request | RelayStop | None,
    relay_stop: RelayStop | None = None,
) -> None:
    """Raise SERVER_DRAINING for a remote login once the server stops."""
    stop = relay_stop
    if stop is None and isinstance(request, RelayStop):
        stop = request
    elif stop is None and request is not None and not isinstance(request, KeyPolicy):
        app = getattr(request, "app", None)
        if isinstance(app, Mapping):
            stop = app.get("relay_stop")
    if stop is not None and stop.started:
        raise APIError(
            APIErrorCode.SERVER_DRAINING, "This server is stopping and opens no remote session", retryable=True
        )


@dataclass(eq=False)
class RemoteLogin:
    """A remote login a list call is waiting on, so a client can show its pair code or answer its prompt."""

    owner: str
    remote: str
    service: str
    title_id: str
    instance: Any
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    bridge: InputBridge = field(default_factory=InputBridge)
    done: bool = False


_remote_logins: dict[str, RemoteLogin] = {}


def serialize_approval(approval: ApprovalNotice | Mapping[str, object] | None) -> dict[str, str] | None:
    """The transient device approval as its JSON object; a payload that is not one is an INVALID_INPUT error."""
    if approval is None:
        return None
    try:
        if not isinstance(approval, ApprovalNotice):
            approval = ApprovalNotice.from_dict(approval)
        return approval.to_dict()
    except (TypeError, ValueError):
        raise APIError(APIErrorCode.INVALID_INPUT, "Invalid approval payload") from None


def setup_remote_service(
    data: dict[str, Any],
    server: str,
    profile: str | None,
    title_id: str,
    request: KeyPolicy | web.Request | None = None,
    skip_locale: AbstractSet[str] = frozenset(),
    relay_stop: RelayStop | None = None,
) -> Any:
    """Open and authenticate a remote session and fetch its titles; the caller must close() it."""
    from downstream.downloader.core.remote_service import RemoteError

    refuse_stopped_relay(None if isinstance(request, KeyPolicy) else request, relay_stop=relay_stop)
    service_instance = relay_service(data, server, profile, title_id, request, skip_locale)
    login = RemoteLogin(auth_policy.caller_key(request), server, data["service"], title_id, service_instance)
    service_instance._input_bridge = login.bridge
    _remote_logins[login.id] = login
    try:
        refuse_stopped_relay(None if isinstance(request, KeyPolicy) else request, relay_stop=relay_stop)
        service_instance.authenticate()
        login.done = True
        service_instance.get_titles()
    except BaseException as exc:
        cut = login.bridge.cut or service_instance.lifetime.ended
        service_instance.close()
        if cut:
            refuse_stopped_relay(None if isinstance(request, KeyPolicy) else request, relay_stop=relay_stop)
        if isinstance(exc, RemoteError):
            raise relay_error(exc, data["service"]) from None
        raise
    finally:
        _remote_logins.pop(login.id, None)
        service_instance._input_bridge = NoUserBridge()
    return service_instance


async def remote_logins_handler(request: web.Request) -> web.Response:
    """Answer the caller's remote logins in progress, with each prompt, notice, QR code, approval and auth state."""
    owner, admin = auth_policy.caller_key(request), auth_policy.request_policy(request).admin
    logins = []
    for entry in list(_remote_logins.values()):
        if not (admin or entry.owner == owner):
            continue
        ask = entry.bridge.get_pending_ask()
        logins.append(
            {
                "id": entry.id,
                "remote": entry.remote,
                "service": entry.service,
                "title_id": entry.title_id,
                "prompt": ask.prompt if ask else None,
                "notice": entry.instance.auth_notice,
                "qr": ask.qr if ask else entry.instance.auth_qr,
                "approval": serialize_approval(entry.bridge.get_pending_approval()),
                "authentication": (
                    observation.to_dict()
                    if (observation := entry.bridge.get_authentication_observation()) is not None
                    else None
                ),
            }
        )
    return web.json_response({"logins": logins})


async def remote_login_input_handler(login_id: str, data: dict[str, Any], request: web.Request) -> web.Response:
    """Answer the prompt (an OTP, a PIN) a remote login a list call waits on is asking."""
    login = _remote_logins.get(login_id)
    if login is None or not (
        auth_policy.request_policy(request).admin or login.owner == auth_policy.caller_key(request)
    ):
        raise APIError(APIErrorCode.NOT_FOUND, "Remote login not found", details={"login_id": login_id})
    response = data.get("response")
    if response is None:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required field: response")
    if not login.bridge.submit_response(str(response)):
        raise APIError(APIErrorCode.CONFLICT, "This remote login is not asking anything")
    return web.json_response({"status": "accepted"})


@api_handler
async def remote_logins(request: web.Request) -> web.Response:
    """HTTP adapter for ``GET /api/remote/logins``."""
    logins = await request_engine(request).auth.list_relay_logins(policy=auth_policy.request_policy(request))
    return web.json_response({"logins": [item.to_dict() for item in logins]})


@api_handler
async def remote_login_input(request: web.Request) -> web.Response:
    """HTTP adapter for ``POST /api/remote/logins/{login_id}/input``."""
    data = await json_body(request)
    raw_response = data.get("response")
    await request_engine(request).auth.submit_relay_login_input(
        request.match_info["login_id"],
        None if raw_response is None else str(raw_response),
        policy=auth_policy.request_policy(request),
    )
    return web.json_response({"status": "accepted"})


@dataclass
class RemoteLease:
    """One pooled remote session: a title's episodes all list through it instead of one login each."""

    key: tuple[Any, ...] = field(repr=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    service: Any = None
    error: Exception | None = None
    busy: int = 0
    used: float = 0.0
    dead: bool = False
    setup_task: asyncio.Task[Any] | None = None


_remote_pool: dict[tuple[Any, ...], RemoteLease] = {}
_remote_sweeper: asyncio.Task[None] | None = None


def remote_pool_key(
    data: dict[str, Any],
    server: str,
    info: dict[str, Any],
    profile: str | None,
    title_id: str,
    request: KeyPolicy | web.Request | None,
) -> tuple[Any, ...]:
    """What opens a remote session for one API key; requests that differ only in episode selection share one."""
    from downstream.downloader.core.remote_service import remote_service_params

    options = json.dumps(
        [
            remote_service_params(info, data),
            data.get("dl_params"),
            *(data.get(k) for k in SESSION_DL_KEYS),
            data.get("range_fallback") is True,
        ],
        sort_keys=True,
        default=str,
    )
    locale = service_options.request_locale(data, service_options.remote_locale_option_names(info, data))
    return (
        auth_policy.caller_key(request),
        server,
        data["service"],
        title_id,
        profile,
        data.get("proxy"),
        data.get("client_region"),
        bool(data.get("no_proxy")),
        options,
        locale["language"],
        locale["country"],
    )


def close_remote_services(services: list[Any]) -> None:
    for service in services:
        with suppress(Exception, SystemExit):
            service.close()


async def sweep_remote_pool() -> None:
    """Close pooled remote sessions idle for REMOTE_SESSION_IDLE."""
    while True:
        await asyncio.sleep(REMOTE_SESSION_IDLE / 4)
        now = time.monotonic()
        idle = [lease for lease in _remote_pool.values() if not lease.busy and now - lease.used > REMOTE_SESSION_IDLE]
        for lease in idle:
            del _remote_pool[lease.key]
        if idle:
            await asyncio.to_thread(close_remote_services, [lease.service for lease in idle if lease.service])
        if not _remote_pool:
            return


def reset_remote_pool() -> None:
    """Drop the cached remote lists and every pooled session, for a config reload that may change a server."""
    from downstream.downloader.core.remote_service import reset_remote_lists

    reset_remote_lists()
    leases = list(_remote_pool.values())
    _remote_pool.clear()
    for lease in leases:
        lease.dead = True
    idle = [lease.service for lease in leases if lease.service is not None and not lease.busy]
    if idle:
        threading.Thread(target=close_remote_services, args=(idle,), name="remote-pool-reset", daemon=True).start()


async def end_remote_pool(app: web.Application, last: bool = False) -> None:
    """Start the end of each remote login and of each idle pooled remote session, at server shutdown."""
    stop: RelayStop = app["relay_stop"]
    stop.started = True
    logins = list(_remote_logins.values())
    for entry in logins:
        entry.bridge.cancel()
    idle = [lease for lease in _remote_pool.values() if not lease.busy]
    for lease in idle:
        del _remote_pool[lease.key]
    stop.end(*(entry.instance for entry in logins if last or not entry.done), *(lease.service for lease in idle))
    if not last:
        asyncio.get_running_loop().call_later(LOGIN_WAIT, end_reopening, stop)


def end_reopening(stop: RelayStop) -> None:
    """End each remote session that a request in flight opens again."""
    services = [entry.instance for entry in list(_remote_logins.values())]
    services += [lease.service for lease in _remote_pool.values() if lease.service]
    stop.end(*(s for s in services if s._reopen_lock.locked() and not s.lifetime.ended))
    asyncio.get_running_loop().call_later(LOGIN_WAIT, end_reopening, stop)


async def close_remote_pool(app: web.Application) -> None:
    """End what the last requests returned to the pool, and wait LOGIN_WAIT seconds at most for every end."""
    await end_remote_pool(app, last=True)
    deadline = time.monotonic() + LOGIN_WAIT
    while any(end.is_alive() for end in app["relay_stop"].ends) and time.monotonic() < deadline:
        await asyncio.sleep(0.01)


async def lease_remote_service(
    data: dict[str, Any],
    server: str,
    info: dict[str, Any],
    profile: str | None,
    title_id: str,
    request: KeyPolicy | web.Request | None = None,
    fresh_titles: bool = False,
    relay_stop: RelayStop | None = None,
) -> RemoteLease:
    """A pooled lease on an authenticated RemoteService with its titles fetched."""
    global _remote_sweeper
    if _remote_sweeper is None or _remote_sweeper.done():
        _remote_sweeper = asyncio.get_running_loop().create_task(sweep_remote_pool())
    key = remote_pool_key(data, server, info, profile, title_id, request)
    lease = _remote_pool.setdefault(key, RemoteLease(key))
    lease.busy += 1
    try:
        async with lease.lock:
            if lease.error is not None:
                raise lease.error
            if lease.service is None:
                if lease.setup_task is None or lease.setup_task.done():
                    skip_locale = service_options.remote_locale_option_names(info, data)
                    kwargs: dict[str, Any] = {}
                    if skip_locale:
                        kwargs["skip_locale"] = skip_locale
                    if relay_stop is not None:
                        kwargs["relay_stop"] = relay_stop
                    setup = partial(setup_remote_service, **kwargs) if kwargs else setup_remote_service
                    lease.setup_task = asyncio.ensure_future(
                        asyncio.to_thread(setup, data, server, profile, title_id, request)
                    )

                    def _finalize_setup(done: asyncio.Future[Any], _lease: RemoteLease = lease) -> None:
                        if _lease.setup_task is done:
                            _lease.setup_task = None
                        if done.cancelled():
                            return
                        try:
                            svc = done.result()
                        except BaseException:
                            return
                        if svc is None:
                            return
                        if _lease.busy == 0:
                            threading.Thread(target=close_remote_services, args=([svc],), daemon=True).start()
                        else:
                            _lease.service = svc

                    lease.setup_task.add_done_callback(_finalize_setup)
                lease.service = await asyncio.shield(lease.setup_task)
            elif fresh_titles:
                lease.service._titles = None
    except BaseException as exc:
        if isinstance(exc, Exception):
            lease.error = exc
        lease.busy -= 1
        if (lease.busy == 0 or lease.error is not None) and _remote_pool.get(key) is lease:
            del _remote_pool[key]
        if lease.busy == 0 and lease.service is not None and _remote_pool.get(key) is not lease:
            svc, lease.service = lease.service, None
            threading.Thread(target=close_remote_services, args=([svc],), daemon=True).start()
        raise
    return lease


async def release_remote_service(lease: RemoteLease) -> None:
    """Return a lease. A broken session left the pool already and closes when its last holder returns it."""
    lease.busy -= 1
    lease.used = time.monotonic()
    if lease.dead and _remote_pool.get(lease.key) is lease:
        del _remote_pool[lease.key]
    if lease.dead and not lease.busy and lease.service is not None:
        await asyncio.to_thread(close_remote_services, [lease.service])


async def remote_call(lease: RemoteLease, method: Callable[..., Any], *args: Any) -> Any:
    """Run a blocking RemoteService call in a thread, answering a RemoteError with the remote's reason."""
    from downstream.downloader.core.remote_service import RemoteError

    try:
        return await asyncio.to_thread(method, *args)
    except RemoteError as exc:
        lease.dead = lease.dead or exc.session_broke
        raise relay_error(exc, lease.service.service_tag) from None


async def leased_titles(
    data: dict[str, Any],
    server: str,
    info: dict[str, Any],
    profile: str | None,
    title_id: str,
    request: KeyPolicy | web.Request | None,
    fresh_titles: bool,
    relay_stop: RelayStop | None = None,
) -> tuple[RemoteLease, Any]:
    """Lease a remote session and get its titles, once more on a new session when the pooled one broke."""
    for attempt in (1, 2):
        lease = await lease_remote_service(
            data, server, info, profile, title_id, request, fresh_titles, relay_stop=relay_stop
        )
        try:
            return lease, await remote_call(lease, lease.service.get_titles)
        except BaseException:
            await release_remote_service(lease)
            if attempt == 2 or not lease.dead:
                raise
    raise AssertionError("unreachable")


def remote_services_info(name: str, allowed: list[str] | None) -> list[dict[str, Any]]:
    """The services of one ``remote_services`` server, each marked with that server's name in ``remote``."""
    return [{**svc, "remote": name} for svc in remote_list(name) if allowed is None or svc.get("tag") in allowed]


def remote_search(
    data: dict[str, Any], server: str, query: str, request: KeyPolicy | web.Request | None = None
) -> dict[str, Any]:
    """Run a search on a ``remote_services`` server, sending this server's login files as ``search --remote`` does."""
    from downstream.downloader.core.remote_service import RemoteError

    service_instance = relay_service(data, server, http.client_profile(data), query, request)
    try:
        results = [result.to_dict() for result in service_instance.search()]
    except RemoteError as exc:
        raise relay_error(exc, data["service"]) from None
    finally:
        service_instance.session.close()
        service_instance.client.session.close()
    return {"results": results, "count": len(results)}

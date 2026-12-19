"""Served Service launch, CDM resolution, client config/plugin overlays, and search execution."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any, Final, Literal, NamedTuple

import click

from downstream.downloader.core import login, plugins
from downstream.downloader.core.api import auth_policy, http, licence_cap, service_options
from downstream.downloader.core.api import request_cache as request_cache_mod
from downstream.downloader.core.api.errors import APIError, categorize_exception
from downstream.downloader.core.api.input_bridge import InputBridge, NoUserBridge
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.api.licence_cap import is_whole_number
from downstream.downloader.core.api.request_cache import RequestCache
from downstream.downloader.core.api.sanitize import sanitize_log
from downstream.downloader.core.api.service_options import (
    LIST_HANDLER_TRANSPORT_KEYS,
    SESSION_TRANSPORT_KEYS,
)
from downstream.downloader.core.api.session_store import Lending
from downstream.downloader.core.cacher import Cacher
from downstream.downloader.core.cdm.choice import (
    choose_cdm,
    drm_system,
    is_quality_key,
    reported_client,
    service_clients,
)
from downstream.downloader.core.cdm.detect import cdm_label, cdm_system, cdm_type_stub
from downstream.downloader.core.cdm.loader import default_device, device_system
from downstream.downloader.core.config import SERVICE_LOCALE_KEYS, config
from downstream.downloader.core.drm import custom_drm
from downstream.downloader.core.launch import LaunchKeys
from downstream.downloader.core.remote_protocol import (
    DEVICE_FACT_TYPES,
    APIErrorCode,
    ClientPlugin,
    LicensingMode,
    Licensor,
    is_preference,
)
from downstream.downloader.core.services import Services
from downstream.downloader.core.tracks import Tracks
from downstream.downloader.core.utils.click_types import ContextData
from downstream.downloader.core.utils.hdr10plus import probed_tracks
from downstream.downloader.core.utils.service_params import cast_service_options

log = logging.getLogger("api")

LIST: Final = "list"
LIST_TITLES: Final = "list-titles"
SEARCH: Final = "search"

# A client's service config carries a device identity (an ESN, a few keys), never a bulk payload.
MAX_CLIENT_CONFIG_BYTES = 16384
MAX_CLIENT_PLUGINS_BYTES = 16384


def resolve_server_cdm(service: str, profile: str | None, cdm_type: str | None, app_config: Any = None) -> Any | None:
    """Get the lightweight CDM stub for the server context."""
    app_config = app_config or config
    cdm_name = choose_cdm(app_config.cdm, service, view="stub").name
    if cdm_name:
        detected_type = device_system(cdm_name, app_config)
        if detected_type:
            return cdm_type_stub(detected_type)

    if cdm_type:
        return cdm_type_stub(cdm_type)
    return None


def load_full_cdm(
    service: str,
    profile: str | None,
    cdm_type: str | None = None,
    app_config: Any = None,
    cdm_client: str | None = None,
) -> Any | None:
    """Load a real CDM object for the given service, falling back to the lightweight stub on missing/error.

    ``cdm_client`` is the service's ``cdm_client``: it keys a ``cdm`` entry with no DRM system keys.
    """
    from downstream.downloader.core.cdm import load_cdm

    app_config = app_config or config
    if not isinstance(cdm_type, str):
        cdm_type = None
    cdm_name = choose_cdm(app_config.cdm, service, profile, cdm_type, client=cdm_client).name
    wanted = drm_system(cdm_type)
    found = device_system(cdm_name, app_config) if cdm_name else None
    if (not cdm_name or found not in (None, wanted)) and (default := default_device(wanted)):
        cdm_name, found = default, None

    if not cdm_name:
        return resolve_server_cdm(service, profile, cdm_type, app_config)

    if wanted and found not in (None, wanted):
        return cdm_type_stub(wanted)

    try:
        return load_cdm(cdm_name, service_name=service)
    except Exception as exc:  # noqa: BLE001 - fall back to stub on load failure
        log.warning(
            f"load_cdm({sanitize_log(cdm_name)!r}) failed for {sanitize_log(service)}: {exc}; using lightweight stub"
        )
        return resolve_server_cdm(service, profile, cdm_type, app_config)


def server_device_requested(service_module: Any, data: dict[str, Any]) -> bool:
    """True when the request sets one of the service's ``SERVER_DEVICE_OPTIONS``, cast as the service's own options cast it."""
    options = service_options.service_options(data, getattr(service_module, "SERVER_DEVICE_OPTIONS", ()))
    params = getattr(getattr(service_module, "cli", None), "params", ())
    try:
        return any(cast_service_options(params, None, options).values())
    except click.BadParameter:
        return False


def choose_session_cdm(policy: KeyPolicy, service: str, data: dict[str, Any]) -> tuple[bool, int | None]:
    """``(server_cdm, max_height)`` for a new remote session."""
    if not policy.allows("server_cdm", service):
        return False, None
    if data.get("server_cdm") is False and client_has_device(data):
        if not server_device_requested(Services.load(service), data):
            return False, None
    cap = policy.max_height(service)
    return licence_cap.session_fits(cap, service, data.get("quality"), client_has_device(data)), cap


def client_has_device(data: dict[str, Any]) -> bool:
    """True when the client sent its device, or the client kinds it loads a device for once the service picks one."""
    return bool(data.get("cdm_type") or client_kinds(data.get("cdm_clients")))


def session_licensing(policy: KeyPolicy, service: str, data: dict[str, Any]) -> LicensingMode:
    """The licensing mode of a new remote session, before the service is built."""
    use_server_cdm, max_height = choose_session_cdm(policy, service, data)
    if use_server_cdm:
        return LicensingMode(Licensor.SERVER_CDM, max_height)
    if client_has_device(data):
        return LicensingMode(Licensor.CLIENT_DEVICE, max_height, policy.allows("server_vault", service))
    return LicensingMode(Licensor.NO_DEVICE, max_height)


def client_credential(data: dict[str, Any]) -> Any:
    """The Credential a client sent as ``credentials``, or None when it sent no username."""
    from downstream.downloader.core.credential import Credential

    cred_data = data.get("credentials")
    if not isinstance(cred_data, dict) or cred_data.get("username") is None:
        return None
    return Credential(
        username=cred_data["username"], password=cred_data.get("password") or "", extra=cred_data.get("extra")
    )


def server_login_material(
    data: dict[str, Any], normalized_service: str, account: str | None, profile: str | None, client_only: bool = False
) -> tuple[Any, Any]:
    """(cookies, credential) for a served service."""
    from downstream.downloader.core.api.stats import stats

    if account:
        return (
            auth_policy.server_account_cookies(normalized_service, profile),
            login.get_credentials(normalized_service, profile),
        )
    if not client_only and stats.mode != "remote_only":
        return login.get_cookie_jar(normalized_service, profile), login.get_credentials(normalized_service, profile)
    return auth_policy.load_client_cookies(data.get("cookies")), client_credential(data)


def supplied_config(supplied: Any) -> dict[str, Any]:
    """The ``service_config`` a remote client sent, refused unless it is an object under the size cap."""
    if supplied is None:
        return {}
    if not isinstance(supplied, dict) or len(json.dumps(supplied, default=str)) > MAX_CLIENT_CONFIG_BYTES:
        raise APIError(
            APIErrorCode.INVALID_INPUT, f"service_config must be an object under {MAX_CLIENT_CONFIG_BYTES} bytes"
        )
    return supplied


def merge_preferences(service_config: dict[str, Any], supplied: Any) -> dict[str, Any]:
    """The service config with the client's ``preferences`` merged key by key over the server's, in every remote session."""
    preferences = supplied_config(supplied).get("preferences")
    if preferences is None:
        return service_config
    if not isinstance(preferences, dict) or not all(map(is_preference, preferences.values())):
        raise APIError(
            APIErrorCode.INVALID_INPUT, "service_config.preferences must be an object of strings, numbers or booleans"
        )
    own = service_config.get("preferences")
    return {**service_config, "preferences": {**(own if isinstance(own, dict) else {}), **preferences}}


def client_config_overlay(
    service_config: dict[str, Any], allowed: Iterable[str], supplied: Any
) -> tuple[dict[str, Any], bool]:
    """The service config for a remote session that the client's own device licenses, and whether the client sent an identity."""
    allowed = set(allowed) - {"preferences"}
    supplied = supplied_config(supplied)

    def scalar(value: Any) -> bool:
        return isinstance(value, str) or is_whole_number(value)

    for key, value in supplied.items():
        if key in allowed and not scalar(value) and not (isinstance(value, dict) and all(map(scalar, value.values()))):
            raise APIError(
                APIErrorCode.INVALID_INPUT,
                f"service_config.{key} must be a string, a whole number, or an object of them",
            )
    identity = any(key in allowed and scalar(value) for key, value in supplied.items())
    merged = {k: v for k, v in service_config.items() if not identity or k not in allowed or isinstance(v, dict)}
    for key, value in supplied.items():
        if key == "preferences":
            continue
        if key not in allowed:
            log.warning(f"Ignoring service_config.{sanitize_log(str(key))}: the service does not take it from a client")
        elif isinstance(value, dict):
            existing = merged.get(key)
            base = existing if isinstance(existing, dict) else {}
            merged[key] = {**{k: v for k, v in base.items() if str(k) not in value}, **value}
        else:
            merged[key] = value
    return merged, identity


def client_plugins(listed: Any) -> dict[str, ClientPlugin] | None:
    """The DRM plugins that a remote client listed when it created the remote session; None for a client too old to list them."""
    if listed is None:
        return None

    def well_formed(entry: Any) -> bool:
        device = entry.get("device", {}) if isinstance(entry, dict) else None
        return (
            isinstance(device, dict)
            and isinstance(entry.get("version", ""), str)
            and all(isinstance(value, DEVICE_FACT_TYPES) for value in device.values())
        )

    if not (
        isinstance(listed, dict)
        and all(map(well_formed, listed.values()))
        and len(json.dumps(listed)) <= MAX_CLIENT_PLUGINS_BYTES
    ):
        raise APIError(
            APIErrorCode.INVALID_INPUT,
            f"plugins must be an object of plugin versions and device facts under {MAX_CLIENT_PLUGINS_BYTES} bytes",
        )
    return listed


MAX_CLIENT_KINDS = 32


def client_kinds(listed: Any) -> tuple[str, ...] | None:
    """The client kinds of its own ``cdm`` entry that a remote client sent when it created the remote session; None for none."""
    if listed is None:
        return None
    if not (
        isinstance(listed, list)
        and len(listed) <= MAX_CLIENT_KINDS
        and all(isinstance(kind, str) and 0 < len(kind) <= 64 for kind in listed)
    ):
        raise APIError(
            APIErrorCode.INVALID_INPUT, f"cdm_clients must be a list of at most {MAX_CLIENT_KINDS} client kinds"
        )
    return tuple(kind for kind in map(str.lower, listed) if kind != "default" and not is_quality_key(kind))


def follow_served_client(service: Any) -> None:
    """Make the device of a served service follow the client kind that it reports, when its launch loaded a server device."""
    if follow := getattr(getattr(getattr(service, "ctx", None), "obj", None), "follow_client", None):
        follow(service)


def followed_tracks(service: Any, title: Any) -> Any:
    """The tracks of ``title``, after which the device follows the client kind that the service reports."""
    tracks = probed_tracks(service, title)
    follow_served_client(service)
    return tracks


def refuse_missing_plugins(session: Any, tracks: Tracks) -> None:
    """Refuse a title with a plugin DRM track that the remote client cannot decrypt, before its track list goes out."""
    listed = session.client_plugins
    needed = {drm.plugin_id for t in [*tracks.videos, *tracks.audio] if (drm := custom_drm(t))}
    if missing := sorted(needed - set(listed or ())):
        why = "and your downstream sends no plugin list" if listed is None else "which your downstream does not have"
        raise APIError(APIErrorCode.DRM_ERROR, f"This title needs the DRM plugin {missing[0]!r}, {why}")


def client_device_cdm(
    data: dict[str, Any], input_bridge: InputBridge | None, server_device: Callable[[], Any] | None = None
) -> Any:
    """The service's view of the client's device: a relaying stand-in when the client can answer CDM calls."""
    from downstream.downloader.core.cdm.client_relay import ClientDeviceCdm

    level = data.get("cdm_security_level")
    level = level if is_whole_number(level) else None
    if input_bridge is None or plugins.get(data.get("cdm_type")):
        return cdm_type_stub(str(data.get("cdm_type")), level)

    from pywidevine import DeviceTypes

    system_id = data.get("cdm_system_id")
    device_type = data.get("cdm_device_type")
    if device_type is not None and device_type not in DeviceTypes.__members__:
        raise APIError(
            APIErrorCode.INVALID_INPUT, f"cdm_device_type must be one of {', '.join(DeviceTypes.__members__)}"
        )
    return ClientDeviceCdm(
        input_bridge,
        server_device=server_device,
        is_playready=data.get("cdm_type") == "playready",
        security_level=level,
        system_id=system_id if is_whole_number(system_id) else None,
        device_type=DeviceTypes[device_type] if device_type else None,
    )


def relayed_follow(bridge: InputBridge, server_device: Callable[[], Any]) -> Callable[[Any], None]:
    """The ``follow_client`` of a client-device session: the client loads its own device for the kind the service
    reports, and the service gets a stand-in for that device. A client that cannot is asked once per kind."""
    asked: str | None = None

    def follow(served: Any) -> None:
        nonlocal asked
        kind = reported_client(served)
        if kind == asked:
            return
        asked = kind
        try:
            facts = bridge.request_cdm({"op": "follow", "client": kind})
        except (RuntimeError, TimeoutError) as e:
            log.warning(f"The client kept its device for client {kind}: {e}")
            return
        served.ctx.obj.cdm = client_device_cdm(facts, bridge, server_device)

    return follow


@dataclass(frozen=True)
class SessionLaunch:
    """What a remote session chose before its service is built: the session purpose of :func:`launch_served`."""

    proxy: tuple[str | None, list[Any]]
    policy: KeyPolicy
    server_account: bool
    licensing: LicensingMode
    input_bridge: InputBridge
    cache_dir: str
    client_plugins: dict[str, ClientPlugin] | None = None
    auth_only: bool = False
    local_server_auth: bool = False
    cdm_clients: tuple[str, ...] | None = None
    lending: Lending = field(default_factory=Lending)


class Launched(NamedTuple):
    """A served service, the login material it authenticates with, and the licensing of a remote session after the build."""

    service: Any
    cookies: Any
    credential: Any
    licensing: LicensingMode | None = None


def launch_served(
    purpose: Literal["list", "list-titles", "search"] | SessionLaunch,
    data: dict[str, Any],
    service: str,
    title: str,
    profile: str | None,
    policy: KeyPolicy | None = None,
    request_cache: RequestCache | None = None,
) -> Launched:
    """Build the service that ``data`` asks for, for a list, a search or a remote session.

    A list or search service comes back authenticated, unless its ``ANONYMOUS_SEARCH`` or ``ANONYMOUS_LIST_TITLES``
    flag skips the login for that purpose; a remote session authenticates later.
    """
    session = purpose if isinstance(purpose, SessionLaunch) else None
    api_key = auth_policy.caller_key(policy)
    eff_policy = session.policy if session else (policy if policy is not None else KeyPolicy.of(None))
    server_config = service_config = eff_policy.service_yaml(service)
    if session:
        server_config = service_config = merge_preferences(server_config, data.get("service_config"))
    proxy_param, proxy_providers = (
        session.proxy if session else auth_policy.resolve_handler_proxy(data, service, policy)
    )

    if session:
        account = (profile or "default") if session.server_account else None
    else:
        account = auth_policy.resolve_server_account(eff_policy, service, data.get("client_region"))
        if account:
            profile = None if account == "default" else account

    service_module = Services.load(service)
    locale = service_options.request_locale(data, service_options.service_locale_option_names(service_module, data))
    key_config = eff_policy.cdm_config()
    licensing = session.licensing if session else None
    client_identity = False
    cdm: Any
    follow_client = None
    if session and session.licensing.client_device:
        client_config = getattr(service_module, "CLIENT_CONFIG", ())
        if client_config:
            service_config, client_identity = client_config_overlay(
                server_config, client_config, data.get("service_config")
            )

        def take_server_identity() -> None:
            if service_config is not server_config:
                requested = {
                    k: service_config.get(k) for k in SERVICE_LOCALE_KEYS if locale[k.removeprefix("default_")]
                }
                service_config.clear()
                service_config.update(server_config, **requested)
            if session_cache is not None:
                session_cache.route = own_cache(session, client_identity=False).route

        def lend_server_device() -> Any:
            device = load_full_cdm(service, profile, None, key_config)
            session.lending.lend(take_server_identity)
            return device

        cdm = client_device_cdm(data, session.input_bridge, lend_server_device)
    else:
        if session is None:
            follows_client = not server_device_requested(service_module, data)
        elif session.licensing.server_cdm:
            follows_client = choose_cdm(key_config.cdm, service).both and not server_device_requested(
                service_module, data
            )
        else:
            follows_client = True
        cdm_type = data.get("cdm_type") if follows_client else None
        cdm = load_full_cdm(service, profile, cdm_type, key_config)
        if drm_system(cdm_type) in (None, "widevine", "playready"):
            followed_name = choose_cdm(key_config.cdm, service, profile, cdm_type).name

            def follow_client(served: Any) -> None:
                """Load the server's device for the client kind that ``served`` reports, when it names another device."""
                nonlocal followed_name
                kind = reported_client(served)
                name = choose_cdm(key_config.cdm, service, profile, cdm_type, client=kind).name
                if name == followed_name:
                    return
                parent_ctx.obj.cdm = load_full_cdm(service, profile, cdm_type, key_config, cdm_client=kind)
                followed_name = name
                log.info(f"Loaded {cdm_label(parent_ctx.obj.cdm)} CDM {name} for {service} client {kind}")

    server_licenses = session.licensing.server_cdm if session else eff_policy.allows("server_cdm", service)
    service_instance: Any = None
    session_cache: Cacher | None = None

    def own_cache(launch: SessionLaunch, client_identity: bool) -> Cacher:
        """The cache of a remote session with no server login, with the identity keys of the server's device apart."""
        return request_cache_mod.keyed_cache(
            launch.cache_dir,
            service_instance,
            service,
            api_key,
            eff_policy,
            temporary=True,
            client_identity=client_identity,
        )

    def server_cdm_for(system: str, quality: int | None = None) -> Any:
        """The server's device of ``system``; when the device of the session's height is of another system, the whole
        entry gives it, as in ``dl.cdm_for``."""
        view = key_config
        cdm_client = reported_client(service_instance)
        name = choose_cdm(view.cdm, service, profile, system, client=cdm_client).name
        if not name or device_system(name, view) not in (None, drm_system(system)):
            view = replace(eff_policy, quality=None).cdm_config()
        return load_full_cdm(service, profile, system, view, cdm_client=cdm_client)

    listed_plugins = (session.client_plugins if session else None) or {}
    own_kinds = session.cdm_clients if session and session.licensing.client_device else None

    def client_cdm_for(system: str, quality: int | None = None) -> Any:
        if not plugins.get(system):
            return cdm if cdm_system(cdm) == system else None
        device = listed_plugins.get(system, {}).get("device")
        return None if device is None else cdm_type_stub(system, facts=device)

    anonymous = (purpose == SEARCH and getattr(service_module, "ANONYMOUS_SEARCH", False)) or (
        purpose == LIST_TITLES and getattr(service_module, "ANONYMOUS_LIST_TITLES", False)
    )
    cookies, credential = (
        (None, None)
        if anonymous
        else server_login_material(
            data, service, account, profile, session is not None and not session.local_server_auth
        )
    )

    keys: LaunchKeys = {"cookies_supplied": cookies is not None}
    if session:
        keys["client_device"] = session.licensing.client_device
        keys["client_identity"] = client_identity
        if session.auth_only:
            keys["auth_only"] = True
    parent_ctx = service_options.served_parent(
        ContextData(
            config=service_config,
            cdm=cdm,
            proxy_providers=proxy_providers,
            profile=profile,
            cdm_for=server_cdm_for if server_licenses else client_cdm_for if session else None,
            cdm_clients=service_clients(key_config.cdm, service, config.credentials)
            if own_kinds is None
            else own_kinds,
            follow_client=follow_client,
        ),
        data,
        keys,
        proxy_param,
        profile if session else None,
        SESSION_TRANSPORT_KEYS if session else frozenset(),
        locale,
    )

    if purpose == SEARCH:
        try:
            service_instance = service_options.instantiate_service(parent_ctx, service_module, title)
        except (ConnectionError, click.ClickException) as exc:
            raise categorize_exception(exc, {"service": service}) from exc
        except Exception as exc:
            raise APIError(
                APIErrorCode.SERVICE_ERROR, f"Failed to initialize service: {exc}", details={"service": service}
            ) from exc
    else:
        transport_keys = SESSION_TRANSPORT_KEYS if session else LIST_HANDLER_TRANSPORT_KEYS
        service_instance = service_options.instantiate_service(parent_ctx, service_module, title, data, transport_keys)
    follow_served_client(service_instance)

    if session:
        served = getattr(getattr(service_instance, "ctx", None), "obj", None)
        stand_in = getattr(served, "cdm", None)
        if session.lending.lent or getattr(stand_in, "lent", False) is True:
            licensing = session.licensing.lent()
        elif served is not None and session.licensing.client_device and not plugins.get(data.get("cdm_type")):
            # set after the launch: the client answers a relayed call only once its session exists
            follow_relayed = relayed_follow(session.input_bridge, lend_server_device)

            def follow_until_lent(served: Any) -> None:
                """On the server's device the service follows no client kind, as after a lend during the launch."""
                if not session.lending.lent:
                    follow_relayed(served)

            served.follow_client = follow_until_lent

    if account:
        account_tag = f"_accounts/{service}/{account}"
        service_instance.cache = request_cache_mod.keyed_cache(
            account_tag, service_instance, service, api_key, eff_policy
        )
    elif session and session.local_server_auth:
        service_instance.cache = request_cache_mod.keyed_cache(service, service_instance, service, api_key, eff_policy)
    elif session and licensing:
        with session.lending.lock:
            session_cache = own_cache(session, licensing.client_identity and not session.lending.lent)
        service_instance.cache = session_cache
    elif request_cache is not None:
        client_login = cookies is not None or credential is not None
        request_cache.attach(service_instance, data, service, client_login, eff_policy)

    service_instance._input_bridge = session.input_bridge if session else NoUserBridge()
    if not session and not anonymous:
        service_instance.authenticate(cookies, credential)
        follow_served_client(service_instance)
    return Launched(service_instance, cookies, credential, licensing)


def run_service_search(
    data: dict[str, Any],
    normalized_service: str,
    query: str,
    policy: KeyPolicy | None = None,
    request_cache: RequestCache | None = None,
) -> list[dict[str, Any]]:
    """Launch the service for a search and run it, in one worker thread, so the event loop stays free."""
    service_instance = launch_served(
        SEARCH, data, normalized_service, query, http.client_profile(data), policy, request_cache
    ).service
    results: list[dict[str, Any]] = []
    try:
        for result in service_instance.search():
            results.append(result.to_dict())
    except NotImplementedError:
        raise APIError(
            APIErrorCode.SERVICE_ERROR,
            f"Search is not supported by {normalized_service}",
            details={"service": normalized_service},
        ) from None
    return results

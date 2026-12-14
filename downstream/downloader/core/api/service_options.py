"""Pure Service option coercion, locale normalization, click instantiation, and transport key tables."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Iterable, Sequence
from collections.abc import Set as AbstractSet
from typing import Any

import click

from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.api.sanitize import sanitize_log
from downstream.downloader.core.dl_options import DEFAULT_DOWNLOAD_PARAMS
from downstream.downloader.core.launch import LaunchKeys, served_context
from downstream.downloader.core.remote_protocol import APIErrorCode, SessionCreate
from downstream.downloader.core.run_plan import PlanError, served_plan
from downstream.downloader.core.service import AUTH_ONLY_TITLE
from downstream.downloader.core.services import Services
from downstream.downloader.core.utils.click_types import SEASON_RANGE, SERVICE_COUNTRY, SERVICE_LANGUAGE, ContextData
from downstream.downloader.core.utils.service_params import FLAT_DL_KEYS, cast_service_options, service_options

log = logging.getLogger("api")

# Keys that are part of the API transport envelope, not service.cli options.
LIST_HANDLER_TRANSPORT_KEYS = {
    "service",
    "title_id",
    "profile",
    "season",
    "episode",
    "part",
    "wanted",
    "proxy",
    "no_proxy",
    "query",
    "service_params",
    "cache",
    "dl_params",
}

# "client" stays out: a flat "client" value with no service_params is a service option.
DL_TRANSPORT_KEYS = FLAT_DL_KEYS | DEFAULT_DOWNLOAD_PARAMS.keys()
SESSION_TRANSPORT_KEYS = (SessionCreate.__required_keys__ | SessionCreate.__optional_keys__) - {"client"}


def service_locale_option_names(service_module: Any, data: dict[str, Any]) -> set[str]:
    """The ``language``/``country`` names a service's own click options claim on a flat request."""
    if isinstance(data.get("service_params"), dict):
        return set()
    params = getattr(getattr(service_module, "cli", None), "params", ())
    return {p.name for p in params if getattr(p, "name", None) in ("language", "country")}


def loaded_service_locale_option_names(service: str, data: dict[str, Any]) -> set[str]:
    """:func:`service_locale_option_names` of the service ``service``; none for a tag that does not load."""
    if isinstance(data.get("service_params"), dict) or not ({"language", "country"} & data.keys()):
        return set()
    try:
        service_module = Services.load(service)
    except KeyError:
        return set()
    return service_locale_option_names(service_module, data)


def remote_locale_option_names(info: dict[str, Any], data: dict[str, Any]) -> set[str]:
    """The ``language``/``country`` names a remote server's service options claim on a flat request."""
    if isinstance(data.get("service_params"), dict):
        return set()
    names = set()
    for attr in ("cli_params", "options"):
        for opt in info.get(attr) or ():
            name = opt.get("name") if isinstance(opt, dict) else None
            if name in ("language", "country"):
                names.add(name)
    return names


def request_locale(data: dict[str, Any], skip_keys: AbstractSet[str] = frozenset()) -> dict[str, str | None]:
    """The request's ``language`` and ``country``, normalized; an invalid one is ``400 INVALID_PARAMETERS``."""
    locale: dict[str, str | None] = {}
    for key, kind in (("language", SERVICE_LANGUAGE), ("country", SERVICE_COUNTRY)):
        value = data.get(key)
        try:
            locale[key] = None if value is None or value == "" else kind.convert(value, None, None)
        except click.BadParameter as e:
            if key not in skip_keys:
                raise APIError(APIErrorCode.INVALID_PARAMETERS, f"Invalid {key}: {sanitize_log(e.message)}") from None
            locale[key] = None
    return locale


def served_parent(
    obj: ContextData,
    data: dict[str, Any],
    keys: LaunchKeys,
    proxy: str | None,
    profile: str | None = None,
    flat: AbstractSet[str] = frozenset(),
    locale: dict[str, str | None] | None = None,
) -> click.Context:
    """The parent context of a served service, with the dl options of :func:`served_plan` for the request ``data``."""
    try:
        plan = served_plan(data, proxy, profile, flat)
    except PlanError as e:
        raise APIError(APIErrorCode.INVALID_PARAMETERS, e.message) from None
    plan.params.update(locale or {})
    return served_context(obj, plan, keys)


def cast_or_refuse(params: Iterable[click.Parameter], ctx: Any, options: dict[str, Any]) -> dict[str, Any]:
    """``cast_service_options``, with a refused value as ``400 INVALID_PARAMETERS``."""
    try:
        return cast_service_options(params, ctx, options)
    except click.BadParameter as e:
        name = e.param.name if e.param and e.param.name else "?"
        raise APIError(
            APIErrorCode.INVALID_PARAMETERS, f"Invalid service option '{sanitize_log(name)}': {sanitize_log(e.message)}"
        ) from e


def requested_service_options(
    data: dict[str, Any], cli_params: Sequence[click.Parameter], transport_keys: AbstractSet[str]
) -> tuple[dict[str, Any], list[str]]:
    """The ``service_options`` in ``data`` under their dest names, and the flat keys left as dl values."""
    names = {p.name for p in cli_params if p.name and p.name != "title"}
    nested = data.get("service_params")
    if isinstance(nested, dict):
        flagged = {o.lstrip("-/").replace("-", "_").lower(): p.name for p in cli_params for o in p.opts}
        renamed = {flagged.get(k, k): v for k, v in nested.items() if k not in names}
        data = {**data, "service_params": {**renamed, **nested}}
    ignored = (
        sorted(
            k
            for k in names & transport_keys & data.keys()
            if k not in FLAT_DL_KEYS - {"profile"} and data.get(k) is not None
        )
        if nested is None
        else []
    )
    return service_options(data, names, transport_keys), ignored


def warn_ignored(ignored: Iterable[str]) -> None:
    """Log each flat key that ``requested_service_options`` kept as a dl value."""
    for k in ignored:
        log.warning(f"Ignoring flat '{sanitize_log(k)}' as a service option, send it under 'service_params'")


def takes_title(cli: Any, cli_params: Sequence[click.Parameter]) -> bool:
    """Whether a service cli takes a ``title``: as a click parameter, or as a keyword of its callback."""
    if any(p.name == "title" for p in cli_params):
        return True
    try:
        param = inspect.signature(getattr(cli, "callback", cli)).parameters.get("title")
    except (TypeError, ValueError):
        return False
    return param is not None and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)


def instantiate_service(
    parent_ctx: Any,
    service_module: Any,
    title: str,
    data: dict[str, Any] | None = None,
    transport_keys: AbstractSet[str] = frozenset(),
) -> Any:
    """Instantiate a service by invoking its click cli with the ``requested_service_options`` in ``data``."""
    cli_params = getattr(getattr(service_module, "cli", None), "params", []) or []
    options, ignored = requested_service_options(data or {}, cli_params, transport_keys)
    extras = cast_or_refuse(cli_params, parent_ctx, options)
    warn_ignored(ignored)
    if parent_ctx.params.get("auth_only"):
        if not takes_title(service_module.cli, cli_params):
            return parent_ctx.invoke(service_module.cli, **extras)
        title = AUTH_ONLY_TITLE
    return parent_ctx.invoke(service_module.cli, title=title, **extras)


def part_key_suffix(part: int | None) -> str:
    """`.2` selection-syntax suffix for a part-ful episode, empty otherwise."""
    return f".{part}" if part is not None else ""


def discrete_episode_key(season: object, episode: object, part: int | None) -> str:
    """Only the wanted expression may request an open range."""
    if not (str(season).isdecimal() and str(episode).isdecimal() and (part is None or str(part).isdecimal())):
        raise APIError(APIErrorCode.INVALID_PARAMETERS, "Invalid season, episode or part")
    return f"{season}x{episode}{part_key_suffix(part)}"


def listed_titles(titles: Any) -> list[Any]:
    """The result of a service's get_titles() as a list."""
    if titles is None:
        raise APIError(APIErrorCode.SERVICE_ERROR, "The service returned no titles.")
    return list(titles) if hasattr(titles, "__iter__") and not isinstance(titles, str) else [titles]


def wanted_refusal(wanted: Any) -> str | None:
    """Why dl could not parse ``wanted``, or None when it can."""
    try:
        SEASON_RANGE.convert(wanted or [])
    except click.BadParameter as e:
        return f"Invalid wanted parameter: {e.message}"
    return None


def relay_label(data: dict[str, Any]) -> str:
    """How the remote server's dashboard names this relay: the REST client's own ``client_name``, if it sent one."""
    name = data.get("client_name")
    return f"serve ({name[:64] if isinstance(name, str) and name.strip() else 'REST API'})"

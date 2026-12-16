"""Service catalogue inspection, release update cache, and config redaction helpers."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from pathlib import Path
from typing import Any

import click

from downstream.downloader.core import __version__, services
from downstream.downloader.core.services import Services
from downstream.downloader.core.update_checker import UpdateChecker
from downstream.downloader.core.utils.redact import REDACTED, URL_USERINFO_RE
from downstream.downloader.core.wire import enum_name

log = logging.getLogger("api")

UPDATE_CHECK_TTL = 300.0
UPDATE_CHECK: list[tuple[float, str | None]] = []

SERVICE_DEFAULTS: dict[str, Any] = {
    "aliases": [],
    "geofence": [],
    "geoblock": [],
    "title_regex": None,
    "url": None,
    "help": None,
}
SERVICE_DETAILS: dict[str, tuple[Any, dict[str, Any]]] = {}

CONFIG_SECRET_KEY_RE = re.compile(
    r"secret|passw|pwd|token|api[_-]?key|credential|auth|cookie|bearer|private", re.IGNORECASE
)


async def latest_release() -> str | None:
    """The newer release the update check reports, kept for ``UPDATE_CHECK_TTL`` seconds: clients poll health."""
    if UPDATE_CHECK and time.monotonic() - UPDATE_CHECK[0][0] < UPDATE_CHECK_TTL:
        return UPDATE_CHECK[0][1]
    latest = await asyncio.to_thread(UpdateChecker.check_for_updates_sync, __version__)
    UPDATE_CHECK[:] = [(time.monotonic(), latest)]
    return latest


def json_value(value: Any) -> Any:
    """A click default or choice as JSON: a named object such as an enum member by its name, else text."""
    if value is None or (isinstance(value, (str, int, float, bool)) and not hasattr(value, "name")):
        return value
    return enum_name(value)


def service_catalogue(tags: list[str]) -> dict[str, dict[str, Any]]:
    """The catalogue entry of each tag, or the defaults for one that fails; slow on the first call after a reload."""
    entries: dict[str, dict[str, Any]] = {}
    for tag in tags:
        try:
            entries[tag] = service_details(tag)
        except Exception as e:
            log.warning(f"Could not load details for service {tag}: {e}")
            entries[tag] = {**SERVICE_DEFAULTS, "tag": tag}
    return entries


def service_details(tag: str) -> dict[str, Any]:
    """The catalogue entry of one service, built again only when its service module reloads."""
    service_module = Services.load(tag)
    hit = SERVICE_DETAILS.get(tag)
    if hit and hit[0] is service_module:
        return hit[1]
    service_data: dict[str, Any] = {**SERVICE_DEFAULTS, "tag": tag}

    service_data["aliases"] = list(getattr(service_module, "ALIASES", ()) or ())
    service_data["geofence"] = list(getattr(service_module, "GEOFENCE", ()) or ())
    service_data["geoblock"] = list(getattr(service_module, "GEOBLOCK", ()) or ())

    if hasattr(service_module, "TITLE_RE"):
        title_re = service_module.TITLE_RE
        if isinstance(title_re, re.Pattern):
            service_data["title_regex"] = title_re.pattern
        elif isinstance(title_re, str):
            service_data["title_regex"] = title_re
        elif isinstance(title_re, (list, tuple)):
            patterns = []
            for item in title_re:
                if isinstance(item, re.Pattern):
                    patterns.append(item.pattern)
                elif isinstance(item, str):
                    patterns.append(item)
            service_data["title_regex"] = patterns if patterns else None

    if hasattr(service_module, "cli") and hasattr(service_module.cli, "short_help"):
        service_data["url"] = service_module.cli.short_help

    if hasattr(service_module, "cli") and hasattr(service_module.cli, "params"):
        cli_params = []
        ctx = click.Context(click.Command(tag))
        for param in service_module.cli.params:
            param_info: dict[str, Any] = {"name": getattr(param, "name", None)}
            if param.param_type_name == "argument":
                param_info["kind"] = "argument"
                param_info["required"] = param.required
            else:
                param_info["kind"] = "option"
                param_info["opts"] = list(param.opts) if hasattr(param, "opts") else []
                param_info["secondary_opts"] = list(getattr(param, "secondary_opts", []))
                param_info["is_flag"] = getattr(param, "is_flag", False)
                default = param.default
                if type(default).__name__ == "Sentinel" and isinstance(param, click.Option):
                    default = click.Option.get_default(param, ctx, call=False)
                if callable(default) or type(default).__name__ == "Sentinel":
                    default = None
                elif isinstance(default, list):
                    default = [json_value(item) for item in default]
                else:
                    default = json_value(default)
                param_info["default"] = default
                param_info["help"] = getattr(param, "help", None)
                param_info["type"] = param.type.name if hasattr(param.type, "name") else str(param.type)
                if isinstance(param.type, click.Choice):
                    param_info["choices"] = [json_value(choice) for choice in param.type.choices]
                param_info["multiple"] = getattr(param, "multiple", False)
            cli_params.append(param_info)
        service_data["cli_params"] = cli_params

    if service_module.__doc__:
        service_data["help"] = service_module.__doc__.strip()

    from downstream.downloader.core.service import Service as _BaseService

    service_data["needs_auth"] = getattr(service_module, "authenticate", None) is not _BaseService.authenticate
    client_config = getattr(service_module, "CLIENT_CONFIG", ())
    if client_config:
        service_data["client_config"] = list(client_config)
    service_data["has_search"] = getattr(service_module, "search", None) is not _BaseService.search
    service_data["anonymous_search"] = bool(getattr(service_module, "ANONYMOUS_SEARCH", False))
    service_data["has_drm"] = (
        getattr(service_module, "get_widevine_license", None) is not _BaseService.get_widevine_license
        or getattr(service_module, "get_playready_license", None) is not _BaseService.get_playready_license
        or hasattr(service_module, "get_fairplay_bridge_license")
    )

    methods = []
    if service_data["needs_auth"]:
        declared = getattr(service_module, "AUTH_METHODS", None)
        if declared:
            methods = list(declared)
        else:
            try:
                src_lines = inspect.getsource(service_module.authenticate).splitlines()
                start = next((i + 1 for i, ln in enumerate(src_lines) if ln.rstrip().endswith(":")), 1)
                body = "\n".join(src_lines[start:])
                if "cookies" in body:
                    methods.append("cookies")
                if "credential" in body:
                    methods.append("credentials")
            except (OSError, TypeError):
                pass
            if not methods:
                methods = ["cookies"]
    service_data["auth_methods"] = methods

    SERVICE_DETAILS[tag] = (service_module, service_data)
    return service_data


_SERVICE_CATALOGUE_IMPL = service_catalogue
_SERVICE_DETAILS_IMPL = service_details


def cached_catalogue(tags: list[str]) -> dict[str, dict[str, Any]] | None:
    """Return only already-loaded details. Imports and reloads belong in the worker thread."""
    if service_catalogue is not _SERVICE_CATALOGUE_IMPL or service_details is not _SERVICE_DETAILS_IMPL:
        return None
    entries = {}
    for tag in tags:
        hit = SERVICE_DETAILS.get(tag)
        if hit is None or hit[0] is not services.MODULES.get(tag):
            return None
        entries[tag] = hit[1]
    return entries


def redact_config(value: Any) -> Any:
    """Recursively mask secret-looking config keys and URL userinfo. Stringify paths."""
    if isinstance(value, dict):
        return {
            str(k): (REDACTED if v and CONFIG_SECRET_KEY_RE.search(str(k)) else redact_config(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_config(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, str) and "@" in value:
        return URL_USERINFO_RE.sub(f"{REDACTED}@", value)
    return value


def scrub_secret_keys(value: Any) -> Any:
    """``value`` without any dict entry, at any depth, whose key looks like a secret."""
    if isinstance(value, dict):
        return {k: scrub_secret_keys(v) for k, v in value.items() if not CONFIG_SECRET_KEY_RE.search(str(k))}
    if isinstance(value, list):
        return [scrub_secret_keys(v) for v in value]
    return value

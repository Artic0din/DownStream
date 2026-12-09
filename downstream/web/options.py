"""Downloader options, derived from ``downstream.downloader.core.dl_options`` plus web request-envelope options.

The page and config.yaml name an option by its long flag (--a-lang), as on the command line;
Engine / REST API takes it by name (a_lang) and typed (["fr"]). Downloadable ``dl`` options
come straight from ``downstream.downloader.core.dl_options.DL_OPTIONS`` so the web UI cannot
drift out of sync with the core API table. A Service's own options come from its ``cli_params``.
"""

from collections.abc import Mapping
import shlex
from types import MappingProxyType

from downstream.downloader.core.dl_options import (
    DL_OPTIONS as CORE_DL_OPTIONS,
    EMPTY_IS_A_VALUE,
    UI_EXCLUDED_DL_OPTIONS,
    UiOption,
)
from downstream.downloader.core.tracks.priority import PRIORITY_CONFIG

from .files import CREDENTIALS, display_argument

# Request-envelope and Relay routing options accepted by the web UI / Engine outside ``dl`` click params.
WEB_ENVELOPE_OPTIONS: dict[str, UiOption] = {
    "remote": UiOption(
        "flag",
        "Use a remote downloader server from remote_services in downstream.yaml for the service's own calls and its licences; the files still download here. Set it for one service in Per service.",
    ),
    "server": UiOption(
        "text",
        "Name of the remote server from remote_services, when several are configured. Only with --remote.",
    ),
    "cdm": UiOption(
        "text",
        "Use this CDM device (its name) for the download, over downstream.yaml's cdm: section. Downloader refuses it unless downstream.yaml allows it with serve: cdm_overrides (true, or a list of devices).",
        since_6=True,
    ),
    "cdm_type": UiOption(
        "text",
        "The DRM to license with, for a service that takes both: its device of that kind in the cdm: section.",
        choices=("widevine", "playready"),
        api_only=True,
    ),
}

_UI_OPTIONS: list[tuple[str, UiOption]] = [
    *((name, spec) for name, spec in WEB_ENVELOPE_OPTIONS.items() if name in ("remote", "server")),
    *((name, option.ui) for name, option in CORE_DL_OPTIONS.items() if option is not None and option.ui is not None),
    *((name, spec) for name, spec in WEB_ENVELOPE_OPTIONS.items() if name not in ("remote", "server")),
]

# Derived (name, kind, help, choices) table kept for callers that inspect DL_OPTIONS directly.
DL_OPTIONS: list[tuple[str, str, str, list[str]]] = [
    (name, spec.kind, spec.help, list(spec.choices)) for name, spec in _UI_OPTIONS
]

SERVICE_TYPES = {
    "boolean": "flag",
    "integer": "int",
    "float": "number",
}  # click's type names; the rest is text

# Where Downloader's long flag is not the name with dashes.
FLAGS: dict[str, str] = {name: spec.flag for name, spec in _UI_OPTIONS if spec.flag}
NAMES: dict[str, str] = {flag: name for name, flag in FLAGS.items()}


def flag_of(name: str) -> str:
    return FLAGS.get(name) or "--" + name.replace("_", "-")


def name_of(flag: str) -> str:
    """An option's parameter name, as click makes it from a flag: dashes off, inner ones as _, lower case (-B: b)."""
    return NAMES.get(flag) or flag.lstrip("-").replace("-", "_").lower()


# Taken by downloader serve only: `downloader dl` has no flag for them, so the command shown leaves them out
API_ONLY: set[str] = {name for name, spec in _UI_OPTIONS if spec.api_only}
# Taken by Downloader 6.0 and later only: an older serve ignores them without a word, so their help says so
SINCE_6: set[str] = {name for name, spec in _UI_OPTIONS if spec.since_6}
EXCLUDED_DL_OPTIONS: dict[str, str] = dict(UI_EXCLUDED_DL_OPTIONS)
EXPLICIT_EMPTY_OPTIONS: frozenset[str] = frozenset(EMPTY_IS_A_VALUE | PRIORITY_CONFIG.keys())
EXPLICIT_EMPTY_FLAGS: frozenset[str] = frozenset(flag_of(n) for n in EXPLICIT_EMPTY_OPTIONS)
EXPLICIT_EMPTY_LIST_FLAGS: frozenset[str] = frozenset(flag_of(n) for n in PRIORITY_CONFIG)
EXPLICIT_EMPTY: Mapping[str, bool] = MappingProxyType({"clear": True})


def is_explicit_empty(value: object) -> bool:
    """Whether a saved option value explicitly clears an inherited priority list or subtitle template."""
    return isinstance(value, Mapping) and len(value) == 1 and value.get("clear") is True


def drop_legacy_explicit_empty_blanks(opts: Mapping[str, object] | None) -> dict[str, object]:
    """Treat legacy blank strings on explicit-empty flags as omitted so they inherit lower web layers."""
    return {
        k: v
        for k, v in (opts or {}).items()
        if not (k in EXPLICIT_EMPTY_FLAGS and isinstance(v, str) and not v.strip())
    }


def explicit_empty_value(kind: str) -> list[str] | str:
    """The Downloader API value for an explicit clear: ``[]`` for lists, ``""`` for text."""
    return [] if kind in ("list", "int_list") else ""


def dl_specs() -> list[dict]:
    return [
        {
            "flag": flag_of(n),
            "short": "",
            "help": f"{h} Downloader 6.0 or later." if n in SINCE_6 else h,
            "is_flag": k == "flag",
            "choices": c,
            "kind": k,
            "explicit_empty": n in EXPLICIT_EMPTY_OPTIONS,
        }
        for n, k, h, c in DL_OPTIONS
    ]


def service_specs(service: dict) -> list[dict]:
    """A service's own options, from the cli_params /api/services gives."""
    specs = []
    for p in service.get("cli_params") or []:
        if p.get("kind") != "option" or not p.get("name"):
            continue
        kind = "flag" if p.get("is_flag") else SERVICE_TYPES.get(p.get("type"), "text")
        if p.get("multiple"):
            kind = "list"
        opts = p.get("opts") or [flag_of(p["name"])]
        specs.append(
            {
                "flag": max(opts, key=len),
                "short": min(opts, key=len),
                "help": p.get("help") or "",
                "is_flag": kind == "flag",
                "choices": [str(c) for c in p.get("choices") or []],
                "kind": kind,
                "name": p["name"],
            }
        )
    return specs


def convert(value, kind: str):
    """A value as typed in the page (text, or true for a flag) into what the API expects."""
    if kind == "flag":
        if isinstance(value, str):
            return value.strip().lower() not in ("false", "0", "no", "off", "")
        return bool(value)
    if kind in ("list", "int_list") and isinstance(value, list):
        items = [part.strip() for v in value for part in str(v).split(",") if part.strip()]
        return [int(v.rstrip("pP")) for v in items] if kind == "int_list" else items
    text = str(value).strip()
    if kind == "int":
        return int(text)
    if kind == "number":
        return float(text)
    if kind in ("list", "int_list"):
        items = [v.strip() for v in text.split(",") if v.strip()]
        return [int(v.rstrip("pP")) for v in items] if kind == "int_list" else items
    return text


def from_dl_config(dl: dict, service: str) -> dict:
    """The `dl:` section of downstream.yaml as `downloader dl` applies it on the command line
    (its values, then those under the service's tag), which serve's API does not: typed as
    the API wants them. Keys the API does not take (e.g. `best`) are left out."""
    kinds = {name: kind for name, kind, _, _ in DL_OPTIONS}
    merged = {
        **{k: v for k, v in dl.items() if not isinstance(v, dict)},
        **(dl.get(service) or {}),
    }
    params = {}
    for name, value in merged.items():
        if name not in kinds or value is None:
            continue
        keep_empty_str = name in EMPTY_IS_A_VALUE or name in PRIORITY_CONFIG
        keep_empty_list = name in PRIORITY_CONFIG
        if (value == "" and not keep_empty_str) or (value == [] and not keep_empty_list):
            continue
        kind = kinds[name]
        try:
            params[name] = convert(value, kind) if not isinstance(value, bool) or kind == "flag" else value
        except ValueError:
            continue  # a value the command line would reject too: not ours to fix
    return params


def to_params(options: dict, specs: list[dict]) -> dict:
    """{--flag: value} to {name: typed value}; blank strings and false flags are left out, while an explicit clear
    sentinel on an explicit_empty option produces ``[]`` (lists) or ``""`` (text)."""
    by_flag = {s["flag"]: s for s in specs} | {s["short"]: s for s in specs if s.get("short")}  # -B: its spec's name
    params = {}
    for flag, value in options.items():
        if value in (None, False, ""):
            continue
        spec = by_flag.get(flag) or {"kind": "flag" if value is True else "text"}
        if spec.get("explicit_empty") and isinstance(value, str) and not value.strip():
            continue
        if is_explicit_empty(value):
            if not spec.get("explicit_empty"):
                raise ValueError(f"{flag} cannot be cleared explicitly")
            params[spec.get("name") or name_of(flag)] = explicit_empty_value(spec["kind"])
            continue
        try:
            converted = convert(value, spec["kind"])
        except ValueError:
            raise ValueError(f"{flag} needs a number, not {value!r}") from None
        if spec["kind"] == "flag" and converted is False:
            continue
        params[spec.get("name") or name_of(flag)] = converted
    return params


HIDDEN = CREDENTIALS


def command_line(request: dict) -> str:
    """A download as `downloader dl` runs it by hand: dl's options, the service and its own, the title, the
    episode. A proxy's credentials are masked: the line is shown, and copied from the page."""
    dl_names = {name for name, *_ in DL_OPTIONS}

    def args(name: str, value) -> list[str]:
        if name in API_ONLY:  # serve takes it, `downloader dl` has no such flag: left out of the line
            return []
        if isinstance(value, bool):
            return [flag_of(name)] if value else []
        value = ",".join(map(str, value)) if isinstance(value, list) else str(value)
        return [flag_of(name), display_argument(value)]

    own = [a for k, v in (request.get("service_params") or {}).items() for a in args(k, v)]
    return shlex.join(
        [
            "downloader",
            "dl",
            *[a for k, v in request.items() if k in dl_names for a in args(k, v)],
            request["service"],
            *own,
            display_argument(str(request["title_id"])),
            *[arg for selector in request.get("wanted") or [] for arg in ("-w", selector)],
        ]
    )

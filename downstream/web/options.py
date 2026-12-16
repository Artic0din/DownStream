"""Downloader options, derived from ``downstream.downloader.core.dl_options`` plus web request-envelope options.

The page and config.yaml name an option by its long flag (--a-lang), as on the command line;
Engine / REST API takes it by name (a_lang) and typed (["fr"]). Downloadable ``dl`` options
come straight from ``downstream.downloader.core.dl_options.DL_OPTIONS`` so the web UI cannot
drift out of sync with the core API table. A Service's own options come from its ``cli_params``.
"""

from collections.abc import Collection, Mapping, Sequence
import shlex
from types import MappingProxyType
from urllib.parse import urlparse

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


_PROXY_FLAG_PAIRS: tuple[tuple[str, str], ...] = (
    ("--proxy", "--no-proxy"),
    ("--proxy-download", "--no-proxy-download"),
)
_PROXY_PARAM_PAIRS: tuple[tuple[str, str], ...] = (
    ("proxy", "no_proxy"),
    ("proxy_download", "no_proxy_download"),
)


def is_unusable_yaml_proxy(value: object) -> bool:
    """A redacted (``http://***@host``), disabled, or malformed YAML proxy cannot be sent as a literal proxy."""
    if value is None or isinstance(value, bool):
        return True
    text = str(value).strip()
    if not text or text == "***":
        return True
    try:
        parsed = urlparse(text)
        if parsed.username == "***":
            return True
        if "://" in text:
            _ = parsed.port
            if not parsed.hostname:
                return True
        return False
    except ValueError:
        return True


def _has_text_value(value: object) -> bool:
    return bool(value.strip()) if isinstance(value, str) else bool(value)


def _is_enabled_flag(value: object) -> bool:
    return bool(convert(value, "flag")) if value not in (None, False, "") else False


def item_option_layers(item: Mapping[str, object] | None) -> tuple[Mapping[str, object], ...]:
    """Return preserved ordered flag layers when ``item['options']`` matches its merged snapshot."""
    if not isinstance(item, Mapping):
        return ()
    raw_layers = item.get("_option_layers")
    if isinstance(raw_layers, tuple) and item.get("options") == item.get("_option_layers_merged"):
        return tuple(layer for layer in raw_layers if isinstance(layer, Mapping) and layer)
    raw = item.get("options")
    return (raw,) if isinstance(raw, Mapping) and raw else ()


def config_flag_layers(
    config: Mapping[str, object] | None,
    service: str,
    item: Mapping[str, object] | None = None,
) -> tuple[Mapping[str, object] | None, ...]:
    """Ordered web flag layers for ``service`` and ``item``: defaults, service_defaults, then item layers."""
    defaults = config.get("defaults") if isinstance(config, Mapping) else None
    raw_service_defaults = config.get("service_defaults") if isinstance(config, Mapping) else None
    service_entry = raw_service_defaults.get(service) if isinstance(raw_service_defaults, Mapping) and service else None
    service_opts = service_entry.get("options") if isinstance(service_entry, Mapping) else None
    return (
        defaults if isinstance(defaults, Mapping) else None,
        service_opts if isinstance(service_opts, Mapping) else None,
        *item_option_layers(item),
    )


def config_service_options(
    config: Mapping[str, object] | None,
    service: str,
    item: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Merged service-specific options for ``service`` and ``item`` (item overrides service_defaults)."""
    raw_service_defaults = config.get("service_defaults") if isinstance(config, Mapping) else None
    service_entry = raw_service_defaults.get(service) if isinstance(raw_service_defaults, Mapping) and service else None
    svc_opts = service_entry.get("service_options") if isinstance(service_entry, Mapping) else None
    item_opts = item.get("service_options") if isinstance(item, Mapping) else None
    return {
        **(dict(svc_opts) if isinstance(svc_opts, Mapping) else {}),
        **(dict(item_opts) if isinstance(item_opts, Mapping) else {}),
    }


def merge_flag_layers(
    *layers: Mapping[str, object] | None,
    clear_opposite_proxy: bool = False,
) -> dict[str, object]:
    """Merge web ``{--flag: value}`` layers lowest-to-highest, dropping legacy blanks on explicit-empty options."""
    merged: dict[str, object] = {}
    winners: dict[str, str | None] = {val_flag: None for val_flag, _ in _PROXY_FLAG_PAIRS}
    for layer in layers:
        if not isinstance(layer, Mapping):
            continue
        cleaned = drop_legacy_explicit_empty_blanks(layer)
        for val_flag, off_flag in _PROXY_FLAG_PAIRS:
            has_val = _has_text_value(cleaned.get(val_flag))
            has_off = _is_enabled_flag(cleaned.get(off_flag))
            if has_off:
                winners[val_flag] = "off"
            elif has_val:
                winners[val_flag] = "value"
        merged.update(cleaned)
    if clear_opposite_proxy:
        for val_flag, off_flag in _PROXY_FLAG_PAIRS:
            if _has_text_value(merged.get(val_flag)) and _is_enabled_flag(merged.get(off_flag)):
                if winners[val_flag] == "value":
                    merged.pop(off_flag, None)
                else:
                    merged.pop(val_flag, None)
    return merged


def resolve_dl_params(
    dl_config: Mapping[str, object] | None,
    service: str,
    flag_layers: Sequence[Mapping[str, object] | None],
    *,
    allowed: Collection[str] | None = None,
    yaml_allowed: Collection[str] | None = None,
    drop_yaml_keys: Collection[str] = (),
    specs: list[dict] | None = None,
    preserve_false_yaml_flags: bool = True,
) -> dict[str, object]:
    """Resolve YAML ``dl:`` defaults and ordered web flag layers into typed Engine parameters."""
    active_specs = dl_specs() if specs is None else specs
    kinds = {name: kind for name, kind, _, _ in DL_OPTIONS}
    by_flag = {s["flag"]: s.get("name") or name_of(s["flag"]) for s in active_specs} | {
        s["short"]: s.get("name") or name_of(s["flag"]) for s in active_specs if s.get("short")
    }
    yaml_keys = set(yaml_allowed) if yaml_allowed is not None else (set(allowed) if allowed is not None else None)
    web_keys = set(allowed) if allowed is not None else None
    drop_yaml = set(drop_yaml_keys)

    params: dict[str, object] = {}
    proxy_winners: dict[str, str | None] = {val_key: None for val_key, _ in _PROXY_PARAM_PAIRS}

    def apply_proxy_winners(layer_off: dict[str, bool], layer_val: dict[str, bool]) -> None:
        for val_key in proxy_winners:
            if layer_off[val_key]:
                proxy_winners[val_key] = "off"
            elif layer_val[val_key]:
                proxy_winners[val_key] = "value"

    if isinstance(dl_config, Mapping):
        yaml_global_raw = {k: v for k, v in dl_config.items() if not isinstance(v, Mapping)}
        raw_service = dl_config.get(service)
        yaml_service_raw = dict(raw_service) if isinstance(raw_service, Mapping) else {}
        for raw in (yaml_global_raw, yaml_service_raw):
            converted = {
                k: v
                for k, v in from_dl_config(raw, "").items()
                if (yaml_keys is None or k in yaml_keys) and k not in drop_yaml
            }
            for k, v in raw.items():
                if (
                    k in kinds
                    and (yaml_keys is None or k in yaml_keys)
                    and k not in drop_yaml
                    and (k not in converted or (kinds[k] != "flag" and converted[k] is False))
                    and v in (None, False, "")
                ):
                    params.pop(k, None)
            layer_off = {val_key: bool(converted.get(off_key)) for val_key, off_key in _PROXY_PARAM_PAIRS}
            layer_val = {val_key: False for val_key, _ in _PROXY_PARAM_PAIRS}
            for k, v in converted.items():
                if k in layer_off:
                    if is_unusable_yaml_proxy(v):
                        params.pop(k, None)
                        continue
                    if layer_off[k]:
                        continue
                    layer_val[k] = True
                elif kinds.get(k) == "flag" and not v and not preserve_false_yaml_flags:
                    params.pop(k, None)
                    continue
                params[k] = v
            apply_proxy_winners(layer_off, layer_val)

    for layer in flag_layers:
        if not isinstance(layer, Mapping):
            continue
        cleaned = drop_legacy_explicit_empty_blanks(layer)
        layer_by_name: dict[str, tuple[str, object]] = {}
        for flag, value in cleaned.items():
            name = by_flag.get(flag) or name_of(flag)
            if web_keys is not None and name not in web_keys:
                continue
            layer_by_name[name] = (flag, value)
        layer_flags: dict[str, object] = {}
        for name, (flag, value) in layer_by_name.items():
            if value in (None, False, ""):
                params.pop(name, None)
            else:
                layer_flags[flag] = value
        converted = to_params(layer_flags, active_specs)
        for name in layer_by_name:
            if name not in converted:
                params.pop(name, None)
        layer_off = {val_key: bool(converted.get(off_key)) for val_key, off_key in _PROXY_PARAM_PAIRS}
        layer_val = {val_key: False for val_key, _ in _PROXY_PARAM_PAIRS}
        for k, v in converted.items():
            if k in layer_off and layer_off[k]:
                continue
            params[k] = v
            if k in layer_val and v:
                layer_val[k] = True
        apply_proxy_winners(layer_off, layer_val)

    for val_key, off_key in _PROXY_PARAM_PAIRS:
        if params.get(off_key) and val_key in params:
            if proxy_winners[val_key] == "value":
                params.pop(off_key, None)
            else:
                params.pop(val_key, None)

    return params


def explicit_empty_value(kind: str) -> list[str] | str:
    """The Downloader API value for an explicit clear: ``[]`` for lists, ``""`` for text."""
    return [] if kind in ("list", "int_list") else ""


def _build_dl_specs() -> list[dict]:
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


_DL_SPECS = _build_dl_specs()


def dl_specs() -> list[dict]:
    return [{**spec, "choices": spec["choices"].copy()} for spec in _DL_SPECS]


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
    if kind in ("list", "int_list") and isinstance(value, (list, tuple)):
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

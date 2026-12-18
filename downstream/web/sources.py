"""Multi-service series sources, service priority, and quality-first ranking."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from . import options, quality


@dataclass(frozen=True)
class DisplayService:
    tag: str
    name: str
    adapter: str
    catalog: str


DEFAULT_CATALOGS = {"ATVP": "subscription"}
CATALOG_DISPLAY_SERVICES = {
    ("ATVP", "itunes"): DisplayService(tag="ITUNES", name="iTunes", adapter="ATVP", catalog="itunes"),
}
DISPLAY_SERVICE_NAMES = {ds.tag: ds.name for ds in CATALOG_DISPLAY_SERVICES.values()}


def search_result_catalog(service: str, result: Mapping[str, Any]) -> str:
    catalog = result.get("catalog")
    if isinstance(catalog, str) and catalog.strip():
        return catalog.strip().lower()
    # Older workers only identify purchases in the label.
    if service == "ATVP" and re.search(r"\bpurchas(?:e|ed)\b", str(result.get("label") or ""), re.I):
        return "itunes"
    return ""


def display_service_for(service: str, result: Mapping[str, Any]) -> DisplayService | None:
    return CATALOG_DISPLAY_SERVICES.get((service, search_result_catalog(service, result)))


def display_services_for_adapter(adapter: str) -> tuple[DisplayService, ...]:
    return tuple(ds for ds in CATALOG_DISPLAY_SERVICES.values() if ds.adapter == adapter)


def offer_catalog(service: str, display: DisplayService | None) -> str:
    return display.catalog if display else DEFAULT_CATALOGS.get(service, "")


def catalog_service_options(service: str, catalog: str | None) -> dict[str, str]:
    if catalog is None:
        return {}
    if not isinstance(catalog, str) or (
        catalog != DEFAULT_CATALOGS.get(service) and (service, catalog) not in CATALOG_DISPLAY_SERVICES
    ):
        raise ValueError("Invalid catalog for this service")
    return {"--catalog": catalog}


def partition_search_results(
    service: str, results: Sequence[Mapping[str, Any]]
) -> list[tuple[DisplayService | None, list[dict[str, Any]]]]:
    buckets: dict[DisplayService | None, list[dict[str, Any]]] = {}
    for result in results:
        if isinstance(result, Mapping):
            buckets.setdefault(display_service_for(service, result), []).append(dict(result))
    return [(ds, buckets[ds]) for ds in (None, *display_services_for_adapter(service)) if ds in buckets]


SERVICE_TAG_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

SOURCE_NUMBERING_KEYS: tuple[str, ...] = (
    "season_map",
    "season_offset",
    "season_offset_from",
    "episode_offset",
    "episode_map",
)

SOURCE_OWN_KEYS: tuple[str, ...] = (
    "service",
    "title",
    "service_options",
    "options",
    *SOURCE_NUMBERING_KEYS,
    "season_pages",
    "programmes",
    "programme_map",
    "fallback_profiles",
    "ladder",
)

SHARED_SERIES_KEYS: tuple[str, ...] = (
    "file_name",
    "since",
    "release_time",
    "release_zone",
    "release_day",
    "release_gap",
    "broadcast",
    "audio_accept",
    "audio_prefer",
    "subs_accept",
    "season_ladders",
    "ladder",
    "skip_upgrades",
    "download_only",
    "notify",
    "spoiler_free",
    "parts",
    "join_parts",
    "episode_name",
    "sonarrs",
    "main_off",
    "sonarr_order",
    "service_priority",
    "upgrade_by_service_priority",
)

_SOURCE_EXCLUDED_SHARED_KEYS: frozenset[str] = (frozenset(SOURCE_OWN_KEYS) - {"ladder"}) | {
    "sources",
    "fallback",
    "_option_layers",
    "_option_layers_merged",
}
_FALLBACK_EXCLUDED_KEYS: frozenset[str] = frozenset(
    (
        "service",
        "title",
        "service_options",
        "fallback",
        "sources",
        "_option_layers",
        "_option_layers_merged",
        *SOURCE_NUMBERING_KEYS,
    )
)


def _thaw(value: Any) -> Any:
    """Recursively convert read-only mappings/tuples into fresh mutable dicts/lists."""
    if isinstance(value, Mapping):
        return {k: _thaw(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(v) for v in value]
    return value


def _option_layers_of(mapping: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    raw_layers = mapping.get("_option_layers")
    if isinstance(raw_layers, tuple) and mapping.get("options") == mapping.get("_option_layers_merged"):
        return tuple(_thaw(layer) for layer in raw_layers if isinstance(layer, Mapping) and layer)
    raw_opts = mapping.get("options")
    return (_thaw(raw_opts),) if isinstance(raw_opts, Mapping) and raw_opts else ()


def _option_fields_for(layers: tuple[dict[str, Any], ...]) -> dict[str, Any]:
    merged = options.merge_flag_layers(*layers, clear_opposite_proxy=True)
    fields: dict[str, Any] = {"options": merged}
    if len(layers) > 1 or (len(layers) == 1 and layers[0] != merged):
        fields["_option_layers"] = tuple(_thaw(layer) for layer in layers)
        fields["_option_layers_merged"] = _thaw(merged)
    return fields


def _clean_pair(entry: Mapping[str, Any], *, allow_programmes: bool = False) -> tuple[str, str] | None:
    raw_service = entry.get("service")
    raw_title = entry.get("title")
    if not isinstance(raw_service, str):
        return None
    if allow_programmes and entry.get("programmes") is True and raw_service.strip() and not raw_title:
        # Each episode resolves its own programme ID before the account check.
        return raw_service.strip(), ""
    if raw_title is None or isinstance(raw_title, (bool, Mapping, list, tuple)):
        return None
    service = raw_service.strip()
    title = str(raw_title).strip()
    if not service or not title:
        return None
    return service, title


def normalize_priority_list(raw: object) -> list[str]:
    """Return a deduplicated list of stripped non-empty service tags preserving order."""
    if raw is None or isinstance(raw, (bool, bytes, bytearray, Mapping)):
        return []
    items: Iterable[object]
    if isinstance(raw, str):
        items = re.split(r"[,\s]+", raw)
    elif isinstance(raw, Iterable):
        items = raw
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            continue
        tag = item.strip()
        if tag and tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def effective_service_priority(
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
) -> list[str]:
    """An explicit empty order means equal priority. Only an omitted order inherits settings."""
    if isinstance(show, Mapping) and show.get("service_priority") is not None:
        return normalize_priority_list(show["service_priority"])
    if isinstance(config, Mapping):
        settings = config.get("settings")
        if isinstance(settings, Mapping):
            global_prio = normalize_priority_list(settings.get("service_priority"))
            if global_prio:
                return global_prio
    return []


def priority_rank(
    service: str,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    *,
    fallback_order: Sequence[str] = (),
) -> int:
    """Rank of ``service``: 0-based index in effective priority, else fallback_order, else last."""
    svc = service.strip() if isinstance(service, str) else ""
    eff = effective_service_priority(show, config)
    if svc in eff:
        return eff.index(svc)
    fb = normalize_priority_list(fallback_order)
    if svc in fb:
        return len(eff) + fb.index(svc)
    return len(eff) + len(fb)


def managed(show: Mapping[str, Any] | None) -> bool:
    """Legacy links imply intent until the user explicitly changes it."""
    return bool(show and show.get("managed", show.get("sources") or show.get("service")))


def listing_key(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    service = str(entry.get("service") or "").strip()
    catalog = entry.get("catalog") or (entry.get("service_options") or {}).get("--catalog")
    if not catalog and entry.get("display_service") == "ITUNES":
        catalog = "itunes"
    locator = entry.get("url") if "url" in entry else entry.get("title")
    return service, str(catalog or DEFAULT_CATALOGS.get(service, "")), str(locator or "").strip()


def listing_id(entry: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(listing_key(entry)).encode()).hexdigest()


Access = Literal["eligible", "needs_confirmation", "payment_required", "denied"]


def episode_access(items: Iterable[Mapping[str, Any]]) -> Access:
    """Combine evidence for one episode. Only a grant on the paid offer itself proves ownership."""
    granted = payment = False
    for item in items:
        for row in (item, item.get("title")):
            if not isinstance(row, Mapping) or not isinstance(data := row.get("availability"), Mapping):
                continue
            access = data.get("access")
            if access == "denied":
                return "denied"
            if access == "granted":
                granted = True
            elif data.get("paid") is True:
                payment = True
            elif access is None and data.get("paid") is False:
                granted = True
    if payment:
        return "payment_required"
    return "eligible" if granted else "needs_confirmation"


def checked_episode_access(listed: Sequence[Mapping[str, Any]], parts: Sequence[Mapping[str, Any]]) -> Access:
    """An exact playback grant can resolve an unknown listing, but cannot cover another part."""
    combined = episode_access([*listed, *parts])
    if combined != "eligible":
        return combined
    if not parts or (listed and len(listed) != len(parts)):
        return "needs_confirmation"
    by_part = {item.get("part"): item for item in listed}
    if len(by_part) != len(listed):
        return "needs_confirmation"
    for part in parts:
        title = part.get("title") or {}
        if not isinstance(title, Mapping):
            return "needs_confirmation"
        item = by_part.pop(title.get("part"), None)
        if listed and item is None:
            return "needs_confirmation"
        if item and item.get("id") and title.get("id") != item["id"]:
            return "needs_confirmation"
        if episode_access([part]) == "eligible":
            if not item and not title.get("id") and not ("season" in title and "number" in title):
                return "needs_confirmation"
            if item and any(title.get(key) != item.get(key) for key in ("season", "number")):
                return "needs_confirmation"
        elif not item or episode_access([item]) != "eligible" or title.get("availability") or part.get("availability"):
            return "needs_confirmation"
    return "eligible"


def selection_show(show: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> dict:
    """Join discoveries to the user's corrections for this request only. Never save the result."""
    saved = show.get("sources") or [show, show.get("fallback")]
    entries = {}
    for src in saved:
        if not isinstance(src, Mapping) or not _clean_pair(src, allow_programmes=True):
            continue
        own = {k: _thaw(src[k]) for k in SOURCE_OWN_KEYS if k in src}
        if src is show:
            # The legacy primary shares these with every listing.
            own.pop("options", None)
            own.pop("ladder", None)
        key = listing_key(src)
        if key[0] in DEFAULT_CATALOGS:
            own["service_options"] = {**(own.get("service_options") or {}), **catalog_service_options(*key[:2])}
        entries[key] = {**own, "_saved": True}
    for row in rows:
        tag, catalog, url = key = listing_key(row)
        if not tag or not url or url.startswith("-") or row.get("status") not in ("found", "empty"):
            continue
        if row.get("match") != "confident" or row.get("configured") or key in entries:
            continue
        entries[key] = {
            "service": tag,
            "title": url,
            "service_options": catalog_service_options(tag, catalog) if catalog else {},
        }
    excluded = set(show.get("excluded_services") or ())
    items = [item for key, item in entries.items() if key[0] not in excluded]
    shared = {k: _thaw(v) for k, v in show.items() if k not in _SOURCE_EXCLUDED_SHARED_KEYS or k == "options"}
    return {**shared, "_selection": True, "sources": items}


def series_sources(show: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Materialize every configured source of ``show`` as a single-source show-compatible dict.

    Supports both multi-service ``sources`` lists and legacy ``service``/``title`` (+ optional
    ``fallback``) configs. Deduplicates by service, catalog and listing preserving order.
    """
    if not isinstance(show, Mapping):
        return []

    raw_sources = show.get("sources")
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    base_layers = _option_layers_of(show)

    if isinstance(raw_sources, (list, tuple)) and raw_sources:
        shared = {k: _thaw(v) for k, v in show.items() if k not in _SOURCE_EXCLUDED_SHARED_KEYS}
        for entry in raw_sources:
            if not isinstance(entry, Mapping):
                continue
            pair = _clean_pair(entry, allow_programmes=bool(show.get("_selection")))
            if pair is None or listing_key(entry) in seen:
                continue
            seen.add(listing_key(entry))
            service, title = pair
            entry_layers = _option_layers_of(entry)
            entry_svc_options = (
                _thaw(entry.get("service_options")) if isinstance(entry.get("service_options"), Mapping) else {}
            )
            materialized: dict[str, Any] = {
                **_thaw(shared),
                "service": service,
                "title": title,
                **_option_fields_for((*base_layers, *entry_layers)),
                "service_options": entry_svc_options,
            }
            if entry.get("_saved"):
                materialized["_saved"] = True
            for key in SOURCE_NUMBERING_KEYS:
                if entry.get(key):
                    materialized[key] = _thaw(entry[key])
            if entry.get("season_pages"):
                materialized["season_pages"] = _thaw(entry["season_pages"])
            if entry.get("programmes") is True:
                materialized["programmes"] = True
            if entry.get("programme_map"):
                materialized["programme_map"] = _thaw(entry["programme_map"])
            if entry.get("fallback_profiles"):
                materialized["fallback_profiles"] = str(entry["fallback_profiles"])
            if entry.get("ladder"):
                materialized["ladder"] = str(entry["ladder"])
                if show.get("season_ladders"):
                    materialized["_source_priority"] = str(entry["ladder"])
            for bypass_key in (
                "_bypass_track_defaults",
                "_bypass_generate_dv",
                "_bypass_audio_accept",
                "_bypass_subs_accept",
            ):
                if bypass_key in entry:
                    materialized[bypass_key] = bool(entry[bypass_key])
            if "_before_manual" in entry:
                materialized["_before_manual"] = entry["_before_manual"] or show.get("ladder", "")
            out.append(materialized)
        return out

    primary_pair = _clean_pair(show)
    if primary_pair is not None:
        seen.add(listing_key(show))
        service, title = primary_pair
        primary = {
            k: _thaw(v)
            for k, v in show.items()
            if k not in ("sources", "fallback", "_option_layers", "_option_layers_merged")
        }
        primary["service"] = service
        primary["title"] = title
        primary.update(_option_fields_for(base_layers))
        primary["service_options"] = (
            _thaw(show.get("service_options")) if isinstance(show.get("service_options"), Mapping) else {}
        )
        out.append(primary)

    alt = show.get("fallback")
    if isinstance(alt, Mapping):
        alt_pair = _clean_pair(alt)
        if alt_pair is not None and listing_key(alt) not in seen:
            seen.add(listing_key(alt))
            alt_service, alt_title = alt_pair
            own = {k: _thaw(v) for k, v in show.items() if k not in _FALLBACK_EXCLUDED_KEYS}
            fallback_dict: dict[str, Any] = {
                **own,
                "service": alt_service,
                "title": alt_title,
                **_option_fields_for(base_layers),
                "service_options": (
                    _thaw(alt.get("service_options")) if isinstance(alt.get("service_options"), Mapping) else {}
                ),
                **{k: _thaw(alt[k]) for k in SOURCE_NUMBERING_KEYS if alt.get(k)},
            }
            out.append(fallback_dict)

    return out


def ordered_sources(
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Return materialized sources sorted by effective service priority, preserving ties."""
    items = series_sources(show)
    return sorted(items, key=lambda item: priority_rank(item["service"], show, config))


def materialize_single_source(show: Mapping[str, Any] | None) -> dict[str, Any]:
    """Materialize a 1-entry ``sources`` list into a single-source show dict; otherwise return a copy."""
    if not isinstance(show, Mapping):
        return {}
    raw_sources = show.get("sources")
    if isinstance(raw_sources, (list, tuple)) and raw_sources:
        items = series_sources(show)
        if len(items) == 1:
            return items[0]
    return dict(show)


def source_key(
    service: str,
    title: object,
    *,
    unique_services: Iterable[str] | None = None,
    catalog: str = "",
) -> str:
    """Stable storage key for a per-source cache entry.

    Uses bare ``service`` when ``service`` is unique among the series' attached sources; otherwise
    uses ``f"{service}:{title}"`` (safe because ``SERVICE_TAG_RE`` excludes ``:``) so two distinct
    title URLs on the same service never overwrite each other.
    """
    svc = service.strip() if isinstance(service, str) else ""
    ttl = str(title or "").strip()
    if catalog and catalog != DEFAULT_CATALOGS.get(svc):
        return f"{svc}:{catalog}:{ttl}"
    if unique_services is not None and svc in unique_services:
        return svc
    return f"{svc}:{ttl}" if ttl else svc


def unique_service_tags(items: Sequence[Mapping[str, Any]]) -> frozenset[str]:
    """Service tags that appear exactly once in ``items``."""
    counts: dict[str, int] = {}
    for item in items:
        svc = str(item.get("service") or "").strip()
        if svc:
            counts[svc] = counts.get(svc, 0) + 1
    return frozenset(svc for svc, count in counts.items() if count == 1)


def lookup_source_entry(
    per_source: Mapping[str, Any] | None,
    service: str,
    title: object,
    *,
    unique_services: Iterable[str] | None = None,
    catalog: str = "",
) -> Mapping[str, Any] | None:
    """Look up a per-source cache entry by composite ``(service, title)`` key with bare-tag fallback."""
    if not isinstance(per_source, Mapping):
        return None
    svc = service.strip() if isinstance(service, str) else ""
    ttl = str(title or "").strip()
    if not svc:
        return None
    if catalog and catalog != DEFAULT_CATALOGS.get(svc):
        exact = per_source.get(source_key(svc, ttl, catalog=catalog))
        return exact if isinstance(exact, Mapping) else None
    composite = per_source.get(source_key(svc, ttl))
    if isinstance(composite, Mapping):
        return composite
    bare = per_source.get(svc)
    if isinstance(bare, Mapping):
        if unique_services is None or svc in unique_services:
            return bare
        entry_title = str(bare.get("title") or "").strip()
        if not ttl or not entry_title or entry_title == ttl:
            return bare
    return None


def canonical_upgrade_targets(raw: object) -> list[list[str]] | None:
    """Return a canonically sorted list of ``[service, title, episode_code]`` upgrade targets, or None if invalid."""
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    normalized: list[list[str]] = []
    for entry in raw:
        if not isinstance(entry, (list, tuple)) or len(entry) != 3:
            return None
        normalized.append([str(entry[0]), str(entry[1]), str(entry[2])])
    return sorted(normalized)


def upgrade_by_service_priority_enabled(
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
) -> bool:
    """Whether same-step service-priority upgrades are enabled for this series."""
    if isinstance(show, Mapping):
        own = show.get("upgrade_by_service_priority")
        if isinstance(own, bool):
            return own
    if isinstance(config, Mapping):
        settings = config.get("settings")
        if isinstance(settings, Mapping):
            val = settings.get("upgrade_by_service_priority")
            if isinstance(val, bool):
                return val
            if val is not None:
                return bool(val)
    return True


def candidate_rank_key(
    service: str,
    *,
    ladder_step: int | None,
    ladder: Mapping[str, Any] | None,
    track: Mapping[str, Any] | None,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    fallback_order: Sequence[str] = (),
) -> tuple[int | str, ...]:
    """Quality-first, then service-priority sort key (smaller tuple is better).

    ``ladder_step`` is 1-indexed (``1..len(steps)``), or ``None`` when no step matched.
    """
    prio = priority_rank(service, show, config, fallback_order=fallback_order)
    return quality.candidate_rank_key(
        ladder_step=ladder_step,
        ladder=ladder,
        track=track,
        priority=prio,
    )


def rank_candidates(
    candidates: Sequence[Mapping[str, Any]],
    *,
    ladder: Mapping[str, Any] | None,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    fallback_order: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Return copies of ``candidates`` ordered best-first by quality, then service priority."""
    scored = any(c.get("decision") for c in candidates)
    # Stable ordering breaks only exact quality/priority ties. Config order is not a preference.
    candidates = sorted(candidates, key=lambda c: (c["service"], not (c.get("show") or {}).get("_saved")))
    ranked = quality.rank_candidates(
        candidates,
        ladder=ladder,
        priority_fn=lambda svc: priority_rank(svc, show, config),
    )
    if scored:
        from .profiles import rank

        ranked.sort(key=lambda c: rank(c.get("decision")))
    return ranked


def should_upgrade_candidate(
    *,
    current_step: int | None,
    current_service: str | None,
    candidate_step: int | None,
    candidate_service: str,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    fallback_order: Sequence[str] = (),
) -> tuple[bool, str]:
    """Decide whether a candidate should replace an existing file.

    ``current_step`` and ``candidate_step`` are 1-indexed (``1`` is the best ladder step; ``None``
    represents a file or candidate matching no step).
    """
    cur_svc = current_service.strip() if isinstance(current_service, str) else ""
    cand_svc = candidate_service.strip() if isinstance(candidate_service, str) else ""
    cur_prio = priority_rank(cur_svc, show, config) if cur_svc else None
    cand_prio = priority_rank(cand_svc, show, config) if cand_svc else None
    return quality.should_upgrade_candidate(
        current_step=current_step,
        candidate_step=candidate_step,
        current_priority=cur_prio,
        candidate_priority=cand_prio,
        allow_service_priority_upgrade=upgrade_by_service_priority_enabled(show, config),
    )

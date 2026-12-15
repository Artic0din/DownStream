"""Multi-service series sources, service priority, and quality-first ranking."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from . import options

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

HDR_RANK: dict[str, int] = {
    "HYBRID": 5,
    "DV": 4,
    "HDR10P": 3,
    "HDR10": 2,
    "HLG": 1,
    "SDR": 0,
    "": 0,
}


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


def _clean_pair(entry: Mapping[str, Any]) -> tuple[str, str] | None:
    raw_service = entry.get("service")
    raw_title = entry.get("title")
    if not isinstance(raw_service, str):
        return None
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
    """Per-series service_priority if non-empty, else global settings.service_priority, else []."""
    if isinstance(show, Mapping):
        own = normalize_priority_list(show.get("service_priority"))
        if own:
            return own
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


def series_sources(show: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Materialize every configured source of ``show`` as a single-source show-compatible dict.

    Supports both multi-service ``sources`` lists and legacy ``service``/``title`` (+ optional
    ``fallback``) configs. Deduplicates by ``(service, str(title))`` preserving order.
    """
    if not isinstance(show, Mapping):
        return []

    raw_sources = show.get("sources")
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    base_layers = _option_layers_of(show)

    if isinstance(raw_sources, (list, tuple)) and raw_sources:
        shared = {k: _thaw(v) for k, v in show.items() if k not in _SOURCE_EXCLUDED_SHARED_KEYS}
        for entry in raw_sources:
            if not isinstance(entry, Mapping):
                continue
            pair = _clean_pair(entry)
            if pair is None or pair in seen:
                continue
            seen.add(pair)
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
            for bypass_key in (
                "_bypass_track_defaults",
                "_bypass_generate_dv",
                "_bypass_audio_accept",
                "_bypass_subs_accept",
            ):
                if bypass_key in entry:
                    materialized[bypass_key] = bool(entry[bypass_key])
            out.append(materialized)
        return out

    primary_pair = _clean_pair(show)
    if primary_pair is not None:
        seen.add(primary_pair)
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
        if alt_pair is not None and alt_pair not in seen:
            seen.add(alt_pair)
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
) -> str:
    """Stable storage key for a per-source cache entry.

    Uses bare ``service`` when ``service`` is unique among the series' attached sources; otherwise
    uses ``f"{service}:{title}"`` (safe because ``SERVICE_TAG_RE`` excludes ``:``) so two distinct
    title URLs on the same service never overwrite each other.
    """
    svc = service.strip() if isinstance(service, str) else ""
    ttl = str(title or "").strip()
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
) -> Mapping[str, Any] | None:
    """Look up a per-source cache entry by composite ``(service, title)`` key with bare-tag fallback."""
    if not isinstance(per_source, Mapping):
        return None
    svc = service.strip() if isinstance(service, str) else ""
    ttl = str(title or "").strip()
    if not svc:
        return None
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


def track_hdr_rank(track: Mapping[str, Any] | None) -> int:
    """Numeric HDR rank for a video track (HYBRID=5 > DV=4 > HDR10P=3 > HDR10=2 > HLG=1 > SDR=0)."""
    if not isinstance(track, Mapping):
        return 0
    layers = track.get("layers")
    if isinstance(layers, (list, tuple, set, frozenset)) and layers:
        norm_layers = {str(layer).strip().upper() for layer in layers if layer}
        if "DV" in norm_layers and ("HDR10" in norm_layers or "HDR10P" in norm_layers):
            return HDR_RANK["HYBRID"]
        if norm_layers:
            return max(HDR_RANK.get(layer, 0) for layer in norm_layers)
    return HDR_RANK.get(str(track.get("range") or "").strip().upper(), 0)


def candidate_rank_key(
    service: str,
    *,
    ladder_step: int | None,
    ladder: Mapping[str, Any] | None,
    track: Mapping[str, Any] | None,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    fallback_order: Sequence[str] = (),
    eq_height_fn: Callable[[dict[str, Any]], int],
) -> tuple[int, ...]:
    """Quality-first, then service-priority sort key (smaller tuple is better).

    ``ladder_step`` is 1-indexed (matching ``sync.climb``: ``1..len(steps)``), or ``None`` when no
    step matched.
    """
    prio = priority_rank(service, show, config, fallback_order=fallback_order)
    height = eq_height_fn(dict(track)) if track else 0
    hdr = track_hdr_rank(track)
    bitrate = int((track or {}).get("bitrate") or 0)
    if ladder is not None:
        missing_step = len(ladder.get("steps") or ()) + 1
        if ladder_step is not None and ladder_step > 0:
            step = ladder_step
            unknown = 0
        else:
            step = missing_step
            unknown = 0 if track is not None else 1
        return (unknown, step, prio, -height, -hdr, -bitrate)
    unknown = 0 if track is not None else 1
    return (unknown, -height, -hdr, prio, -bitrate)


def rank_candidates(
    candidates: Sequence[Mapping[str, Any]],
    *,
    ladder: Mapping[str, Any] | None,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    fallback_order: Sequence[str] = (),
    eq_height_fn: Callable[[dict[str, Any]], int],
) -> list[dict[str, Any]]:
    """Return copies of ``candidates`` ordered best-first by quality, then service priority."""

    def _key(cand: Mapping[str, Any]) -> tuple[int, ...]:
        raw_show = cand.get("show")
        service = str(cand.get("service") or (raw_show.get("service") if isinstance(raw_show, Mapping) else "") or "")
        step = cand["ladder_step"] if "ladder_step" in cand else cand.get("step")
        track = cand.get("track")
        return candidate_rank_key(
            service,
            ladder_step=step,
            ladder=ladder,
            track=track if isinstance(track, Mapping) else None,
            show=show,
            config=config,
            fallback_order=fallback_order,
            eq_height_fn=eq_height_fn,
        )

    return [dict(cand) for cand in sorted(candidates, key=_key)]


def should_upgrade_candidate(
    *,
    current_step: int,
    current_service: str | None,
    candidate_step: int,
    candidate_service: str,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    fallback_order: Sequence[str] = (),
) -> tuple[bool, str]:
    """Decide whether a candidate should replace an existing file.

    ``current_step`` and ``candidate_step`` are 0-indexed (``0`` is the best ladder step, matching
    ``sync.step_of`` and ``web.upgrade_item`` where ``sync.climb`` numbers map via ``number - 1``;
    ``len(steps)`` represents a file matching no step).
    """
    if current_step < 0 or candidate_step < 0:
        raise ValueError("Ladder steps must be 0-indexed non-negative integers")
    if candidate_step < current_step:
        return True, "quality"
    cur_svc = current_service.strip() if isinstance(current_service, str) else ""
    cand_svc = candidate_service.strip() if isinstance(candidate_service, str) else ""
    if (
        candidate_step == current_step
        and upgrade_by_service_priority_enabled(show, config)
        and cur_svc
        and cand_svc
        and priority_rank(cand_svc, show, config, fallback_order=fallback_order)
        < priority_rank(cur_svc, show, config, fallback_order=fallback_order)
    ):
        return True, "service"
    return False, ""

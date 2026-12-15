"""Multi-service availability probing and dynamic per-season winner calculation."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote, urlparse

from downstream.web import sources

TITLE_QUALIFIER = re.compile(r"\s*\((?:\d{4}|[A-Z]{2})\)\s*$")
ACCESSIBLE_EDITION = re.compile(r"(?:^|[/_-])(?:auslan|audio[_-]descri(?:ption|bed))(?=[/._-]|$)")
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_TRAILING_YEAR_RE = re.compile(r"\(((?:19|20)\d{2})\)\s*$")
_URL_CREDENTIALS_RE = re.compile(r"(https?://)([^/@\s]+)@")
_AUTH_ERROR_RE = re.compile(
    r"\b(?:auth(?:_failed|enticat\w*|oriz\w*)?|unauthori[sz]ed|cookies?|"
    r"sign[\s-]?in|log[\s-]?in|logged[\s-]?out|"
    r"credentials?\s+(?:missing|required|invalid|expired)|"
    r"session[\s-]+(?:expired|rejected|invalid))\b",
    re.IGNORECASE,
)

STATUS_ORDER: dict[str, int] = {
    "found": 0,
    "needs_auth": 1,
    "empty": 2,
    "not_found": 3,
    "error": 4,
}

MAX_CANDIDATES = 5
MAX_ERROR_CHARS = 200
DEFAULT_SERVICE_TTL_HOURS = 24
DEFAULT_QUALITY_TTL_DAYS = 7


def _coerce_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_utc_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _effective_timestamp(*values: object) -> datetime | None:
    valid = [ts for value in values if (ts := _parse_utc_timestamp(value)) is not None]
    return min(valid) if valid else None


def _parse_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class AvailabilityRefreshPlan:
    """Partition of target services into those to probe vs keep from cache."""

    to_probe: tuple[dict[str, Any], ...]
    kept_rows: dict[str, dict[str, Any]]
    cached_rows_for_delta: dict[str, dict[str, Any]]
    force_tracks_by_service: dict[str, bool]
    removed_tags: tuple[str, ...]

    @property
    def is_cache_hit(self) -> bool:
        return not self.to_probe


def plan_availability_refresh(
    target_services: Sequence[Mapping[str, Any]],
    service_signatures: Mapping[str, str],
    cached_entry: Mapping[str, Any] | None,
    *,
    auth_status: Mapping[str, Mapping[str, Any]] | None = None,
    force_refresh: bool = False,
    only_services: Sequence[str] | None = None,
    now: datetime | None = None,
    service_ttl: timedelta = timedelta(hours=DEFAULT_SERVICE_TTL_HOURS),
    probe_signature: str | None = None,
    legacy_probe_signature: str | None = None,
) -> AvailabilityRefreshPlan:
    """Decide per service whether to keep cached data, delta-probe, or full-probe."""
    now_utc = _coerce_utc(now)
    targets: list[dict[str, Any]] = []
    target_tags: set[str] = set()
    for svc in target_services:
        if not isinstance(svc, Mapping):
            continue
        tag = str(svc.get("tag") or "").strip()
        if not tag or tag in target_tags:
            continue
        target_tags.add(tag)
        targets.append({**dict(svc), "tag": tag})

    entry_checked: object = None
    cached_by_tag: dict[str, dict[str, Any]] = {}
    has_per_service_sigs = False
    cached_sigs: Mapping[str, Any] = {}
    legacy_sig_mismatch = False
    if isinstance(cached_entry, Mapping):
        entry_checked = cached_entry.get("checked")
        raw_services = cached_entry.get("services")
        if isinstance(raw_services, list):
            for row in raw_services:
                if not isinstance(row, Mapping):
                    continue
                row_tag = str(row.get("service") or "").strip()
                if row_tag and row_tag not in cached_by_tag:
                    cached_by_tag[row_tag] = dict(row)
        raw_cached_sigs = cached_entry.get("service_signatures")
        if isinstance(raw_cached_sigs, Mapping):
            has_per_service_sigs = True
            cached_sigs = raw_cached_sigs
        elif probe_signature is not None:
            accepted_sigs = {sig for sig in (probe_signature, legacy_probe_signature) if sig}
            if cached_entry.get("probe_signature") not in accepted_sigs:
                legacy_sig_mismatch = True

    removed_tags = tuple(sorted(tag for tag in cached_by_tag if tag not in target_tags))

    def _sig_changed(tag: str) -> bool:
        if has_per_service_sigs:
            return cached_sigs.get(tag) != service_signatures.get(tag)
        return legacy_sig_mismatch

    only_set = (
        {str(tag).strip() for tag in only_services if isinstance(tag, str) and tag.strip()} if only_services else set()
    )

    to_probe: list[dict[str, Any]] = []
    kept_rows: dict[str, dict[str, Any]] = {}
    cached_rows_for_delta: dict[str, dict[str, Any]] = {}
    force_tracks_by_service: dict[str, bool] = {}

    if only_set:
        for svc in targets:
            tag = svc["tag"]
            if tag not in only_set:
                if tag in cached_by_tag:
                    kept_rows[tag] = dict(cached_by_tag[tag])
                continue
            to_probe.append(svc)
            cached_row = cached_by_tag.get(tag)
            force_tracks = bool(force_refresh or _sig_changed(tag) or cached_row is None)
            force_tracks_by_service[tag] = force_tracks
            if not force_tracks and cached_row is not None:
                cached_rows_for_delta[tag] = dict(cached_row)
        return AvailabilityRefreshPlan(
            to_probe=tuple(to_probe),
            kept_rows=kept_rows,
            cached_rows_for_delta=cached_rows_for_delta,
            force_tracks_by_service=force_tracks_by_service,
            removed_tags=removed_tags,
        )

    if force_refresh:
        for svc in targets:
            tag = svc["tag"]
            to_probe.append(svc)
            force_tracks_by_service[tag] = True
        return AvailabilityRefreshPlan(
            to_probe=tuple(to_probe),
            kept_rows={},
            cached_rows_for_delta={},
            force_tracks_by_service=force_tracks_by_service,
            removed_tags=removed_tags,
        )

    auth_map = auth_status if isinstance(auth_status, Mapping) else {}
    for svc in targets:
        tag = svc["tag"]
        cached_row = cached_by_tag.get(tag)
        if cached_row is None or _sig_changed(tag):
            to_probe.append(svc)
            force_tracks_by_service[tag] = True
            continue
        row_ts = _effective_timestamp(cached_row.get("probed_at"), entry_checked)
        if cached_row.get("status") == "needs_auth":
            info = auth_map.get(tag)
            validated_ts = _parse_utc_timestamp(info.get("validated_at")) if isinstance(info, Mapping) else None
            if validated_ts is not None and (row_ts is None or validated_ts > row_ts):
                to_probe.append(svc)
                force_tracks_by_service[tag] = True
                continue
        if row_ts is None or (now_utc - row_ts) >= service_ttl:
            to_probe.append(svc)
            force_tracks_by_service[tag] = False
            cached_rows_for_delta[tag] = dict(cached_row)
            continue
        kept_rows[tag] = dict(cached_row)

    return AvailabilityRefreshPlan(
        to_probe=tuple(to_probe),
        kept_rows=kept_rows,
        cached_rows_for_delta=cached_rows_for_delta,
        force_tracks_by_service=force_tracks_by_service,
        removed_tags=removed_tags,
    )


def merge_availability_cache_entry(
    existing: Mapping[str, Any] | None,
    *,
    probed_rows: Sequence[Mapping[str, Any]],
    kept_rows: Mapping[str, Mapping[str, Any]] | None = None,
    current_tags: Sequence[str],
    service_signatures: Mapping[str, str],
    full_probe_signature: str,
    probe_started: int,
    checked: str,
    membership_started: int | None = None,
    legacy_probe_signature: str | None = None,
    observed_membership: tuple[int, Sequence[str]] | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Merge probed and kept service rows against existing cache without clobbering newer probes."""
    incoming_tags = sorted({str(tag).strip() for tag in current_tags if isinstance(tag, str) and tag.strip()})
    effective_now_ns = time.time_ns() if now_ns is None else now_ns
    effective_membership_started = (
        membership_started if membership_started is not None else (probe_started if probe_started > 0 else 0)
    )

    existing_checked = ""
    existing_top_started = 0
    existing_membership_started = 0
    existing_configured_tags: list[str] = []
    existing_has_sigs = False
    existing_started: dict[str, int] = {}
    existing_sigs: dict[str, str] = {}
    existing_rows: dict[str, dict[str, Any]] = {}
    if isinstance(existing, Mapping):
        raw_checked = existing.get("checked")
        if isinstance(raw_checked, str) and raw_checked.strip():
            existing_checked = raw_checked.strip()
        existing_top_started = _parse_int(existing.get("probe_started"), 0)
        existing_membership_started = _parse_int(existing.get("membership_started"), existing_top_started)
        raw_configured = existing.get("configured_services")
        if isinstance(raw_configured, list):
            existing_configured_tags = sorted(
                {str(tag).strip() for tag in raw_configured if isinstance(tag, str) and tag.strip()}
            )
        raw_started = existing.get("service_probe_started")
        if isinstance(raw_started, Mapping):
            for k, v in raw_started.items():
                tag = str(k or "").strip()
                if tag:
                    parsed = _parse_int(v, 0)
                    if parsed > 0:
                        existing_started[tag] = parsed
        raw_sigs = existing.get("service_signatures")
        if isinstance(raw_sigs, Mapping):
            existing_has_sigs = True
            for k, v in raw_sigs.items():
                tag = str(k or "").strip()
                if tag and isinstance(v, str) and v:
                    existing_sigs[tag] = v
        raw_services = existing.get("services")
        if isinstance(raw_services, list):
            for row in raw_services:
                if not isinstance(row, Mapping):
                    continue
                tag = str(row.get("service") or "").strip()
                if tag and tag not in existing_rows:
                    row_copy = dict(row)
                    row_ts = _parse_utc_timestamp(row_copy.get("probed_at"))
                    eff_ts = _effective_timestamp(row_copy.get("probed_at"), existing_checked)
                    if eff_ts is not None and (row_ts is None or eff_ts < row_ts):
                        row_copy["probed_at"] = eff_ts.isoformat()
                    existing_rows[tag] = row_copy

    best_known_membership_started = existing_membership_started
    best_known_tags = (
        sorted(set(existing_configured_tags) | set(existing_rows)) if isinstance(existing, Mapping) else []
    )
    has_known_membership = isinstance(existing, Mapping)
    if observed_membership is not None:
        obs_started, obs_raw_tags = observed_membership
        if obs_started > best_known_membership_started and obs_started <= effective_now_ns:
            best_known_membership_started = obs_started
            best_known_tags = sorted({str(t).strip() for t in obs_raw_tags if isinstance(t, str) and t.strip()})
            has_known_membership = True

    older_membership = (
        has_known_membership
        and effective_membership_started > 0
        and effective_membership_started < best_known_membership_started <= effective_now_ns
    )
    if older_membership:
        expected_tags = best_known_tags
        merged_membership_started = best_known_membership_started
    else:
        expected_tags = incoming_tags
        merged_membership_started = max(best_known_membership_started, effective_membership_started)

    current_tag_set = set(expected_tags)

    accepted_legacy_sigs = {sig for sig in (full_probe_signature, legacy_probe_signature) if sig}
    legacy_full_match = (
        isinstance(existing, Mapping)
        and not existing_has_sigs
        and bool(accepted_legacy_sigs)
        and existing.get("probe_signature") in accepted_legacy_sigs
    )
    if legacy_full_match:
        for tag in existing_rows:
            if tag in current_tag_set and tag not in existing_sigs and tag in service_signatures:
                existing_sigs[tag] = str(service_signatures[tag])

    probed_by_tag: dict[str, dict[str, Any]] = {}
    for row in probed_rows:
        if not isinstance(row, Mapping):
            continue
        tag = str(row.get("service") or "").strip()
        if tag in current_tag_set:
            probed_by_tag[tag] = dict(row)

    kept_by_tag: dict[str, dict[str, Any]] = {}
    if isinstance(kept_rows, Mapping):
        for k, row in kept_rows.items():
            if not isinstance(row, Mapping):
                continue
            tag = str(row.get("service") or k or "").strip()
            if tag in current_tag_set and tag not in kept_by_tag:
                kept_by_tag[tag] = dict(row)

    merged_rows: dict[str, dict[str, Any]] = {}
    merged_sigs: dict[str, str] = {}
    merged_started: dict[str, int] = {}
    any_probed_accepted = False

    for tag in expected_tags:
        prev_row = existing_rows.get(tag)
        prev_started = existing_started.get(tag, existing_top_started if prev_row is not None else 0)
        prev_sig = existing_sigs.get(tag)

        if tag in probed_by_tag:
            incoming_row = probed_by_tag[tag]
            is_older_than_existing = (
                prev_row is not None and probe_started > 0 and probe_started < prev_started <= effective_now_ns
            )
            transient_error_same_sig = (
                prev_row is not None
                and prev_row.get("status") == "found"
                and prev_sig is not None
                and prev_sig == service_signatures.get(tag)
                and incoming_row.get("status") == "error"
            )
            if is_older_than_existing or transient_error_same_sig:
                assert prev_row is not None
                merged_rows[tag] = prev_row
                if prev_sig is not None:
                    merged_sigs[tag] = prev_sig
                if prev_started > 0:
                    merged_started[tag] = prev_started
            else:
                merged_rows[tag] = incoming_row
                if tag in service_signatures:
                    merged_sigs[tag] = str(service_signatures[tag])
                if probe_started > 0:
                    merged_started[tag] = probe_started
                any_probed_accepted = True
        elif prev_row is not None:
            merged_rows[tag] = prev_row
            if prev_sig is not None:
                merged_sigs[tag] = prev_sig
            if prev_started > 0:
                merged_started[tag] = prev_started
        elif tag in kept_by_tag:
            merged_rows[tag] = kept_by_tag[tag]
            if prev_sig is not None:
                merged_sigs[tag] = prev_sig
            if prev_started > 0:
                merged_started[tag] = prev_started

    present_tags = sorted(merged_rows)
    all_present_and_current = (
        not older_membership
        and present_tags == expected_tags
        and all(merged_sigs.get(tag) == service_signatures.get(tag) for tag in expected_tags)
    )
    if all_present_and_current:
        merged_probe_signature = full_probe_signature
    elif (
        isinstance(existing, Mapping)
        and (older_membership or not any_probed_accepted)
        and present_tags == sorted(existing_rows)
        and existing.get("configured_services") == expected_tags
    ):
        merged_probe_signature = str(existing.get("probe_signature") or "")
    else:
        merged_probe_signature = ""

    if any_probed_accepted:
        checked_ts = _parse_utc_timestamp(checked)
        existing_ts = _parse_utc_timestamp(existing_checked)
        if checked_ts is not None and existing_ts is not None and existing_ts > checked_ts:
            merged_checked = existing_checked
        else:
            merged_checked = checked
    else:
        merged_checked = existing_checked or checked

    top_started_candidates = [v for v in merged_started.values() if v > 0]
    if any_probed_accepted and probe_started > 0:
        top_started_candidates.append(probe_started)
    elif not top_started_candidates and existing_top_started > 0:
        top_started_candidates.append(existing_top_started)
    elif not top_started_candidates and probe_started > 0:
        top_started_candidates.append(probe_started)
    merged_probe_started = max(top_started_candidates, default=0)

    return {
        "checked": merged_checked,
        "probe_started": merged_probe_started,
        "membership_started": merged_membership_started,
        "probe_signature": merged_probe_signature,
        "configured_services": expected_tags,
        "service_signatures": merged_sigs,
        "service_probe_started": merged_started,
        "services": [merged_rows[tag] for tag in present_tags],
    }


def _display_name(
    service_info: Mapping[str, Any],
    service_name_fn: Callable[[Mapping[str, Any]], str] | None = None,
) -> str:
    explicit = service_info.get("name")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    if service_name_fn is not None:
        resolved = service_name_fn(service_info)
        if isinstance(resolved, str) and resolved.strip():
            return resolved.strip()
    return str(service_info.get("tag") or "")


def _has_usable_cookie(entries: Sequence[Mapping[str, Any]] | None) -> bool:
    if not entries:
        return False
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if not entry.get("expired") and not entry.get("unreadable"):
            return True
    return False


def _is_anonymous_service(service_info: Mapping[str, Any], country: str) -> bool:
    methods = service_info.get("auth_methods")
    if not isinstance(methods, (list, tuple)) or len(methods) != 0:
        return False
    geofence = service_info.get("geofence")
    if not geofence:
        return True
    if not isinstance(geofence, (list, tuple, set, frozenset)):
        return False
    allowed = {str(g).strip().upper() for g in geofence if g}
    if not allowed:
        return True
    norm_country = str(country or "").strip().upper()
    return bool(norm_country) and norm_country in allowed


def configured_services(
    all_services: Sequence[Mapping[str, Any]],
    *,
    config: Mapping[str, Any] | None,
    cookie_files: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    auth_status: Mapping[str, Mapping[str, Any]] | None,
    used_services: Iterable[str] = (),
    country: str = "",
    extra_services: Iterable[str] = (),
    service_name_fn: Callable[[Mapping[str, Any]], str] | None = None,
) -> list[dict[str, Any]]:
    """Select installed services eligible for live availability probing, ordered by global priority."""
    extra_set = {str(t).strip() for t in extra_services if isinstance(t, str) and t.strip()}
    used_set = {str(t).strip() for t in used_services if isinstance(t, str) and t.strip()}
    defaults_map = config.get("service_defaults") if isinstance(config, Mapping) else None
    cookie_map = cookie_files or {}
    auth_map = auth_status or {}

    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in all_services:
        if not isinstance(raw, Mapping):
            continue
        raw_tag = raw.get("tag")
        if not isinstance(raw_tag, str) or not raw_tag.strip():
            continue
        tag = raw_tag.strip()
        if tag in seen:
            continue
        seen.add(tag)

        is_extra = tag in extra_set
        if not bool(raw.get("has_search")) and not is_extra:
            continue

        auth_entry = auth_map.get(tag)
        auth_mapping = auth_entry if isinstance(auth_entry, Mapping) else {}
        needs_action = auth_mapping.get("needs_user_action") is True

        eligible = (
            is_extra
            or tag in used_set
            or _has_usable_cookie(cookie_map.get(tag))
            or auth_mapping.get("state") == "validated"
            or (isinstance(defaults_map, Mapping) and tag in defaults_map)
            or _is_anonymous_service(raw, country)
        )
        if not eligible:
            continue

        if needs_action:
            if not is_extra:
                continue
            entry = {**dict(raw), "tag": tag, "_needs_auth": True}
        else:
            entry = {**dict(raw), "tag": tag}
        if not entry.get("name"):
            entry["name"] = _display_name(raw, service_name_fn)
        selected.append(entry)

    selected.sort(
        key=lambda item: (
            sources.priority_rank(item["tag"], show=None, config=config),
            _display_name(item, service_name_fn).casefold(),
            item["tag"],
        )
    )
    return selected


def _parse_year_value(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if 1900 <= value <= 2199 else None
    text = str(value).strip()
    if not text:
        return None
    match = _YEAR_RE.search(text)
    if not match:
        return None
    parsed = int(match.group(1))
    return parsed if 1900 <= parsed <= 2199 else None


def _result_year(result: Mapping[str, Any]) -> int | None:
    if (parsed := _parse_year_value(result.get("year"))) is not None:
        return parsed
    if (parsed := _parse_year_value(result.get("label"))) is not None:
        return parsed
    title = result.get("title")
    if isinstance(title, str) and (trailing := _TRAILING_YEAR_RE.search(title)):
        return int(trailing.group(1))
    return None


def attached_source_by_service(
    attached_sources: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Map each service tag to its first (highest-priority) attached source with a title."""
    by_tag: dict[str, dict[str, Any]] = {}
    for src in attached_sources:
        if not isinstance(src, Mapping):
            continue
        tag = str(src.get("service") or "").strip()
        if tag and src.get("title") and tag not in by_tag:
            by_tag[tag] = dict(src)
    return by_tag


def _clean_candidate(result: Mapping[str, Any]) -> dict[str, str]:
    return {
        "id": str(result.get("id") or ""),
        "title": str(result.get("title") or ""),
        "url": str(result.get("url") or ""),
        "label": str(result.get("label") or ""),
        "entitlement": str(result.get("entitlement") or ""),
        "channel": str(result.get("channel") or ""),
    }


def _is_accessible_edition(url_or_id: str) -> bool:
    if not url_or_id:
        return False
    try:
        path = unquote(urlparse(url_or_id).path).lower()
    except ValueError:
        path = url_or_id.lower()
    return bool(ACCESSIBLE_EDITION.search(path))


def _entitlement_rank(cleaned: Mapping[str, str]) -> int:
    entitlement = cleaned.get("entitlement", "").lower()
    label = cleaned.get("label", "").lower()
    if "purchase" in entitlement or "purchase" in label:
        return 0
    if "available" in entitlement:
        return 1
    return 2


def match_search_results(
    results: Sequence[Mapping[str, Any]],
    title: str,
    year: int | str | None = None,
    *,
    title_key_fn: Callable[[str], str],
) -> tuple[dict[str, str] | None, list[dict[str, str]]]:
    """Match search results strictly by title key, breaking ties by year and entitlement."""
    exact_key = title_key_fn(title)
    stripped_title = TITLE_QUALIFIER.sub("", title).strip()
    stripped_key = title_key_fn(stripped_title) if stripped_title and stripped_title != title else ""
    wanted_keys = {k for k in (exact_key, stripped_key) if k}

    target_year = _parse_year_value(year)
    if target_year is None:
        trailing = _TRAILING_YEAR_RE.search(title or "")
        if trailing:
            target_year = int(trailing.group(1))

    cleaned_all: list[dict[str, str]] = []
    exact_matches: list[tuple[int, Mapping[str, Any], dict[str, str], str]] = []
    for idx, raw in enumerate(results or ()):
        if not isinstance(raw, Mapping):
            continue
        cleaned = _clean_candidate(raw)
        if not cleaned["url"] and not cleaned["id"]:
            continue
        cleaned_all.append(cleaned)
        if not wanted_keys:
            continue
        locator = cleaned["url"] or cleaned["id"]
        if _is_accessible_edition(locator):
            continue
        result_key = title_key_fn(cleaned["title"])
        if result_key in wanted_keys:
            exact_matches.append((idx, raw, cleaned, result_key))

    eligible_matches = [
        item
        for item in exact_matches
        if target_year is None or (cand_year := _result_year(item[1])) is None or abs(cand_year - target_year) <= 1
    ]
    best_match: dict[str, str] | None = None
    if eligible_matches:

        def _match_rank(item: tuple[int, Mapping[str, Any], dict[str, str], str]) -> tuple[int, int, int, int]:
            idx, raw, cleaned, result_key = item
            exact_unstripped = 0 if result_key == exact_key else 1
            if target_year is None:
                year_rank = 0
            else:
                cand_year = _result_year(raw)
                if cand_year == target_year:
                    year_rank = 0
                elif cand_year is not None and abs(cand_year - target_year) <= 1:
                    year_rank = 1
                else:
                    year_rank = 2
            return (exact_unstripped, year_rank, _entitlement_rank(cleaned), idx)

        best_match = min(eligible_matches, key=_match_rank)[2]

    top_candidates = list(cleaned_all[:MAX_CANDIDATES])
    if best_match is not None and best_match not in top_candidates:
        top_candidates = [best_match, *top_candidates[: MAX_CANDIDATES - 1]]
    return best_match, top_candidates


def _audio_layout(channels: object) -> tuple[int, ...]:
    return tuple(int(part) for part in str(channels or 0).split(".") if part.isdigit())


def _compact_video_track(track: Mapping[str, Any]) -> dict[str, Any]:
    raw_layers = track.get("layers")
    layers = [str(layer) for layer in raw_layers if layer] if isinstance(raw_layers, (list, tuple)) else []
    compact: dict[str, Any] = {
        "height": int(track.get("height") or 0),
        "width": int(track.get("width") or 0),
        "codec": str(track.get("codec") or ""),
        "range": str(track.get("range") or ""),
        "bitrate": int(track.get("bitrate") or 0),
    }
    if layers:
        compact["layers"] = layers
    return compact


def _format_audio_label(audio_track: Mapping[str, Any] | None) -> str:
    if not audio_track:
        return ""
    codec = str(audio_track.get("codec_display") or audio_track.get("codec") or "")
    channels = str(audio_track["channels"]) if audio_track.get("channels") else ""
    atmos = "Atmos" if audio_track.get("atmos") else ""
    return " ".join(part for part in (codec, channels, atmos) if part)


def _format_track_label(
    track: Mapping[str, Any] | None,
    eq_height_fn: Callable[[dict[str, Any]], int],
    track_label_fn: Callable[[dict[str, Any]], str] | None = None,
) -> str:
    if not isinstance(track, Mapping):
        return ""
    track_dict = dict(track)
    if track_label_fn is not None:
        return track_label_fn(track_dict)
    layers = track_dict.get("layers") or []
    range_text = " + ".join(str(layer) for layer in layers) if len(layers) > 1 else str(track_dict.get("range") or "?")
    return f"{eq_height_fn(track_dict) or '?'}p {track_dict.get('codec') or '?'} {range_text}"


def extract_season_quality(
    parts: Sequence[Mapping[str, Any]],
    *,
    ladder: Mapping[str, Any] | None,
    generate_dv: bool,
    eq_height_fn: Callable[[dict[str, Any]], int],
    climb_fn: Callable[[dict[str, Any], list[dict[str, Any]], bool], tuple[int, dict[str, Any]] | None],
    track_label_fn: Callable[[dict[str, Any]], str],
) -> dict[str, Any]:
    """Summarize best video/audio quality, matched ladder step, and compact video tracks for a season."""
    video_tracks: list[dict[str, Any]] = [
        dict(t)
        for part in parts
        if isinstance(part, Mapping)
        for t in part.get("video") or ()
        if isinstance(t, Mapping)
    ]
    audio_tracks: list[dict[str, Any]] = [
        dict(t)
        for part in parts
        if isinstance(part, Mapping)
        for t in part.get("audio") or ()
        if isinstance(t, Mapping)
    ]

    best_audio = max(
        audio_tracks,
        key=lambda t: (_audio_layout(t.get("channels")), bool(t.get("atmos")), int(t.get("bitrate") or 0)),
        default=None,
    )
    best_video = max(
        video_tracks,
        key=lambda t: (eq_height_fn(t), sources.track_hdr_rank(t), int(t.get("bitrate") or 0)),
        default=None,
    )

    seen_tracks: set[tuple[int, str, str, tuple[str, ...], int]] = set()
    compact_tracks: list[dict[str, Any]] = []
    for track in sorted(
        video_tracks,
        key=lambda t: (-eq_height_fn(t), -sources.track_hdr_rank(t), -int(t.get("bitrate") or 0)),
    ):
        compact = _compact_video_track(track)
        key = (
            eq_height_fn(compact),
            compact["codec"],
            compact["range"],
            tuple(compact.get("layers") or ()),
            compact["bitrate"],
        )
        if key not in seen_tracks:
            seen_tracks.add(key)
            compact_tracks.append(compact)

    step: int | None = None
    matched_compact: dict[str, Any] | None = None
    matched_video = ""
    if isinstance(ladder, Mapping) and ladder.get("steps"):
        climbed = climb_fn(dict(ladder), [dict(p) for p in parts if isinstance(p, Mapping)], bool(generate_dv))
        if climbed is not None:
            step = int(climbed[0])
            matched_compact = _compact_video_track(climbed[1])
            matched_video = track_label_fn(dict(climbed[1]))

    best_compact = _compact_video_track(best_video) if best_video is not None else None
    return {
        "video": track_label_fn(best_video) if best_video is not None else "",
        "audio": _format_audio_label(best_audio),
        "height": best_compact["height"] if best_compact is not None else 0,
        "width": best_compact["width"] if best_compact is not None else 0,
        "codec": best_compact["codec"] if best_compact is not None else "",
        "range": best_compact["range"] if best_compact is not None else "",
        "layers": list(best_compact.get("layers") or []) if best_compact is not None else [],
        "bitrate": best_compact["bitrate"] if best_compact is not None else 0,
        "step": step,
        "matched_track": matched_compact,
        "matched_video": matched_video,
        "tracks": compact_tracks,
    }


def _is_auth_error(err: Exception) -> bool:
    code = getattr(err, "code", None)
    if code is None:
        code = getattr(err, "error_code", None)
    code_val = str(getattr(code, "value", code) or "").upper()
    if code_val in ("AUTH_FAILED", "HTTP_401"):
        return True
    if getattr(err, "http_status", None) == 401 or getattr(err, "status", None) == 401:
        return True
    return bool(_AUTH_ERROR_RE.search(str(err)))


def _sanitize_error(err: Exception, sanitize_error_fn: Callable[[Exception], str] | None = None) -> str:
    raw = sanitize_error_fn(err) if sanitize_error_fn is not None else str(err)
    cleaned = _URL_CREDENTIALS_RE.sub(r"\1***@", str(raw or type(err).__name__)).strip()
    return cleaned[:MAX_ERROR_CHARS]


def _episode_number(episode: Mapping[str, Any]) -> int:
    try:
        return int(episode.get("number") or 0)
    except (TypeError, ValueError):
        return 0


def _existing_source_for(tag: str, show: Mapping[str, Any] | None) -> dict[str, Any] | None:
    for entry in sources.series_sources(show):
        if entry.get("service") == tag and entry.get("title"):
            return entry
    return None


def _group_episodes_by_season(listed: Sequence[Mapping[str, Any]] | None) -> dict[int, list[Mapping[str, Any]]]:
    episodes_by_season: dict[int, list[Mapping[str, Any]]] = {}
    for item in listed or ():
        if not isinstance(item, Mapping) or item.get("type") != "episode":
            continue
        try:
            season_num = int(item.get("season") or 0)
        except (TypeError, ValueError):
            continue
        if season_num <= 0:
            continue
        episodes_by_season.setdefault(season_num, []).append(item)
    return episodes_by_season


def probe_service_availability(
    service_info: Mapping[str, Any],
    serie: Mapping[str, Any],
    *,
    show: Mapping[str, Any] | None = None,
    existing_source: Mapping[str, Any] | None = None,
    ladder: Mapping[str, Any] | None = None,
    generate_dv: bool = False,
    search_fn: Callable[[str, str], Sequence[Mapping[str, Any]]],
    list_titles_fn: Callable[[dict[str, Any]], Sequence[Mapping[str, Any]]],
    list_tracks_fn: Callable[[dict[str, Any], str], Sequence[Mapping[str, Any]]],
    title_key_fn: Callable[[str], str],
    eq_height_fn: Callable[[dict[str, Any]], int],
    climb_fn: Callable[[dict[str, Any], list[dict[str, Any]], bool], tuple[int, dict[str, Any]] | None],
    track_label_fn: Callable[[dict[str, Any]], str],
    sanitize_error_fn: Callable[[Exception], str] | None = None,
    service_name_fn: Callable[[Mapping[str, Any]], str] | None = None,
    cached_row: Mapping[str, Any] | None = None,
    cached_checked: str | None = None,
    force_tracks: bool = False,
    quality_ttl: timedelta = timedelta(days=DEFAULT_QUALITY_TTL_DAYS),
    now: datetime | None = None,
) -> dict[str, Any]:
    """Probe one service for matching series seasons and per-season track quality."""
    tag = str(service_info.get("tag") or "").strip()
    name = _display_name(service_info, service_name_fn)
    attached = dict(existing_source) if isinstance(existing_source, Mapping) else _existing_source_for(tag, show)
    configured = bool(attached and attached.get("title"))
    configured_url = str(attached["title"]) if configured and attached is not None else ""
    now_utc = _coerce_utc(now)
    probed_at_iso = now_utc.isoformat()

    if service_info.get("_needs_auth"):
        return {
            "service": tag,
            "name": name,
            "status": "needs_auth",
            "configured": configured,
            "url": configured_url,
            "source_url": configured_url,
            "probed_at": probed_at_iso,
            "title": "",
            "entitlement": "",
            "label": "",
            "channel": "",
            "error": "Sign in required",
            "seasons": {},
            "candidates": [],
        }

    candidates: list[dict[str, str]] = []
    matched: dict[str, str] | None = None
    url = configured_url
    episodes_by_season: dict[int, list[Mapping[str, Any]]] = {}
    probe_show: dict[str, Any] = {}
    reused_cached_url = False

    cached_url_error: Exception | None = None
    if not configured and not force_tracks and isinstance(cached_row, Mapping) and cached_row.get("status") == "found":
        cached_url = str(cached_row.get("url") or "").strip()
        if cached_url:
            cached_probe_show = {"service": tag, "title": cached_url}
            raw_cands = cached_row.get("candidates")
            cached_candidates = (
                [_clean_candidate(c) for c in raw_cands if isinstance(c, Mapping)]
                if isinstance(raw_cands, Sequence) and not isinstance(raw_cands, (str, bytes))
                else []
            )
            try:
                cached_listed = list_titles_fn(cached_probe_show)
            except Exception as err:
                if _is_auth_error(err):
                    return {
                        "service": tag,
                        "name": name,
                        "status": "needs_auth",
                        "configured": configured,
                        "url": cached_url,
                        "source_url": configured_url,
                        "probed_at": probed_at_iso,
                        "title": str(cached_row.get("title") or ""),
                        "entitlement": str(cached_row.get("entitlement") or ""),
                        "label": str(cached_row.get("label") or ""),
                        "channel": str(cached_row.get("channel") or ""),
                        "error": _sanitize_error(err, sanitize_error_fn),
                        "seasons": {},
                        "candidates": cached_candidates,
                    }
                cached_url_error = err
                cached_listed = None
            if cached_listed is not None:
                cached_eps = _group_episodes_by_season(cached_listed)
                if cached_eps:
                    reused_cached_url = True
                    url = cached_url
                    probe_show = cached_probe_show
                    episodes_by_season = cached_eps
                    matched = {
                        "title": str(cached_row.get("title") or ""),
                        "entitlement": str(cached_row.get("entitlement") or ""),
                        "label": str(cached_row.get("label") or ""),
                        "channel": str(cached_row.get("channel") or ""),
                    }
                    candidates = cached_candidates

    if not reused_cached_url:
        try:
            if configured and attached is not None:
                probe_show = {**attached, "service": tag, "title": configured_url}
            else:
                serie_title = str(serie.get("title") or "").strip()
                serie_year = serie.get("year")
                raw_results = search_fn(tag, serie_title)
                matched, candidates = match_search_results(
                    raw_results,
                    serie_title,
                    serie_year,
                    title_key_fn=title_key_fn,
                )
                if matched is None:
                    stripped = TITLE_QUALIFIER.sub("", serie_title).strip()
                    if stripped and stripped != serie_title:
                        retry_results = search_fn(tag, stripped)
                        matched, retry_candidates = match_search_results(
                            retry_results,
                            stripped,
                            serie_year,
                            title_key_fn=title_key_fn,
                        )
                        if retry_candidates:
                            candidates = retry_candidates
                if matched is None:
                    if cached_url_error is not None:
                        return {
                            "service": tag,
                            "name": name,
                            "status": "error",
                            "configured": False,
                            "url": str(cached_row.get("url") or "") if isinstance(cached_row, Mapping) else "",
                            "source_url": configured_url,
                            "probed_at": probed_at_iso,
                            "title": str(cached_row.get("title") or "") if isinstance(cached_row, Mapping) else "",
                            "entitlement": (
                                str(cached_row.get("entitlement") or "") if isinstance(cached_row, Mapping) else ""
                            ),
                            "label": str(cached_row.get("label") or "") if isinstance(cached_row, Mapping) else "",
                            "channel": str(cached_row.get("channel") or "") if isinstance(cached_row, Mapping) else "",
                            "error": _sanitize_error(cached_url_error, sanitize_error_fn),
                            "seasons": {},
                            "candidates": candidates,
                        }
                    return {
                        "service": tag,
                        "name": name,
                        "status": "not_found",
                        "configured": False,
                        "url": "",
                        "source_url": configured_url,
                        "probed_at": probed_at_iso,
                        "title": "",
                        "entitlement": "",
                        "label": "",
                        "channel": "",
                        "error": "",
                        "seasons": {},
                        "candidates": candidates,
                    }
                url = matched["url"] or matched["id"]
                probe_show = {"service": tag, "title": url}

            listed = list_titles_fn(probe_show)
        except Exception as err:
            status = "needs_auth" if _is_auth_error(err) else "error"
            return {
                "service": tag,
                "name": name,
                "status": status,
                "configured": configured,
                "url": url,
                "source_url": configured_url,
                "probed_at": probed_at_iso,
                "title": matched["title"] if matched else "",
                "entitlement": matched["entitlement"] if matched else "",
                "label": matched["label"] if matched else "",
                "channel": matched["channel"] if matched else "",
                "error": _sanitize_error(err, sanitize_error_fn),
                "seasons": {},
                "candidates": candidates,
            }

        episodes_by_season = _group_episodes_by_season(listed)

    if not episodes_by_season:
        return {
            "service": tag,
            "name": name,
            "status": "empty",
            "configured": configured,
            "url": url,
            "source_url": configured_url,
            "probed_at": probed_at_iso,
            "title": matched["title"] if matched else "",
            "entitlement": matched["entitlement"] if matched else "",
            "label": matched["label"] if matched else "",
            "channel": matched["channel"] if matched else "",
            "error": "",
            "seasons": {},
            "candidates": candidates,
        }

    prev_seasons = (
        cached_row.get("seasons")
        if (
            not force_tracks
            and isinstance(cached_row, Mapping)
            and cached_row.get("status") == "found"
            and str(cached_row.get("url") or "") == url
            and isinstance(cached_row.get("seasons"), Mapping)
        )
        else None
    )
    cached_probed_at = cached_row.get("probed_at") if isinstance(cached_row, Mapping) else None

    seasons_out: dict[str, dict[str, Any]] = {}
    auth_error = ""
    for season_num in sorted(episodes_by_season):
        eps = episodes_by_season[season_num]
        rep_ep = max(eps, key=_episode_number)
        rep_key = f"S{season_num:02d}E{_episode_number(rep_ep):02d}"
        season_key = str(season_num)

        reused_quality: dict[str, Any] | None = None
        reused_q_ts: str | None = None
        if prev_seasons is not None:
            prev_season = prev_seasons.get(season_key)
            if isinstance(prev_season, Mapping):
                prev_eps = prev_season.get("episodes")
                prev_quality = prev_season.get("quality")
                if (
                    isinstance(prev_quality, Mapping)
                    and not prev_season.get("quality_stale")
                    and isinstance(prev_eps, int)
                    and not isinstance(prev_eps, bool)
                    and prev_eps == len(eps)
                    and prev_season.get("sample_episode") == rep_key
                ):
                    q_ts = _effective_timestamp(
                        prev_season.get("quality_probed_at"),
                        cached_probed_at,
                        cached_checked,
                    )
                    if q_ts is not None and (now_utc - q_ts) < quality_ttl:
                        reused_quality = dict(prev_quality)
                        reused_q_ts = q_ts.isoformat()

        if reused_quality is not None and reused_q_ts is not None:
            seasons_out[season_key] = {
                "episodes": len(eps),
                "sample_episode": rep_key,
                "quality": reused_quality,
                "quality_probed_at": reused_q_ts,
            }
            continue

        quality: dict[str, Any] | None = None
        quality_ts = probed_at_iso
        quality_stale = False
        if not auth_error:
            try:
                parts = list_tracks_fn(probe_show, rep_key)
                if parts:
                    quality = extract_season_quality(
                        parts,
                        ladder=ladder,
                        generate_dv=generate_dv,
                        eq_height_fn=eq_height_fn,
                        climb_fn=climb_fn,
                        track_label_fn=track_label_fn,
                    )
            except Exception as err:
                if _is_auth_error(err):
                    auth_error = _sanitize_error(err, sanitize_error_fn)
                    quality = None
                else:
                    prev_s = prev_seasons.get(season_key) if prev_seasons is not None else None
                    if isinstance(prev_s, Mapping) and isinstance(prev_s.get("quality"), Mapping):
                        quality = dict(prev_s["quality"])
                        prev_q_ts = _effective_timestamp(
                            prev_s.get("quality_probed_at"),
                            cached_probed_at,
                            cached_checked,
                        )
                        quality_ts = prev_q_ts.isoformat() if prev_q_ts is not None else ""
                        quality_stale = True
                    else:
                        quality = None
        season_entry: dict[str, Any] = {
            "episodes": len(eps),
            "sample_episode": rep_key,
            "quality": quality,
        }
        if quality is not None and quality_ts:
            season_entry["quality_probed_at"] = quality_ts
        if quality_stale:
            season_entry["quality_stale"] = True
        seasons_out[season_key] = season_entry

    return {
        "service": tag,
        "name": name,
        "status": "needs_auth" if auth_error else "found",
        "configured": configured,
        "url": url,
        "source_url": configured_url,
        "probed_at": probed_at_iso,
        "title": matched["title"] if matched else "",
        "entitlement": matched["entitlement"] if matched else "",
        "label": matched["label"] if matched else "",
        "channel": matched["channel"] if matched else "",
        "error": auth_error,
        "seasons": seasons_out,
        "candidates": candidates,
    }


def _best_track_from_quality(
    quality: Mapping[str, Any] | None,
    eq_height_fn: Callable[[dict[str, Any]], int],
) -> dict[str, Any] | None:
    if not isinstance(quality, Mapping):
        return None
    raw_tracks = quality.get("tracks")
    if isinstance(raw_tracks, Sequence) and not isinstance(raw_tracks, (str, bytes)):
        valid = [dict(t) for t in raw_tracks if isinstance(t, Mapping)]
        if valid:
            return max(
                valid,
                key=lambda t: (eq_height_fn(t), sources.track_hdr_rank(t), int(t.get("bitrate") or 0)),
            )
    height = int(quality.get("height") or 0)
    width = int(quality.get("width") or 0)
    codec = str(quality.get("codec") or "")
    range_name = str(quality.get("range") or "")
    bitrate = int(quality.get("bitrate") or 0)
    raw_layers = quality.get("layers")
    layers = [str(layer) for layer in raw_layers if layer] if isinstance(raw_layers, (list, tuple)) else []
    if not any((height, width, codec, range_name, layers)):
        return None
    track: dict[str, Any] = {
        "height": height,
        "width": width,
        "codec": codec,
        "range": range_name,
        "bitrate": bitrate,
    }
    if layers:
        track["layers"] = layers
    return track


def _ladder_uses_hybrid(ladder: Mapping[str, Any] | None) -> bool:
    if not isinstance(ladder, Mapping):
        return False
    return any(isinstance(step, Mapping) and step.get("range") == "HYBRID" for step in ladder.get("steps") or ())


def _evaluate_season_quality(
    quality: Mapping[str, Any] | None,
    *,
    ladder: Mapping[str, Any] | None,
    generate_dv: bool,
    eq_height_fn: Callable[[dict[str, Any]], int],
    climb_fn: Callable[[dict[str, Any], list[dict[str, Any]], bool], tuple[int, dict[str, Any]] | None],
    track_label_fn: Callable[[dict[str, Any]], str] | None = None,
) -> tuple[int | None, dict[str, Any] | None, str]:
    if not isinstance(quality, Mapping):
        return None, None, ""
    if isinstance(ladder, Mapping) and ladder.get("steps"):
        raw_tracks = quality.get("tracks")
        if isinstance(raw_tracks, Sequence) and not isinstance(raw_tracks, (str, bytes)) and raw_tracks:
            tracks = [dict(t) for t in raw_tracks if isinstance(t, Mapping)]
            climbed = climb_fn(dict(ladder), [{"video": tracks}], generate_dv)
            if climbed is not None:
                step = int(climbed[0])
                track = dict(climbed[1])
                return step, track, _format_track_label(track, eq_height_fn, track_label_fn)
            best = _best_track_from_quality(quality, eq_height_fn)
            label = str(quality.get("video") or "") or _format_track_label(best, eq_height_fn, track_label_fn)
            return None, best, label
        cached_step = quality.get("step")
        fallback_step = int(cached_step) if isinstance(cached_step, int) and cached_step > 0 else None
        matched_raw = quality.get("matched_track")
        fallback_track = (
            dict(matched_raw) if isinstance(matched_raw, Mapping) else _best_track_from_quality(quality, eq_height_fn)
        )
        label = (
            str(quality.get("matched_video") or "")
            if fallback_step is not None and quality.get("matched_video")
            else str(quality.get("video") or "") or _format_track_label(fallback_track, eq_height_fn, track_label_fn)
        )
        return fallback_step, fallback_track, label

    best = _best_track_from_quality(quality, eq_height_fn)
    label = str(quality.get("video") or "") or _format_track_label(best, eq_height_fn, track_label_fn)
    return None, best, label


def _season_sort_key(season_key: str) -> tuple[int, str]:
    return (int(season_key), season_key) if season_key.isdigit() else (999_999, season_key)


def compute_season_winners(
    service_results: Sequence[Mapping[str, Any]],
    *,
    ladder: Mapping[str, Any] | None,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    eq_height_fn: Callable[[dict[str, Any]], int],
    climb_fn: Callable[[dict[str, Any], list[dict[str, Any]], bool], tuple[int, dict[str, Any]] | None],
    generate_dv_fn: Callable[[str], bool] | None = None,
    only_services: Iterable[str] | None = None,
    track_label_fn: Callable[[dict[str, Any]], str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute the winning service per season using quality-first, then priority ranking."""
    allowed = (
        {str(tag).strip() for tag in only_services if isinstance(tag, str) and tag.strip()}
        if only_services is not None
        else None
    )
    eligible_rows = [
        row
        for row in service_results
        if isinstance(row, Mapping)
        and row.get("status") == "found"
        and isinstance(row.get("seasons"), Mapping)
        and (allowed is None or str(row.get("service") or "") in allowed)
    ]

    needs_hybrid_dv = _ladder_uses_hybrid(ladder) and callable(generate_dv_fn)
    dv_cache: dict[str, bool] = {}

    def _gen_dv(tag: str) -> bool:
        if not needs_hybrid_dv or generate_dv_fn is None:
            return False
        if tag not in dv_cache:
            try:
                dv_cache[tag] = bool(generate_dv_fn(tag))
            except Exception:
                dv_cache[tag] = False
        return dv_cache[tag]

    all_seasons = sorted(
        {str(season_key) for row in eligible_rows for season_key in (row.get("seasons") or {})},
        key=_season_sort_key,
    )

    winners: dict[str, dict[str, Any]] = {}
    for season_key in all_seasons:
        candidates: list[dict[str, Any]] = []
        for row in eligible_rows:
            seasons_map = row.get("seasons")
            if not isinstance(seasons_map, Mapping) or season_key not in seasons_map:
                continue
            season_info = seasons_map[season_key]
            if not isinstance(season_info, Mapping):
                continue
            tag = str(row.get("service") or "")
            quality = season_info.get("quality")
            step, track, video_label = _evaluate_season_quality(
                quality if isinstance(quality, Mapping) else None,
                ladder=ladder,
                generate_dv=_gen_dv(tag),
                eq_height_fn=eq_height_fn,
                climb_fn=climb_fn,
                track_label_fn=track_label_fn,
            )
            audio_label = str(quality.get("audio") or "") if isinstance(quality, Mapping) else ""
            candidates.append(
                {
                    "service": tag,
                    "name": str(row.get("name") or tag),
                    "url": str(row.get("url") or ""),
                    "episodes": int(season_info.get("episodes") or 0),
                    "video": video_label,
                    "audio": audio_label,
                    "step": step,
                    "ladder_step": step,
                    "track": track,
                }
            )
        if not candidates:
            continue

        ranked = sources.rank_candidates(
            candidates,
            ladder=ladder,
            show=show,
            config=config,
            eq_height_fn=eq_height_fn,
        )
        winner = ranked[0]
        if len(ranked) == 1:
            reason = "Only available source"
        else:
            winner_prio = sources.priority_rank(winner["service"], show, config)
            beat_higher_priority = any(
                sources.priority_rank(alt["service"], show, config) < winner_prio for alt in ranked[1:]
            )
            if beat_higher_priority:
                reason = f"Higher quality ({winner['video']})" if winner["video"] else "Higher quality"
            else:
                reason = "Higher priority"

        alternatives = [
            {
                "service": alt["service"],
                "name": alt["name"],
                "url": alt["url"],
                "episodes": alt["episodes"],
                "video": alt["video"],
                "audio": alt["audio"],
                "step": alt["step"],
            }
            for alt in ranked[1:]
        ]
        winners[season_key] = {
            "service": winner["service"],
            "name": winner["name"],
            "url": winner["url"],
            "episodes": winner["episodes"],
            "video": winner["video"],
            "audio": winner["audio"],
            "step": winner["step"],
            "reason": reason,
            "alternatives": alternatives,
        }

    return winners


def sort_service_results(
    service_results: Sequence[Mapping[str, Any]],
    *,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Order service rows: found first (by effective priority), then needs_auth, empty, not_found, error."""
    rows = [dict(row) for row in service_results if isinstance(row, Mapping)]
    rows.sort(
        key=lambda row: (
            STATUS_ORDER.get(str(row.get("status") or ""), len(STATUS_ORDER)),
            sources.priority_rank(str(row.get("service") or ""), show, config),
            str(row.get("name") or row.get("service") or "").casefold(),
            str(row.get("service") or ""),
        )
    )
    return rows


def recompute_availability_view(
    service_results: Sequence[Mapping[str, Any]],
    *,
    ladder: Mapping[str, Any] | None,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    eq_height_fn: Callable[[dict[str, Any]], int],
    climb_fn: Callable[[dict[str, Any], list[dict[str, Any]], bool], tuple[int, dict[str, Any]] | None],
    generate_dv_fn: Callable[[str], bool] | None = None,
    track_label_fn: Callable[[dict[str, Any]], str] | None = None,
) -> dict[str, Any]:
    """Recompute sorted service rows, active ladder steps, winners, and configured winners without probing."""
    attached_tags = {str(src["service"]) for src in sources.series_sources(show) if src.get("service")}
    needs_hybrid_dv = _ladder_uses_hybrid(ladder) and callable(generate_dv_fn)
    dv_cache: dict[str, bool] = {}

    def _gen_dv(tag: str) -> bool:
        if not needs_hybrid_dv or generate_dv_fn is None:
            return False
        if tag not in dv_cache:
            try:
                dv_cache[tag] = bool(generate_dv_fn(tag))
            except Exception:
                dv_cache[tag] = False
        return dv_cache[tag]

    refreshed_rows: list[dict[str, Any]] = []
    for raw in service_results:
        if not isinstance(raw, Mapping):
            continue
        tag = str(raw.get("service") or "")
        row = dict(raw)
        row["configured"] = tag in attached_tags
        raw_seasons = raw.get("seasons")
        if isinstance(raw_seasons, Mapping):
            rebuilt_seasons: dict[str, Any] = {}
            for season_key, season_info in raw_seasons.items():
                if not isinstance(season_info, Mapping):
                    rebuilt_seasons[str(season_key)] = season_info
                    continue
                quality = season_info.get("quality")
                if isinstance(quality, Mapping):
                    step, matched_track, _ = _evaluate_season_quality(
                        quality,
                        ladder=ladder,
                        generate_dv=_gen_dv(tag),
                        eq_height_fn=eq_height_fn,
                        climb_fn=climb_fn,
                        track_label_fn=track_label_fn,
                    )
                    updated_quality = {
                        **dict(quality),
                        "step": step,
                        "matched_track": _compact_video_track(matched_track)
                        if step is not None and matched_track is not None
                        else None,
                        "matched_video": _format_track_label(matched_track, eq_height_fn, track_label_fn)
                        if step is not None and matched_track is not None
                        else "",
                    }
                    rebuilt_seasons[str(season_key)] = {**dict(season_info), "quality": updated_quality}
                else:
                    rebuilt_seasons[str(season_key)] = dict(season_info)
            row["seasons"] = rebuilt_seasons
        refreshed_rows.append(row)

    sorted_rows = sort_service_results(refreshed_rows, show=show, config=config)
    winners = compute_season_winners(
        sorted_rows,
        ladder=ladder,
        show=show,
        config=config,
        eq_height_fn=eq_height_fn,
        climb_fn=climb_fn,
        generate_dv_fn=generate_dv_fn,
        track_label_fn=track_label_fn,
    )
    configured_winners = (
        compute_season_winners(
            sorted_rows,
            ladder=ladder,
            show=show,
            config=config,
            eq_height_fn=eq_height_fn,
            climb_fn=climb_fn,
            generate_dv_fn=generate_dv_fn,
            only_services=attached_tags,
            track_label_fn=track_label_fn,
        )
        if attached_tags
        else {}
    )
    return {
        "services": sorted_rows,
        "winners": winners,
        "configured_winners": configured_winners,
        "ladder": str(ladder.get("name") or "") if isinstance(ladder, Mapping) else "",
        "priority": sources.effective_service_priority(show, config),
    }


def probe_series_availability(
    services: Sequence[Mapping[str, Any]],
    serie: Mapping[str, Any],
    *,
    show: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    ladder: Mapping[str, Any] | None = None,
    search_fn: Callable[[str, str], Sequence[Mapping[str, Any]]],
    list_titles_fn: Callable[[dict[str, Any]], Sequence[Mapping[str, Any]]],
    list_tracks_fn: Callable[[dict[str, Any], str], Sequence[Mapping[str, Any]]],
    title_key_fn: Callable[[str], str],
    eq_height_fn: Callable[[dict[str, Any]], int],
    climb_fn: Callable[[dict[str, Any], list[dict[str, Any]], bool], tuple[int, dict[str, Any]] | None],
    track_label_fn: Callable[[dict[str, Any]], str],
    generate_dv_fn: Callable[[str], bool] | None = None,
    sanitize_error_fn: Callable[[Exception], str] | None = None,
    service_name_fn: Callable[[Mapping[str, Any]], str] | None = None,
    max_workers: int = 4,
    run_in_context: Callable[[Callable[[], dict[str, Any]]], dict[str, Any]] | None = None,
    cached_rows: Mapping[str, Mapping[str, Any]] | None = None,
    cached_checked: str | None = None,
    force_tracks: bool = False,
    force_tracks_by_service: Mapping[str, bool] | None = None,
    quality_ttl: timedelta = timedelta(days=DEFAULT_QUALITY_TTL_DAYS),
    now: datetime | None = None,
) -> dict[str, Any]:
    """Probe configured services in parallel and compute sorted rows plus per-season winners."""
    existing_by_tag = attached_source_by_service(sources.series_sources(show))
    needs_hybrid_dv = _ladder_uses_hybrid(ladder) and callable(generate_dv_fn)
    probe_now = _coerce_utc(now)

    def _probe_one(svc: Mapping[str, Any]) -> dict[str, Any]:
        def _call() -> dict[str, Any]:
            tag = str(svc.get("tag") or "").strip()
            gen_dv = False
            if needs_hybrid_dv and generate_dv_fn is not None:
                try:
                    gen_dv = bool(generate_dv_fn(tag))
                except Exception:
                    gen_dv = False
            svc_force_tracks = bool(
                force_tracks or (force_tracks_by_service.get(tag) if force_tracks_by_service else False)
            )
            return probe_service_availability(
                svc,
                serie,
                show=show,
                existing_source=existing_by_tag.get(tag),
                ladder=ladder,
                generate_dv=gen_dv,
                search_fn=search_fn,
                list_titles_fn=list_titles_fn,
                list_tracks_fn=list_tracks_fn,
                title_key_fn=title_key_fn,
                eq_height_fn=eq_height_fn,
                climb_fn=climb_fn,
                track_label_fn=track_label_fn,
                sanitize_error_fn=sanitize_error_fn,
                service_name_fn=service_name_fn,
                cached_row=cached_rows.get(tag) if cached_rows else None,
                cached_checked=cached_checked,
                force_tracks=svc_force_tracks,
                quality_ttl=quality_ttl,
                now=probe_now,
            )

        return run_in_context(_call) if run_in_context is not None else _call()

    rows: list[dict[str, Any]]
    if not services:
        rows = []
    else:
        worker_count = min(max(1, max_workers), max(1, len(services)))
        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="downstream-avail") as pool:
            rows = list(pool.map(_probe_one, services))

    view = recompute_availability_view(
        rows,
        ladder=ladder,
        show=show,
        config=config,
        eq_height_fn=eq_height_fn,
        climb_fn=climb_fn,
        generate_dv_fn=generate_dv_fn,
        track_label_fn=track_label_fn,
    )
    return {
        "tvdb_id": serie.get("tvdbId"),
        "title": str(serie.get("title") or ""),
        "year": serie.get("year"),
        "configured_services": sorted(str(s.get("tag") or "").strip() for s in services if s.get("tag")),
        **view,
    }

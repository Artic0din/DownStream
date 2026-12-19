"""Multi-service availability probing and dynamic per-season winner calculation."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote, urlparse

from downstream.web import eligibility, options, profiles, quality, sources, sync

_log = logging.getLogger(__name__)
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


CachedRows = Mapping[str, Any] | Sequence[Mapping[str, Any]]
RowsByAdapter = dict[str, list[dict[str, Any]]]


def _rows(value: CachedRows | None) -> list[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, Sequence):
        return [row for row in value if isinstance(row, Mapping)]
    return []


def offer_key(row: Mapping[str, Any]) -> tuple[str, str, str]:
    return sources.listing_key(row)


def _by_adapter(rows: Sequence[Mapping[str, Any]]) -> RowsByAdapter:
    grouped: RowsByAdapter = {}
    seen = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        tag = str(row.get("service") or "").strip()
        if (
            row.get("status") == "found"
            and not row.get("display_service")
            and (display := sources.display_service_for(tag, row))
        ):
            row = {**row, "display_service": display.tag, "name": display.name}
        key = offer_key(row)
        if tag and key not in seen:
            grouped.setdefault(tag, []).append(dict(row))
            seen.add(key)
    return grouped


@dataclass(frozen=True)
class AvailabilityRefreshPlan:
    """Partition of target services into those to probe vs keep from cache."""

    to_probe: tuple[dict[str, Any], ...]
    kept_rows: RowsByAdapter
    cached_rows_for_delta: RowsByAdapter
    force_tracks_by_service: dict[str, bool]
    removed_tags: tuple[str, ...]

    @property
    def is_cache_hit(self) -> bool:
        return not self.to_probe


def probe_failed(row: Mapping[str, Any]) -> bool:
    return (
        row.get("status") in ("error", "needs_auth")
        or bool(row.get("probe_failed"))
        or any(season.get("quality_stale") for season in (row.get("seasons") or {}).values())
    )


def _turned_off(ladder: Mapping[str, Any] | None, show: Mapping[str, Any] | None, tag: str) -> bool:
    """Whether the series is Off and not attached to ``tag``, so the default profile there can't pick its winner."""
    own = show or {}
    return bool(
        not ladder
        and own.get("ladder")
        and not own.get("season_ladders")
        and all(src["service"] != tag for src in sources.series_sources(own))
    )


def _lacks_samples(
    row: Mapping[str, Any],
    ladder: Mapping[str, Any] | None,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
) -> bool:
    """Whether a profile decides a season that was cached without the tracks it scores.

    A failed check waits for its normal retry, so an outage can't cause a probe on every page view.
    """
    tag = str(row.get("service") or "")
    seasons = row.get("seasons")
    if row.get("status") != "found" or row.get("probe_failed") or not isinstance(seasons, Mapping):
        return False
    return not _turned_off(ladder, show, tag) and any(
        isinstance(season, Mapping)
        and isinstance(season.get("quality"), Mapping)
        and "sample_parts" not in season["quality"]
        and not season.get("quality_stale")
        and _season_estimate(_season_ladder(ladder, show, config, key), show, config, key, tag, ())
        for key, season in seasons.items()
    )


def plan_availability_refresh(
    target_services: Sequence[Mapping[str, Any]],
    service_signatures: Mapping[str, str],
    cached_entry: Mapping[str, Any] | None,
    *,
    auth_status: Mapping[str, Mapping[str, Any]] | None = None,
    config: Mapping[str, Any] | None = None,
    force_refresh: bool = False,
    only_services: Sequence[str] | None = None,
    partial: bool = False,
    show: Mapping[str, Any] | None = None,
    ladder: Mapping[str, Any] | None = None,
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
    cached_by_tag: RowsByAdapter = {}
    has_per_service_sigs = False
    cached_sigs: Mapping[str, Any] = {}
    legacy_sig_mismatch = False
    if isinstance(cached_entry, Mapping):
        entry_checked = cached_entry.get("checked")
        raw_services = cached_entry.get("services")
        if isinstance(raw_services, list):
            cached_by_tag = _by_adapter(raw_services)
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
        return legacy_sig_mismatch or bool(
            cached_entry
            and legacy_probe_signature
            and cached_entry.get("probe_signature") == legacy_probe_signature
            and sources.display_services_for_adapter(tag)
        )

    only_set = (
        {str(tag).strip() for tag in only_services if isinstance(tag, str) and tag.strip()} if only_services else set()
    )

    to_probe: list[dict[str, Any]] = []
    kept_rows: RowsByAdapter = {}
    cached_rows_for_delta: RowsByAdapter = {}
    force_tracks_by_service: dict[str, bool] = {}

    auth_map = auth_status if isinstance(auth_status, Mapping) else {}
    for svc in targets:
        tag = svc["tag"]
        rows = cached_by_tag.get(tag, [])
        if only_set and tag not in only_set:
            if rows:
                kept_rows[tag] = rows
            continue

        force = force_refresh or not rows or _sig_changed(tag)
        expired = False
        failed = False
        for row in rows:
            row_ts = _effective_timestamp(row.get("probed_at"), entry_checked)
            if row.get("status") == "needs_auth":
                info = sync.probe_authentication(tag, auth_map, config)
                validated = _parse_utc_timestamp(info.get("validated_at"))
                if validated is not None and (row_ts is None or validated > row_ts):
                    force = True
            if row_ts is None or now_utc - row_ts >= service_ttl:
                expired = True
            if (partial and probe_failed(row)) or _lacks_samples(row, ladder, show, config):
                failed = True
        if not ((only_set and not partial) or force or expired or failed):
            kept_rows[tag] = rows
            continue
        to_probe.append(svc)
        force_tracks_by_service[tag] = force
        # A newly attached URL changes the signature. Keep its catalog identity, never stale quality.
        if force and any(row.get("display_service") or row.get("catalog") for row in rows):
            cached_rows_for_delta[tag] = [{**row, "seasons": {}} for row in rows]
        elif rows and not force:
            cached_rows_for_delta[tag] = rows

    return AvailabilityRefreshPlan(
        to_probe=tuple(to_probe),
        kept_rows=kept_rows,
        cached_rows_for_delta=cached_rows_for_delta,
        force_tracks_by_service=force_tracks_by_service,
        removed_tags=removed_tags,
    )


def _keep_episode_quality(row: dict, previous: Mapping | None) -> dict:
    """Keep checked quality for episodes still listed. Always use the new access evidence."""
    if not previous or row.get("status") != "found" or not row.get("seasons"):
        return row
    seasons = dict(row.get("seasons") or {})
    for key, season in seasons.items():
        old = (previous.get("seasons") or {}).get(key) or {}
        if not old.get("verified") or not isinstance(season, Mapping):
            continue
        checked = {
            code: label
            for code, label in old["verified"].items()
            if (season.get("access") or {}).get(code) == "eligible"
        }
        if checked:
            seasons[key] = {**season, "verified": checked}
    return {**row, "seasons": seasons}


def merge_availability_cache_entry(
    existing: Mapping[str, Any] | None,
    *,
    probed_rows: Sequence[Mapping[str, Any]],
    kept_rows: Mapping[str, CachedRows] | None = None,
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
    existing_rows: RowsByAdapter = {}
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
            existing_rows = _by_adapter(raw_services)
            for group in existing_rows.values():
                for row in group:
                    row_ts = _parse_utc_timestamp(row.get("probed_at"))
                    eff_ts = _effective_timestamp(row.get("probed_at"), existing_checked)
                    if eff_ts is not None and (row_ts is None or eff_ts < row_ts):
                        row["probed_at"] = eff_ts.isoformat()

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
            if existing.get("probe_signature") == legacy_probe_signature and sources.display_services_for_adapter(tag):
                continue
            if tag in current_tag_set and tag not in existing_sigs and tag in service_signatures:
                existing_sigs[tag] = str(service_signatures[tag])

    probed_by_tag = _by_adapter(probed_rows)
    kept_by_tag = _by_adapter(
        [
            {**row, "service": row.get("service") or tag}
            for tag, group in (kept_rows or {}).items()
            for row in _rows(group)
        ]
    )

    merged_rows: RowsByAdapter = {}
    merged_sigs: dict[str, str] = {}
    merged_started: dict[str, int] = {}
    any_probed_accepted = False

    for tag in expected_tags:
        previous = existing_rows.get(tag)
        prev_started = existing_started.get(tag, existing_top_started if previous is not None else 0)
        prev_sig = existing_sigs.get(tag)

        if tag in probed_by_tag:
            incoming = probed_by_tag[tag]
            is_older_than_existing = (
                previous is not None and probe_started > 0 and probe_started < prev_started <= effective_now_ns
            )
            kept_previous = False
            if previous and prev_sig is not None and prev_sig == service_signatures.get(tag):
                found = {offer_key(row): row for row in previous if row.get("status") == "found"}
                kept_previous = all(row.get("status") == "error" and offer_key(row) in found for row in incoming)
                incoming = [
                    {**found[offer_key(row)], "probe_failed": True}
                    if row.get("status") == "error" and offer_key(row) in found
                    else _keep_episode_quality(row, found.get(offer_key(row)))
                    for row in incoming
                ]
            if is_older_than_existing or kept_previous:
                assert previous is not None
                merged_rows[tag] = previous if is_older_than_existing else incoming
                if prev_sig is not None:
                    merged_sigs[tag] = prev_sig
                if prev_started > 0:
                    merged_started[tag] = prev_started
            else:
                merged_rows[tag] = incoming
                if tag in service_signatures:
                    merged_sigs[tag] = str(service_signatures[tag])
                if probe_started > 0:
                    merged_started[tag] = probe_started
                any_probed_accepted = True
        elif previous is not None:
            merged_rows[tag] = previous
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
        "services": [row for tag in present_tags for row in merged_rows[tag]],
    }


_display_name = eligibility.display_name


def configured_services(
    all_services: Sequence[Mapping[str, Any]],
    *,
    config: Mapping[str, Any] | None,
    cookie_files: Mapping[str, Sequence[Mapping[str, Any]]] | None,
    auth_status: Mapping[str, Mapping[str, Any]] | None,
    auth_profiles: Mapping[str, Sequence[object]] | Iterable[str] | None = None,
    used_services: Iterable[str] | None = None,
    country: str = "",
    extra_services: Iterable[str] = (),
    service_name_fn: Callable[[Mapping[str, Any]], str] | None = None,
) -> list[dict[str, Any]]:
    """Select installed services eligible for live availability probing, ordered by global priority."""
    return eligibility.eligible_services(
        all_services,
        config=config,
        cookie_files=cookie_files,
        auth_profiles=auth_profiles,
        auth_status=auth_status,
        used_services=used_services,
        country=country,
        extra_services=extra_services,
        include_service_defaults=True,
        require_explicit_search=True,
        service_name_fn=service_name_fn,
        order="priority",
    )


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
    candidate = {
        "id": str(result.get("id") or ""),
        "title": str(result.get("title") or ""),
        "url": str(result.get("url") or ""),
        "label": str(result.get("label") or ""),
        "entitlement": str(result.get("entitlement") or ""),
        "channel": str(result.get("channel") or ""),
    }
    catalog = result.get("catalog")
    if isinstance(catalog, str) and catalog.strip():
        candidate["catalog"] = catalog.strip()
    return candidate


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


def extract_season_quality(
    parts: Sequence[Mapping[str, Any]],
    *,
    ladder: Mapping[str, Any] | None,
    generate_dv: bool = False,
) -> dict[str, Any]:
    """Summarize best video/audio quality, matched ladder step, and compact video tracks for a season."""
    return quality.extract_season_quality(parts, ladder=ladder, generate_dv=generate_dv)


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


def episode_titles(episodes: Iterable[Mapping[str, Any]]) -> list[str]:
    return [name for ep in episodes if isinstance(name := ep.get("name"), str) and name.strip()]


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
    service_info: Mapping[str, Any], serie: Mapping[str, Any], **kwargs: Any
) -> dict[str, Any]:
    """Single-row interface for callers that only need the first match."""
    return probe_service_availability_rows(service_info, serie, **kwargs)[0]


def _apple_locator(value: str) -> str:
    # Storefront, language, and slug may differ between a saved Apple URL and today's search result.
    suffix = value.partition("?")[0].partition("#")[0].rstrip("/").rsplit("/", 1)[-1]
    return suffix if suffix.startswith("umc.cmc.") else value


def probe_service_availability_rows(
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
    sanitize_error_fn: Callable[[Exception], str] | None = None,
    service_name_fn: Callable[[Mapping[str, Any]], str] | None = None,
    cached_row: CachedRows | None = None,
    discover: bool = False,
    known_listings: frozenset[tuple[str, str, str]] = frozenset(),
    cached_checked: str | None = None,
    force_tracks: bool = False,
    quality_ttl: timedelta = timedelta(days=DEFAULT_QUALITY_TTL_DAYS),
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Match and probe each catalog separately, even when two offers share a URL."""
    tag = str(service_info.get("tag") or "").strip()
    name = _display_name(service_info, service_name_fn)
    attached = dict(existing_source) if isinstance(existing_source, Mapping) else _existing_source_for(tag, show)
    configured = bool(attached and attached.get("title"))
    configured_url = str(attached["title"]) if configured and attached is not None else ""
    now_utc = _coerce_utc(now)
    probed_at_iso = now_utc.isoformat()

    base: dict[str, Any] = {
        "service": tag,
        "name": name,
        "status": "not_found",
        "configured": configured,
        "url": configured_url,
        "source_url": configured_url,
        "probed_at": probed_at_iso,
        "title": "",
        "entitlement": "",
        "label": "",
        "channel": "",
        "error": "",
        "seasons": {},
        "candidates": [],
    }
    displays = sources.display_services_for_adapter(tag)
    cached = [r for r in _rows(cached_row) if r.get("url") and (not configured or r["url"] == configured_url)]
    details: dict[tuple[str, str], dict[str, Any]] = {}
    title = str(serie.get("title") or "").strip()

    def failure(err: Exception) -> dict[str, Any]:
        return {
            "status": "needs_auth" if _is_auth_error(err) else "error",
            "error": _sanitize_error(err, sanitize_error_fn),
        }

    def cached_display(row: Mapping[str, Any]) -> sources.DisplayService | None:
        return next(
            (ds for ds in displays if ds.tag == row.get("display_service")), sources.display_service_for(tag, row)
        )

    def failed_rows(problem: dict) -> list[dict]:
        if not displays or not cached:
            return [{**base, **problem}]
        return [{**row, **base, **problem, "url": row["url"], "name": row.get("name") or name} for row in cached]

    if service_info.get("_needs_auth"):
        return failed_rows({"status": "needs_auth", "error": "Sign in required"})

    def probe(url: str, match: Mapping[str, Any], candidates: list, display: sources.DisplayService | None) -> dict:
        catalog = (
            sources.offer_catalog(tag, display)
            if match
            else ((attached or {}).get("service_options") or {}).get("--catalog", "")
        )
        key = (url, catalog)
        if key not in details:
            probe_show = {**(attached or {}), "service": tag, "title": url}
            if catalog:
                probe_show["service_options"] = {
                    **(probe_show.get("service_options") or {}),
                    **sources.catalog_service_options(tag, catalog),
                }
            previous = next(
                (r for r in cached if r["url"] == url and r.get("status") == "found" and cached_display(r) == display),
                None,
            )
            try:
                episodes = _group_episodes_by_season(list_titles_fn(probe_show))
            except Exception as err:
                details[key] = failure(err)
            else:
                details[key] = _probe_seasons(
                    episodes,
                    probe_show,
                    list_tracks_fn,
                    ladder=ladder,
                    generate_dv=generate_dv,
                    sanitize_error_fn=sanitize_error_fn,
                    cached_row=None if force_tracks else previous,
                    cached_checked=cached_checked,
                    now_utc=now_utc,
                    quality_ttl=quality_ttl,
                )
        row = {**base, **details[key], "url": url, "candidates": candidates, "match": "confident"}
        for field in ("title", "entitlement", "label", "channel"):
            row[field] = str(match.get(field) or "")
        if catalog:
            row["catalog"] = catalog
        if display:
            row.update(display_service=display.tag, name=display.name)
        row["listing_id"] = sources.listing_id(row)
        return row

    def reprobe(row: Mapping[str, Any]) -> dict:
        candidates = [_clean_candidate(c) for c in _rows(row.get("candidates"))]
        refreshed = probe(str(row["url"]), row, candidates, cached_display(row))
        if refreshed.get("display_service") and row.get("display_service") and row.get("name"):
            refreshed["name"] = row["name"]
        return refreshed

    stripped = TITLE_QUALIFIER.sub("", title).strip()
    queries = [title, stripped] if stripped and stripped != title else [title]
    if configured and (attached.get("service_options") or {}).get("--catalog"):
        return [
            probe(
                configured_url,
                {},
                [],
                sources.display_service_for(tag, {"catalog": attached["service_options"]["--catalog"]}),
            )
        ]
    if configured and displays:
        # Search first so managed series discover newly bought or lapsed catalogs; keep cached rows on outage or miss.
        locator = _apple_locator(configured_url)
        matches = []
        for query in queries if title else ():
            try:
                results = search_fn(tag, query)
            except Exception as err:
                _log.warning(
                    "Availability catalog discovery failed for %s (%s): %s",
                    tag,
                    query,
                    _sanitize_error(err, sanitize_error_fn),
                )
                break
            matches = [
                r
                for r in results
                if isinstance(r, Mapping)
                and any(_apple_locator(str(r.get(field) or "")) == locator for field in ("url", "id"))
            ]
            if matches:
                break
        if matches:
            return [
                probe(configured_url, _clean_candidate(bucket[0]), [], display)
                for display, bucket in sources.partition_search_results(tag, matches)
            ]
        if any(cached_display(r) or r.get("catalog") for r in cached):
            return [reprobe(r) for r in cached]
    if configured:
        return [probe(configured_url, {}, [], None)]

    cached_error = None
    if not displays and not force_tracks and not discover:
        rows = [reprobe(r) for r in cached if r.get("status") == "found"]
        if rows and all(row["status"] == "found" for row in rows):
            return rows
        if auth := next((r for r in rows if r["status"] == "needs_auth"), None):
            return [auth]
        cached_error = next((r for r in rows if r["status"] == "error"), None)

    for query in queries:
        try:
            results = search_fn(tag, query)
        except Exception as err:
            return failed_rows(failure(err))
        rows = []
        suggestions = []
        for display, bucket in sources.partition_search_results(tag, results):
            match, candidates = match_search_results(bucket, query, serie.get("year"), title_key_fn=title_key_fn)
            suggestions.extend(candidates)
            if match:
                editions = {}
                for raw in bucket:
                    if str(raw.get("type") or "").lower() in ("movie", "film", "episode"):
                        continue
                    result, _ = match_search_results([raw], query, serie.get("year"), title_key_fn=title_key_fn)
                    if result:
                        editions[result["url"] or result["id"]] = (result, _result_year(raw))
                year = _parse_year_value(serie.get("year"))
                exact = [url for url, (_, y) in editions.items() if year and year == y]
                catalog = sources.offer_catalog(tag, display)
                if any((tag, catalog, url) in known_listings for url in editions):
                    # A correction disambiguates this catalog, never its siblings.
                    continue
                if len(editions) > 1 and len(exact) != 1:
                    rows.append(
                        {
                            **base,
                            "status": "ambiguous",
                            "match": "needs_confirmation",
                            "candidates": candidates,
                            "catalog": sources.offer_catalog(tag, display),
                            **({"display_service": display.tag, "name": display.name} if display else {}),
                        }
                    )
                elif editions:
                    url = exact[0] if exact else next(iter(editions))
                    rows.append(probe(url, editions[url][0], candidates, display))
        if rows:
            return rows
        if suggestions:
            base["candidates"] = suggestions[:MAX_CANDIDATES]
    return [cached_error or base]


def _episodes_by_number(episodes: Sequence[Mapping[str, Any]]) -> dict[int, list[Mapping[str, Any]]]:
    groups: dict[int, list[Mapping[str, Any]]] = {}
    for ep in episodes:
        if (number := _episode_number(ep)) > 0:
            groups.setdefault(number, []).append(ep)
    return groups


def _probe_seasons(
    episodes_by_season: dict[int, list[Mapping[str, Any]]],
    probe_show: dict[str, Any],
    list_tracks_fn: Callable[[dict[str, Any], str], Sequence[Mapping[str, Any]]],
    *,
    ladder: Mapping[str, Any] | None,
    generate_dv: bool,
    sanitize_error_fn: Callable[[Exception], str] | None,
    cached_row: Mapping[str, Any] | None,
    cached_checked: str | None,
    now_utc: datetime,
    quality_ttl: timedelta,
) -> dict[str, Any]:
    if not episodes_by_season:
        return {"status": "empty"}
    probed_at_iso = now_utc.isoformat()
    prev_seasons = cached_row.get("seasons") if cached_row else None
    if not isinstance(prev_seasons, Mapping):
        prev_seasons = None
    cached_probed_at = cached_row.get("probed_at") if isinstance(cached_row, Mapping) else None

    seasons_out: dict[str, dict[str, Any]] = {}
    auth_error = ""
    track_failed = False
    for season_num in sorted(episodes_by_season):
        eps = episodes_by_season[season_num]
        rep_ep = max(eps, key=_episode_number)
        rep_key = f"S{season_num:02d}E{_episode_number(rep_ep):02d}"
        season_key = str(season_num)
        groups = _episodes_by_number(eps)
        coverage = {
            "episodes": len(eps),
            "episode_titles": episode_titles(eps),
            "access": {
                f"S{season_num:02d}E{number:02d}": sources.episode_access(group) for number, group in groups.items()
            },
            "sample_episode": rep_key,
        }

        reused_quality: dict[str, Any] | None = None
        reused_q_ts: str | None = None
        if prev_seasons is not None:
            prev_season = prev_seasons.get(season_key)
            if isinstance(prev_season, Mapping):
                prev_eps = prev_season.get("episodes")
                prev_quality = prev_season.get("quality")
                if (
                    isinstance(prev_quality, Mapping)
                    and "sample_parts" in prev_quality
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
                **coverage,
                "quality": reused_quality,
                "quality_probed_at": reused_q_ts,
            }
            continue

        season_quality: dict[str, Any] | None = None
        quality_ts = probed_at_iso
        quality_stale = False
        if not auth_error:
            try:
                parts = list_tracks_fn(probe_show, rep_key)
                if parts:
                    if sample := groups.get(_episode_number(rep_ep)):
                        coverage["access"][rep_key] = sources.checked_episode_access(sample, parts)
                    season_quality = extract_season_quality(
                        parts,
                        ladder=ladder,
                        generate_dv=generate_dv,
                    )
                    # Always kept: the probe can't see a profile that is set on a source or service.
                    season_quality["sample_parts"] = profiles.sample_parts(parts)
            except Exception as err:
                track_failed = True
                if _is_auth_error(err):
                    auth_error = _sanitize_error(err, sanitize_error_fn)
                    season_quality = None
                else:
                    prev_s = prev_seasons.get(season_key) if prev_seasons is not None else None
                    if isinstance(prev_s, Mapping) and isinstance(prev_s.get("quality"), Mapping):
                        season_quality = dict(prev_s["quality"])
                        prev_q_ts = _effective_timestamp(
                            prev_s.get("quality_probed_at"),
                            cached_probed_at,
                            cached_checked,
                        )
                        quality_ts = prev_q_ts.isoformat() if prev_q_ts is not None else ""
                        quality_stale = True
                    else:
                        season_quality = None
        season_entry: dict[str, Any] = {
            **coverage,
            "quality": season_quality,
        }
        if season_quality is not None and quality_ts:
            season_entry["quality_probed_at"] = quality_ts
        if quality_stale:
            season_entry["quality_stale"] = True
        seasons_out[season_key] = season_entry

    return {
        "status": "needs_auth" if auth_error else "found",
        "error": auth_error,
        **({"probe_failed": True} if track_failed else {}),
        "seasons": seasons_out,
    }


def _text(value: object) -> bool:
    return value is None or isinstance(value, str)


def _flag(value: object) -> bool:
    return value is None or isinstance(value, bool)


def _number(value: object) -> bool:
    # The bounds also refuse NaN, infinity and integers too large for a float.
    return value is None or (isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e12)


# Text that int() can always read digits from, such as "5.1.4".
_CHANNELS = re.compile(r"[ -~]{0,32}")
_SEASON_NUMBER = re.compile(r"\d{1,9}")

# The types the probe writes for each cached field that winners and the view read. Other fields pass through.
_TRACK: dict[str, Any] = {
    **dict.fromkeys(("height", "width", "bitrate"), _number),
    **dict.fromkeys(("codec", "range", "language"), _text),
    **dict.fromkeys(("atmos", "is_original", "is_original_lang", "descriptive", "hdr10_base", "hdr10plus"), _flag),
    **dict.fromkeys(("forced", "sdh", "cc"), _flag),
    "channels": lambda value: _number(value) or (isinstance(value, str) and bool(_CHANNELS.fullmatch(value))),
    "layers": [_text],
}
_ACCESS = {"availability": {"access": _text, "paid": _flag}}
_QUALITY = {
    **_TRACK,
    **dict.fromkeys(("video", "audio", "matched_video"), _text),
    "step": _number,
    "tracks": [_TRACK],
    "matched_track": lambda value: value is None or _well_formed(value, _TRACK),
    "sample_parts": [{"video": [_TRACK], "audio": [_TRACK], "subtitles": [_TRACK], "title": _ACCESS, **_ACCESS}],
}
_SEASON = {
    "episodes": _number,
    "episode_titles": [lambda value: isinstance(value, str)],
    "quality_stale": _flag,
    "access": lambda value: isinstance(value, Mapping) and all(map(_text, value.values())),
    "quality": lambda value: value is None or _well_formed(value, _QUALITY),
}
_SERVICE_ROW = {
    **dict.fromkeys(("service", "display_service", "name", "status", "match", "url", "title", "catalog"), _text),
    "probe_failed": _flag,
    "service_options": {"--catalog": _text},
}


def _well_formed(value: Any, shape: Any) -> bool:
    """Whether every field of ``shape`` that ``value`` has is the right type."""
    if isinstance(shape, dict):
        return isinstance(value, Mapping) and all(_well_formed(value[k], shape[k]) for k in shape if k in value)
    if isinstance(shape, list):
        return isinstance(value, (list, tuple)) and all(_well_formed(item, shape[0]) for item in value)
    return shape(value)


def _read_cached_row(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """Copy a cached row without its malformed seasons, or None when the service itself is malformed.

    A malformed piece drops its whole season, because what is left could still win on half the evidence.
    """
    if not row.get("service") or not _well_formed(row, _SERVICE_ROW):
        return None
    if "seasons" not in row:
        return dict(row)
    seasons = row["seasons"] if isinstance(row["seasons"], Mapping) else {}
    return {
        **row,
        "seasons": {
            str(key): season
            for key, season in seasons.items()
            if _SEASON_NUMBER.fullmatch(str(key)) and _well_formed(season, _SEASON)
        },
    }


def _season_estimate(
    ladder: Mapping[str, Any] | None,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    season: str,
    tag: str,
    evidence: Sequence[Mapping[str, Any]],
) -> profiles.Decision | None:
    if ladder and "profile" not in ladder:
        return None
    if _turned_off(ladder, show, tag):
        evidence = ()
    page = next((src for src in sources.series_sources(show) if src["service"] == tag), {"service": tag})
    if str(season).isdigit():
        page = sync.season_page(page, int(season))
    ladder = ladder or sync.ladder_of(page, dict(config or {}))
    if not ladder or "profile" not in ladder:
        return None
    page = sync.profile_page(page, dict(ladder), dict(config or {}))
    req = options.resolve_dl_params({}, tag, options.config_flag_layers(config, tag, page))
    return profiles.select(ladder, tag, evidence, req, sync.profile_source(page, dict(config or {})))


def _season_ladder(
    ladder: Mapping[str, Any] | None, show: Mapping[str, Any] | None, config: Mapping[str, Any] | None, season: str
) -> Mapping[str, Any] | None:
    if override := ((show or {}).get("season_ladders") or {}).get(str(season)):
        ladder = next((l for l in (config or {}).get("quality_ladders", ()) if l["name"] == override), None)
    if ladder and "profile" in ladder and "_rules" not in ladder:
        return profiles.resolve(dict(ladder), config or {})
    return ladder


def compute_season_winners(
    service_results: Sequence[Mapping[str, Any]],
    *,
    ladder: Mapping[str, Any] | None,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    generate_dv_fn: Callable[[str], bool] | None = None,
    only_services: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute the winning service per season using quality-first, then priority ranking."""
    allowed = (
        {str(tag).strip() for tag in only_services if isinstance(tag, str) and tag.strip()}
        if only_services is not None
        else None
    )
    rows = [
        row
        for row in service_results
        if isinstance(row, Mapping)
        and row.get("status") == "found"
        and (allowed is None or str(row.get("service") or "") in allowed)
    ]
    return _evaluate_rows(rows, ladder, show, config, generate_dv_fn, None)[1]


def _winner(ranked: list[dict[str, Any]], priorities: dict[str, int]) -> dict[str, Any]:
    winner = ranked[0]
    if len(ranked) == 1:
        reason = "Only available source"
    else:
        winner_prio = priorities[winner["service"]]
        beat_higher_priority = any(priorities[alt["service"]] < winner_prio for alt in ranked[1:])
        if beat_higher_priority:
            reason = f"Higher quality ({winner['video']})" if winner["video"] else "Higher quality"
        else:
            reason = "Higher priority"

    alternatives = [
        {
            "service": alt["service"],
            "display_service": alt["display_service"],
            "name": alt["name"],
            "url": alt["url"],
            "episodes": alt["episodes"],
            "video": alt["video"],
            "audio": alt["audio"],
            "step": alt["step"],
        }
        for alt in ranked[1:]
    ]
    return {
        "service": winner["service"],
        "display_service": winner["display_service"],
        "name": winner["name"],
        "url": winner["url"],
        "episodes": winner["episodes"],
        "video": winner["video"],
        "audio": winner["audio"],
        "step": winner["step"],
        "reason": "Season estimate" if winner.get("decision") else reason,
        **({"estimate": winner["decision"]} if winner.get("decision") else {}),
        "alternatives": alternatives,
    }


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
            str(row.get("service") or ""),
            bool(row.get("display_service")),
            str(row.get("name") or "").casefold(),
        )
    )
    return rows


def recompute_availability_view(
    service_results: Sequence[Mapping[str, Any]],
    *,
    ladder: Mapping[str, Any] | None,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    generate_dv_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Recompute sorted service rows, active ladder steps, winners, and configured winners without probing."""
    attached_tags = {str(src["service"]) for src in sources.series_sources(show) if src.get("service")}
    rows = sort_service_results(service_results, show=show, config=config)
    sorted_rows, winners, configured_winners = _evaluate_rows(rows, ladder, show, config, generate_dv_fn, attached_tags)
    return {
        "services": sorted_rows,
        "winners": winners,
        "configured_winners": configured_winners,
        "ladder": str(ladder.get("name") or "") if isinstance(ladder, Mapping) else "",
        "priority": sources.effective_service_priority(show, config),
    }


def _evaluate_rows(
    service_results: Sequence[Mapping[str, Any]],
    ladder: Mapping[str, Any] | None,
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    generate_dv_fn: Callable[[str], bool] | None,
    attached_tags: set[str] | None,
) -> tuple[list[dict], dict[str, dict], dict[str, dict]]:
    candidates: dict[str, list[dict]] = {}
    priorities: dict[str, int] = {}
    ladders: dict[str, Mapping[str, Any] | None] = {}
    needs_hybrid_dv = quality.ladder_uses_hybrid(ladder) and callable(generate_dv_fn)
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
        if not isinstance(raw, Mapping) or (row := _read_cached_row(raw)) is None:
            continue
        tag = row["service"]
        priorities[tag] = sources.priority_rank(tag, show, config)
        if attached_tags is not None:
            row["configured"] = sources.listing_key(row) in {
                sources.listing_key(s) for s in sources.series_sources(show)
            }
        row["excluded"] = tag in ((show or {}).get("excluded_services") or ())
        if row["excluded"]:
            row["eligibility"] = "excluded"
        elif probe_failed(row):
            row["eligibility"] = "check_incomplete"
        elif row.get("match") == "needs_confirmation":
            row["eligibility"] = "needs_confirmation"
        elif row.get("status") == "found":
            states = {v for s in (row.get("seasons") or {}).values() for v in (s.get("access") or {}).values()}
            row["eligibility"] = next(
                (s for s in ("eligible", "needs_confirmation", "payment_required", "denied") if s in states),
                "needs_confirmation",
            )
        else:
            row["eligibility"] = "unavailable"
        if "seasons" in row:
            rebuilt_seasons: dict[str, Any] = {}
            for key, season_info in row["seasons"].items():
                if key not in ladders:
                    ladders[key] = _season_ladder(ladder, show, config, key)
                active = ladders[key]
                evidence = season_info.get("quality")
                step, track, video_label = quality.evaluate_season_quality(
                    evidence, ladder=active, generate_dv=_gen_dv(tag)
                )
                audio_label = str((evidence or {}).get("audio") or "")
                choice = _season_estimate(active, show, config, key, tag, (evidence or {}).get("sample_parts") or [])
                estimate = choice.public() if choice else None
                rebuilt = dict(season_info)
                rebuilt_seasons[key] = rebuilt
                if choice:
                    part = choice.parts[0] if not choice.reasons else {}
                    step, track = choice.tier if part else None, part.get("video")
                    video_label = quality.track_label(track)
                    audio_label = quality.audio_label(part.get("audio"))
                if attached_tags is not None and evidence is not None:
                    updated = dict(evidence)
                    updated.pop("estimate", None)
                    updated["step"] = step
                    if choice:
                        updated.update(
                            estimate=estimate,
                            matched_track=track,
                            matched_video=video_label,
                            video=video_label,
                            audio=audio_label,
                        )
                    else:
                        matched = step is not None and track is not None
                        updated["matched_track"] = quality.compact_video_track(track) if matched else None
                        updated["matched_video"] = quality.track_label(track) if matched else ""
                        if matched:
                            video_label = updated["matched_video"]
                    rebuilt["quality"] = updated
                if row.get("excluded") or row.get("status") != "found" or (choice and choice.reasons):
                    continue
                candidates.setdefault(key, []).append(
                    {
                        "service": tag,
                        "display_service": str(row.get("display_service") or ""),
                        "name": str(row.get("name") or tag),
                        "url": str(row.get("url") or ""),
                        "episodes": int(season_info.get("episodes") or 0),
                        "video": video_label,
                        "audio": audio_label,
                        "step": step,
                        "ladder_step": step,
                        "track": track,
                        **({"decision": estimate} if estimate else {}),
                    }
                )
            row["seasons"] = rebuilt_seasons
        refreshed_rows.append(row)

    winners, configured = {}, {}
    for key in sorted(candidates, key=int):
        ranked = sources.rank_candidates(candidates[key], ladder=ladders[key], show=show, config=config)
        winners[key] = _winner(ranked, priorities)
        if not attached_tags:
            continue
        attached = [item for item in ranked if item["service"] in attached_tags]
        if attached:
            configured[key] = _winner(attached, priorities)
    return refreshed_rows, winners, configured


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
    generate_dv_fn: Callable[[str], bool] | None = None,
    sanitize_error_fn: Callable[[Exception], str] | None = None,
    service_name_fn: Callable[[Mapping[str, Any]], str] | None = None,
    max_workers: int = 4,
    run_in_context: Callable[[Callable[[], list[dict[str, Any]]]], list[dict[str, Any]]] | None = None,
    cached_rows: Mapping[str, CachedRows] | None = None,
    cached_checked: str | None = None,
    force_tracks: bool = False,
    force_tracks_by_service: Mapping[str, bool] | None = None,
    discover: bool = False,
    quality_ttl: timedelta = timedelta(days=DEFAULT_QUALITY_TTL_DAYS),
    now: datetime | None = None,
) -> dict[str, Any]:
    """Probe configured services in parallel and compute sorted rows plus per-season winners."""
    saved = sources.series_sources(show)
    needs_hybrid_dv = quality.ladder_uses_hybrid(ladder) and callable(generate_dv_fn)
    probe_now = _coerce_utc(now)

    def _probe_one(svc: Mapping[str, Any]) -> list[dict[str, Any]]:
        def _call() -> list[dict[str, Any]]:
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
            matches = [s for s in saved if s["service"] == tag]

            def probe(attached, known=frozenset()):
                return probe_service_availability_rows(
                    svc,
                    serie,
                    show=show,
                    existing_source=attached,
                    ladder=ladder,
                    generate_dv=gen_dv,
                    search_fn=search_fn,
                    list_titles_fn=list_titles_fn,
                    list_tracks_fn=list_tracks_fn,
                    title_key_fn=title_key_fn,
                    sanitize_error_fn=sanitize_error_fn,
                    service_name_fn=service_name_fn,
                    cached_row=cached_rows.get(tag) if cached_rows else None,
                    cached_checked=cached_checked,
                    force_tracks=svc_force_tracks,
                    quality_ttl=quality_ttl,
                    now=probe_now,
                    discover=discover,
                    known_listings=known,
                )

            rows = [row for attached in matches or [None] for row in probe(attached)]
            if matches and discover and not svc.get("_needs_auth"):
                known = frozenset(offer_key(r) for r in rows)
                for row in probe({}, known):
                    if row["status"] != "not_found" and offer_key(row) not in known:
                        rows.append(row)
            return rows

        return run_in_context(_call) if run_in_context is not None else _call()

    rows: list[dict[str, Any]]
    if not services:
        rows = []
    else:
        worker_count = min(max(1, max_workers), max(1, len(services)))
        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="downstream-avail") as pool:
            rows = [row for group in pool.map(_probe_one, services) for row in group]

    view = recompute_availability_view(
        rows,
        ladder=ladder,
        show=show,
        config=config,
        generate_dv_fn=generate_dv_fn,
    )
    return {
        "tvdb_id": serie.get("tvdbId"),
        "title": str(serie.get("title") or ""),
        "year": serie.get("year"),
        "configured_services": sorted(str(s.get("tag") or "").strip() for s in services if s.get("tag")),
        **view,
    }

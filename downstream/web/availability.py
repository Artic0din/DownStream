"""Multi-service availability probing and dynamic per-season winner calculation."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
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
) -> dict[str, Any]:
    """Probe one service for matching series seasons and per-season track quality."""
    tag = str(service_info.get("tag") or "").strip()
    name = _display_name(service_info, service_name_fn)
    attached = dict(existing_source) if isinstance(existing_source, Mapping) else _existing_source_for(tag, show)
    configured = bool(attached and attached.get("title"))
    configured_url = str(attached["title"]) if configured and attached is not None else ""

    if service_info.get("_needs_auth"):
        return {
            "service": tag,
            "name": name,
            "status": "needs_auth",
            "configured": configured,
            "url": configured_url,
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
                return {
                    "service": tag,
                    "name": name,
                    "status": "not_found",
                    "configured": False,
                    "url": "",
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
            "title": matched["title"] if matched else "",
            "entitlement": matched["entitlement"] if matched else "",
            "label": matched["label"] if matched else "",
            "channel": matched["channel"] if matched else "",
            "error": _sanitize_error(err, sanitize_error_fn),
            "seasons": {},
            "candidates": candidates,
        }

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

    if not episodes_by_season:
        return {
            "service": tag,
            "name": name,
            "status": "empty",
            "configured": configured,
            "url": url,
            "title": matched["title"] if matched else "",
            "entitlement": matched["entitlement"] if matched else "",
            "label": matched["label"] if matched else "",
            "channel": matched["channel"] if matched else "",
            "error": "",
            "seasons": {},
            "candidates": candidates,
        }

    seasons_out: dict[str, dict[str, Any]] = {}
    auth_error = ""
    for season_num in sorted(episodes_by_season):
        eps = episodes_by_season[season_num]
        rep_ep = max(eps, key=_episode_number)
        rep_key = f"S{season_num:02d}E{_episode_number(rep_ep):02d}"
        quality: dict[str, Any] | None = None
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
        seasons_out[str(season_num)] = {
            "episodes": len(eps),
            "sample_episode": rep_key,
            "quality": quality,
        }

    return {
        "service": tag,
        "name": name,
        "status": "needs_auth" if auth_error else "found",
        "configured": configured,
        "url": url,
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
) -> dict[str, Any]:
    """Probe configured services in parallel and compute sorted rows plus per-season winners."""
    existing_by_tag = attached_source_by_service(sources.series_sources(show))
    needs_hybrid_dv = _ladder_uses_hybrid(ladder) and callable(generate_dv_fn)

    def _probe_one(svc: Mapping[str, Any]) -> dict[str, Any]:
        def _call() -> dict[str, Any]:
            tag = str(svc.get("tag") or "").strip()
            gen_dv = False
            if needs_hybrid_dv and generate_dv_fn is not None:
                try:
                    gen_dv = bool(generate_dv_fn(tag))
                except Exception:
                    gen_dv = False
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

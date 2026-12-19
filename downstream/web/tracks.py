"""Track normalization and default selection for per-season track inspection."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

import langcodes

from downstream.downloader.core.dl_options import DEFAULT_DOWNLOAD_PARAMS
from downstream.downloader.core.engine import EngineConfig
from downstream.downloader.core.tracks.priority import PRIORITY_CONFIG
from downstream.downloader.core.tracks.selection import select_best_audio
from downstream.downloader.core.tracks.audio import Audio
from downstream.downloader.core.tracks.tracks import Tracks, select_videos
from downstream.downloader.core.tracks.video import Video
from downstream.downloader.core.utilities import inherited_exclusions, matched_language_tags, resolve_sort_langs
from downstream.downloader.core.wire import deserialize_audio, deserialize_video
from downstream.web import profiles, quality, sources
from downstream.web import sync as sonarr_sync

_VIDEO_CODEC_DISPLAY: dict[str, str] = {
    "AVC": "H.264",
    "HEVC": "H.265",
    "VVC": "H.266",
    "VC1": "VC-1",
    "VP8": "VP8",
    "VP9": "VP9",
    "AV1": "AV1",
}

_AUDIO_CODEC_DISPLAY: dict[str, str] = {
    "EC3": "DD+",
    "EAC3": "DD+",
    "AC3": "DD",
    "AC4": "AC4",
    "AAC": "AAC",
    "FLAC": "FLAC",
    "OPUS": "Opus",
    "DTS": "DTS",
    "ALAC": "ALAC",
    "VORB": "Vorbis",
    "MP3": "MP3",
}

_AUDIO_CODEC_ALIASES: dict[str, str] = {
    "EC3": "EC3",
    "EAC3": "EC3",
    "E-AC-3": "EC3",
    "DD+": "EC3",
    "DDP": "EC3",
    "AC3": "AC3",
    "AC-3": "AC3",
    "DD": "AC3",
    "AC4": "AC4",
    "AC-4": "AC4",
    "AAC": "AAC",
    "MP4A": "AAC",
    "OPUS": "OPUS",
    "FLAC": "FLAC",
    "ALAC": "ALAC",
    "DTS": "DTS",
    "DTSX": "DTSX",
    "DTS-X": "DTSX",
    "DTS-HD": "DTSHD",
    "VORB": "VORB",
    "VORBIS": "VORB",
    "MP3": "MP3",
}

_DRM_LABELS: dict[str, str] = {
    "widevine": "Widevine",
    "playready": "PlayReady",
    "clearkey": "ClearKey",
    "clearkeycenc": "CENC",
    "clearkeyctr": "ClearKey CTR",
    "cenc": "CENC",
    "sampleaes": "Sample-AES",
    "fairplay": "FairPlay",
}

_TOKEN_SPLIT_RE = re.compile(r"[,\s]+")
_VALID_SDH_MODES = frozenset(("off", "instead", "in_addition"))


def _channel_total(channels: object) -> float:
    if channels is None or isinstance(channels, bool):
        return 0.0
    if isinstance(channels, str):
        text = channels.strip()
        if not text:
            return 0.0
        if text.count(".") == 2:
            parts = text.split(".")
            if all(p.isdigit() for p in parts):
                return float(sum(int(p) for p in parts))
        try:
            return float(text)
        except ValueError:
            return 0.0
    if isinstance(channels, (int, float)):
        return float(channels)
    return 0.0


def _bitrate_bps(raw: Mapping[str, Any]) -> int:
    raw_bps = raw.get("bitrate_bps")
    if isinstance(raw_bps, (int, float)) and not isinstance(raw_bps, bool) and raw_bps > 0:
        return int(raw_bps)
    raw_kbps = raw.get("bitrate")
    if isinstance(raw_kbps, (int, float)) and not isinstance(raw_kbps, bool) and raw_kbps > 0:
        return int(raw_kbps * 1000)
    return 0


def _bitrate_kbps(raw: Mapping[str, Any]) -> int | None:
    raw_kbps = raw.get("bitrate")
    if isinstance(raw_kbps, (int, float)) and not isinstance(raw_kbps, bool) and raw_kbps > 0:
        return int(raw_kbps)
    raw_bps = raw.get("bitrate_bps")
    if isinstance(raw_bps, (int, float)) and not isinstance(raw_bps, bool) and raw_bps > 0:
        return int(raw_bps) // 1000
    return None


def _estimate_bytes(raw: Mapping[str, Any], runtime_minutes: int | float | None) -> int | None:
    if runtime_minutes is None or isinstance(runtime_minutes, bool) or runtime_minutes <= 0:
        return None
    bps = _bitrate_bps(raw)
    if bps <= 0:
        return None
    return int(bps * float(runtime_minutes) * 60 / 8)


def _language_display_name(lang: object) -> str:
    code = str(lang or "").strip()
    if not code:
        return "Unknown"
    try:
        parsed = langcodes.Language.get(code)
        if not parsed.is_valid():
            return code
        name = parsed.display_name()
        if name and not name.startswith("Unknown language"):
            return name
        if code.lower() == "und":
            return "Unknown"
        return code
    except (ValueError, LookupError):
        return code


def _drm_label(raw_drm: object) -> str:
    if not raw_drm:
        return ""
    items: Sequence[object] = (
        (raw_drm,) if isinstance(raw_drm, (str, Mapping)) else raw_drm if isinstance(raw_drm, Sequence) else ()
    )
    labels: list[str] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, Mapping):
            raw_name = str(item.get("type") or item.get("name") or "").strip()
        elif isinstance(item, str):
            raw_name = item.strip()
        else:
            continue
        if not raw_name:
            continue
        label = _DRM_LABELS.get(raw_name.lower(), raw_name)
        if label not in seen:
            seen.add(label)
            labels.append(label)
    return " / ".join(labels)


def _range_badges(raw: Mapping[str, Any]) -> list[str]:
    raw_range = str(raw.get("range") or "").strip().upper()
    hdr10plus = bool(raw.get("hdr10plus"))
    hdr10_base = bool(raw.get("hdr10_base"))
    hlg_base = bool(raw.get("hlg_base"))
    dv_compat = bool(raw.get("dv_compatible_bitstream"))
    raw_layers = raw.get("layers")
    layers = (
        [str(x).strip().upper() for x in raw_layers if x]
        if isinstance(raw_layers, (list, tuple, set, frozenset))
        else []
    )

    if raw_range == "DV" or "DV" in layers:
        badges = ["DV"]
        if hdr10plus or "HDR10P" in layers or "HDR10+" in layers:
            badges.append("HDR10+")
        elif hdr10_base or dv_compat or "HDR10" in layers:
            badges.append("HDR10")
        elif hlg_base or "HLG" in layers:
            badges.append("HLG")
        return badges
    if raw_range == "HYBRID":
        return ["DV", "HDR10+"] if hdr10plus else ["DV", "HDR10"]
    if raw_range in ("HDR10P", "HDR10+") or hdr10plus:
        return ["HDR10+"]
    if raw_range == "HDR10":
        return ["HDR10"]
    if raw_range == "HLG":
        return ["HLG"]
    if raw_range == "SDR" or not raw_range:
        return ["SDR"]
    return [raw_range]


def _video_label(height: int, width: int) -> str:
    if height >= 2160 or width >= 3840:
        return "4K"
    if height > 0:
        return f"{height}p"
    return ""


def _stable_id(
    raw: Mapping[str, Any],
    prefix: str,
    index: int,
    seen: set[str],
    seen_content: dict[str, tuple[Any, ...]] | None = None,
    content_sig: tuple[Any, ...] | None = None,
) -> str:
    candidate = str(raw.get("id") or "").strip()
    if candidate and candidate not in seen:
        seen.add(candidate)
        if seen_content is not None and content_sig is not None:
            seen_content[candidate] = content_sig
        return candidate
    if candidate:
        if seen_content is not None and content_sig is not None and seen_content.get(candidate) == content_sig:
            return ""
        fallback = f"{candidate}-{index}"
        while fallback in seen:
            index += 1
            fallback = f"{candidate}-{index}"
        seen.add(fallback)
        if seen_content is not None and content_sig is not None:
            seen_content[fallback] = content_sig
        return fallback
    fallback = f"{prefix}-{index}"
    while fallback in seen:
        index += 1
        fallback = f"{prefix}-{index}"
    seen.add(fallback)
    if seen_content is not None and content_sig is not None:
        seen_content[fallback] = content_sig
    return fallback


def _clean_codec(raw_val: object) -> str:
    text = str(raw_val or "").strip()
    return "" if text.lower() == "none" else text


def _normalize_video_track(
    raw: Mapping[str, Any],
    track_id: str,
    runtime_minutes: int | float | None,
) -> dict[str, Any]:
    height = int(raw.get("height") or 0)
    width = int(raw.get("width") or 0)
    resolution = str(raw.get("resolution") or "").strip() or (f"{width}x{height}" if width and height else "")
    codec = _clean_codec(raw.get("codec"))
    codec_display = _clean_codec(raw.get("codec_display")) or _VIDEO_CODEC_DISPLAY.get(codec.upper(), codec)
    range_name = str(raw.get("range") or "").strip().upper() or "SDR"
    badges = _range_badges(raw)
    range_display = str(raw.get("range_display") or "").strip() or "+".join(badges)
    raw_fps = raw.get("fps")
    fps: int | float | None
    if isinstance(raw_fps, (int, float)) and not isinstance(raw_fps, bool) and raw_fps > 0:
        fps = raw_fps
    elif isinstance(raw_fps, str) and raw_fps.strip():
        try:
            parsed_fps = float(raw_fps.strip())
            fps = parsed_fps if parsed_fps > 0 else None
        except ValueError:
            fps = None
    else:
        fps = None
    return {
        "id": track_id,
        "height": height,
        "eq_height": quality.eq_height(raw) or height,
        "width": width,
        "resolution": resolution,
        "label": _video_label(height, width),
        "codec": codec,
        "codec_display": codec_display,
        "range": range_name,
        "range_display": range_display,
        "range_badges": badges,
        "bitrate": _bitrate_kbps(raw),
        "fps": fps,
        "drm": _drm_label(raw.get("drm")),
        "language": str(raw.get("language") or "").strip(),
        "estimated_bytes": _estimate_bytes(raw, runtime_minutes),
    }


def _normalize_audio_track(
    raw: Mapping[str, Any],
    track_id: str,
    runtime_minutes: int | float | None,
) -> dict[str, Any]:
    language = str(raw.get("language") or "").strip()
    codec = _clean_codec(raw.get("codec"))
    atmos = bool(raw.get("atmos"))
    codec_display = _clean_codec(raw.get("codec_display")) or _AUDIO_CODEC_DISPLAY.get(codec.upper(), codec)
    if atmos and "atmos" not in codec_display.lower():
        codec_display = f"{codec_display} Atmos" if codec_display else "Atmos"
    raw_channels = raw.get("channels")
    channels = str(raw_channels).strip() if raw_channels not in (None, "") else ""
    return {
        "id": track_id,
        "language": language,
        "language_name": _language_display_name(language),
        "codec": codec,
        "codec_display": codec_display,
        "channels": channels,
        "atmos": atmos,
        "descriptive": bool(raw.get("descriptive")),
        "is_original": bool(raw.get("is_original") or raw.get("is_original_lang")),
        "bitrate": _bitrate_kbps(raw),
        "track_name": str(raw.get("track_name") or raw.get("name") or "").strip(),
        "estimated_bytes": _estimate_bytes(raw, runtime_minutes),
    }


def _normalize_subtitle_track(raw: Mapping[str, Any], track_id: str) -> dict[str, Any]:
    language = str(raw.get("language") or "").strip()
    forced = bool(raw.get("forced"))
    sdh = bool(raw.get("sdh"))
    cc = bool(raw.get("cc"))
    kind = "Forced" if forced else "CC" if cc else "SDH" if sdh else "Subtitle"
    return {
        "id": track_id,
        "language": language,
        "language_name": _language_display_name(language),
        "codec": _clean_codec(raw.get("codec")),
        "forced": forced,
        "sdh": sdh,
        "cc": cc,
        "kind": kind,
        "track_name": str(raw.get("track_name") or raw.get("name") or "").strip(),
    }


def _normalize_tokens(raw: object) -> list[str]:
    if raw is None or isinstance(raw, (bool, Mapping)):
        return []
    items: list[str] = []
    if isinstance(raw, str):
        items.extend(part.strip() for part in _TOKEN_SPLIT_RE.split(raw) if part.strip())
    elif isinstance(raw, Sequence):
        for entry in raw:
            if isinstance(entry, str):
                items.extend(part.strip() for part in _TOKEN_SPLIT_RE.split(entry) if part.strip())
    return items


def _partition_exclusions(tokens: Sequence[str]) -> tuple[list[str], list[str]]:
    included: list[str] = []
    excluded: list[str] = []
    for token in tokens:
        if token.startswith("-") and len(token) > 1:
            excluded.append(token[1:])
        elif token:
            included.append(token)
    return included, excluded


def _canonical_lang(code: str) -> str:
    cleaned = code.strip().replace("_", "-").lower()
    if not cleaned:
        return ""
    if cleaned in ("all", "best", "orig"):
        return cleaned
    try:
        parsed = langcodes.Language.get(cleaned)
        if parsed.language:
            parts = [parsed.language.lower()]
            if parsed.script:
                parts.append(parsed.script.lower())
            if parsed.territory:
                parts.append(parsed.territory.lower())
            return "-".join(parts)
    except ValueError:
        pass
    head, dash, rest = cleaned.partition("-")
    mapped = sonarr_sync.LANGS.get(head, head)
    return f"{mapped}{dash}{rest}" if dash else mapped


def _lang_matches(track_lang: str, token: str, *, exact: bool = False) -> bool:
    t_norm = _canonical_lang(track_lang)
    w_norm = _canonical_lang(token)
    if not t_norm or not w_norm:
        return False
    if exact:
        return t_norm == w_norm
    if t_norm == w_norm:
        return True
    t_base = t_norm.split("-")[0]
    w_base = w_norm.split("-")[0]
    return t_base == w_base and ("-" not in w_norm or "-" not in t_norm)


def _lang_matches_any(
    track_lang: str,
    tokens: Sequence[str],
    *,
    orig_langs: Sequence[str] = (),
    exact: bool = False,
) -> bool:
    for token in tokens:
        low = token.lower()
        if low in ("all", "best"):
            return True
        if low == "orig":
            if any(_lang_matches(track_lang, orig, exact=exact) for orig in orig_langs):
                return True
            continue
        if _lang_matches(track_lang, token, exact=exact):
            return True
    return False


def _canonical_audio_codec(code: str) -> str:
    upper = _clean_codec(code).upper()
    return _AUDIO_CODEC_ALIASES.get(upper, upper)


def _audio_codec_matches(track: Mapping[str, Any], wanted: set[str]) -> bool:
    track_codec = _canonical_audio_codec(str(track.get("codec") or ""))
    if track_codec and track_codec in wanted:
        return True
    display = str(track.get("codec_display") or "").strip()
    base_display = re.sub(r"\s*atmos\b", "", display, flags=re.IGNORECASE).strip()
    if base_display and _canonical_audio_codec(base_display) in wanted:
        return True
    return False


def _match_climbed_video_id(
    matched_raw: Mapping[str, Any],
    video: Sequence[Mapping[str, Any]],
) -> str | None:
    raw_id = str(matched_raw.get("id") or "").strip()
    if raw_id:
        for item in video:
            if item["id"] == raw_id:
                return str(item["id"])
    target_sig = (
        int(matched_raw.get("height") or 0),
        int(matched_raw.get("width") or 0),
        _clean_codec(matched_raw.get("codec")),
        str(matched_raw.get("range") or "").strip().upper() or "SDR",
        _bitrate_kbps(matched_raw),
    )
    for item in video:
        item_sig = (
            int(item.get("height") or 0),
            int(item.get("width") or 0),
            _clean_codec(item.get("codec")),
            str(item.get("range") or "").strip().upper() or "SDR",
            item.get("bitrate"),
        )
        if item_sig == target_sig:
            return str(item["id"])
    return None


def with_global_priorities(request: Mapping[str, Any], downloader: EngineConfig) -> dict[str, Any]:
    """The request with each priority list it leaves unset taken from the downloader's configuration, as dl does."""
    filled = dict(request)
    for name, (section, key, _) in PRIORITY_CONFIG.items():
        if filled.get(name) is None:
            filled[name] = getattr(downloader, section).get(key)
    return filled


def _priority_list(request: Mapping[str, Any], name: str) -> list[str]:
    """A priority list of the request. An unreadable one counts as unset here, and the download reports it."""
    try:
        return PRIORITY_CONFIG[name][2](request.get(name))
    except ValueError:
        return []


def _original_language(parts: Sequence[Mapping[str, Any]], listed: Iterable[Mapping[str, Any]]) -> str | None:
    """The language "orig" means: the title's, or the first one marked as original in a listing without its title."""
    title = next((part["title"] for part in parts if isinstance(part.get("title"), Mapping)), None)
    if title is not None:
        return title.get("language")
    return next((raw.get("language") for raw in listed if raw.get("is_original") or raw.get("is_original_lang")), None)


def _preferred_video_id(
    raw_video: Mapping[str, Mapping[str, Any]],
    request: Mapping[str, Any],
    original: str | None,
    range_priority: Sequence[str],
    codec_priority: Sequence[str] | None,
) -> str | None:
    """The first video the downloader keeps of these listed tracks, which are keyed by picker ID.

    The quality comes after the language, and ``best_available`` gives up only the quality, both as in ``select``.
    """
    listed = Tracks()
    listed.videos = [deserialize_video({**raw, "id": track_id}) for track_id, raw in raw_video.items()]
    if not request.get("vcodec"):  # the downloader takes LCEVC only when it is named
        listed.select_video(lambda v: v.codec != Video.Codec.LCEVC)
    exact = bool(request.get("exact_lang"))
    v_inc, v_excl = _partition_exclusions(_normalize_tokens(request.get("v_lang")))
    l_inc, l_excl = _partition_exclusions(_normalize_tokens(request.get("lang")))
    wanted = v_inc or l_inc or ["orig"]
    by_language = resolve_sort_langs(wanted, original, exact=exact)
    languages = [language for language in by_language if language != "best"]
    dropped = matched_language_tags(
        resolve_sort_langs(inherited_exclusions(v_inc, v_excl, l_excl), original, exact=exact),
        [v.language for v in listed.videos],
        exact,
        every_variant=True,
    )
    listed.videos = [v for v in listed.videos if str(v.language) not in dropped]
    listed.sort_videos(by_language, exact)
    every_language = bool({"all", "best"} & set(wanted))
    if languages and "all" not in languages:  # empty when the original language is not known
        listed.videos = Tracks.by_language(listed.videos, languages, exact_match=exact)
    qualities = sorted(quality.requested_heights(request), reverse=True)  # highest first, as ``--quality`` sorts them
    if qualities:
        in_any_quality = listed.videos
        listed.by_resolutions(qualities)
        if not listed.videos and request.get("best_available"):
            listed.videos, qualities = in_any_quality, []
    picked = select_videos(
        listed.videos,
        qualities,
        (),
        (),
        None if every_language else languages,
        exact,
        bool(request.get("worst")),
        range_priority,
        codec_priority,
    )
    return picked[0].id if picked else None


def _listed_audio(raw: dict[str, Any]) -> Audio:
    try:
        return deserialize_audio(raw)
    except ValueError:  # an unreadable layout ranks like an unknown one, and doesn't cost the whole listing
        return deserialize_audio({**raw, "channels": None})


def _preferred_audio_ids(
    audio: Sequence[Mapping[str, Any]],
    raw_audio: Mapping[str, Mapping[str, Any]],
    request: Mapping[str, Any],
    original: str | None,
    codec_priority: Sequence[str],
    channel_priority: Sequence[str],
) -> list[str]:
    """What the downloader keeps of this audio, already filtered by everything but the language."""
    by_id = {item["id"]: item for item in audio}
    listed = Tracks()  # in the service's order, which settles a tie
    listed.audio = [_listed_audio({**raw, "id": track_id}) for track_id, raw in raw_audio.items() if track_id in by_id]
    exact = bool(request.get("exact_lang"))
    a_inc, a_excl = _partition_exclusions(_normalize_tokens(request.get("a_lang")))
    l_inc, l_excl = _partition_exclusions(_normalize_tokens(request.get("lang")))
    dropped = matched_language_tags(
        resolve_sort_langs(inherited_exclusions(a_inc, a_excl, l_excl), original, exact=exact),
        [a.language for a in listed.audio],
        exact,
        every_variant=True,
    )
    listed.select_audio(lambda a: str(a.language) not in dropped)
    if not listed.audio:
        return []
    wanted = a_inc or l_inc or ["orig"]
    languages = resolve_sort_langs(wanted, original, exact=exact)
    listed.sort_audio(languages, codec_priority, exact, channel_priority)
    named = [_canonical_audio_codec(tok) for tok in _normalize_tokens(request.get("acodec"))]
    codecs = [a.codec for tok in named for a in listed.audio if _audio_codec_matches(by_id[a.id], {tok})]
    with_descriptive = bool(request.get("audio_description") or request.get("audio_description_only"))

    def best(languages: Sequence[str]) -> list[str]:
        picked = select_best_audio(listed.audio, languages, list(dict.fromkeys(codecs)), with_descriptive, exact)
        return [a.id for a in picked]

    picked = best(languages)
    if not picked and "orig" in wanted:  # as without a list: the picker offers the best of what there is
        picked = best([str(listed.audio[0].language)])
    return picked


def _known_ranges(parts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The parts with every missing or unknown video range as SDR, which is how the downloader reads it."""
    return [
        {
            **part,
            "video": [
                raw if quality.norm_range_name(raw.get("range")) in Video.Range.__members__ else {**raw, "range": "SDR"}
                for raw in (part.get("video") or ())
                if isinstance(raw, Mapping)
            ],
        }
        for part in parts
    ]


def _default_video_id(
    video: Sequence[Mapping[str, Any]],
    ladder: Mapping[str, Any] | None,
    request: Mapping[str, Any],
    parts: Sequence[Mapping[str, Any]],
    raw_video: Mapping[str, Mapping[str, Any]],
) -> tuple[str | None, str, int | None]:
    if request.get("no_video"):
        return None, "", None
    if (request.get("audio_only") or request.get("subs_only") or request.get("chapters_only")) and not request.get(
        "video_only"
    ):
        return None, "", None
    if not video:
        return None, "", None
    raw_parts = [dict(p) for p in parts if isinstance(p, Mapping)]
    if isinstance(ladder, Mapping) and ladder.get("steps") and raw_parts:
        climbed = quality.climb(ladder, raw_parts, bool(request.get("generate_dv")))
        if climbed is not None:
            matched_id = _match_climbed_video_id(climbed[1], video)
            if matched_id is not None:
                step = ladder["steps"][climbed[0] - 1]
                is_hybrid = quality.norm_range_name(step.get("range")) == "HYBRID"
                video_range = "HYBRID" if is_hybrid else ""
                raw_cap = step.get("max_kbps") if is_hybrid else None
                cap = (
                    int(raw_cap)
                    if isinstance(raw_cap, (int, float)) and not isinstance(raw_cap, bool) and raw_cap > 0
                    else None
                )
                return matched_id, video_range, cap
        return None, "", None
    raw_r = request.get("range") if request.get("range") is not None else request.get("range_")
    # As in the downloader, a list ranks only what the request leaves open, and a generated DV base is never open.
    range_priority = [] if raw_r or request.get("generate_dv") else _priority_list(request, "range_priority")
    codec_priority = None if request.get("vcodec") else _priority_list(request, "vcodec_priority")
    by_priority = bool(range_priority or codec_priority)
    if by_priority and not range_priority and not raw_r:
        raw_r = DEFAULT_DOWNLOAD_PARAMS["range"]
        request = {**request, "range": raw_r}
    if raw_parts:
        want_hybrid = quality.is_hybrid_range(raw_r)
        gen_dv = bool(request.get("generate_dv"))
        filtered = quality.filter_parts_for_request(raw_parts, request)
        hybrid_ok = want_hybrid and quality.parts_satisfy_hybrid(filtered, generate_dv=gen_dv)
        rank = by_priority and not hybrid_ok
        if rank:
            filtered = quality.filter_parts_for_request(_known_ranges(raw_parts), {**request, "quality": None})
        matched_ids = {
            mid
            for part in filtered
            for raw_v in (part.get("video") or ())
            if isinstance(raw_v, Mapping) and (mid := _match_climbed_video_id(raw_v, video)) is not None
        }
        if rank:
            candidates = {track_id: raw for track_id, raw in raw_video.items() if track_id in matched_ids}
            original = _original_language(raw_parts, raw_video.values())
            return _preferred_video_id(candidates, request, original, range_priority, codec_priority), "", None
        if matched_ids:
            req_max_kbps: int | None = None
            raw_vbr = request.get("vbitrate_range")
            if isinstance(raw_vbr, str) and "-" in raw_vbr:
                _, _, hi_s = raw_vbr.partition("-")
                if hi_s.strip().isdigit() and int(hi_s.strip()) > 0:
                    req_max_kbps = int(hi_s.strip())
            for item in video:
                if str(item["id"]) in matched_ids:
                    item_r = quality.norm_range_name(item.get("range"))
                    video_range = "HYBRID" if (hybrid_ok and item_r in ("DV", *quality.HDR_BASES)) else ""
                    return str(item["id"]), video_range, (req_max_kbps if video_range == "HYBRID" else None)
        if not request.get("best_available"):
            return None, "", None
    return str(video[0]["id"]), "", None


def _default_audio_ids(
    audio: Sequence[Mapping[str, Any]],
    ladder: Mapping[str, Any] | None,
    request: Mapping[str, Any],
    parts: Sequence[Mapping[str, Any]],
    raw_audio: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    if request.get("no_audio"):
        return []
    if (request.get("video_only") or request.get("subs_only") or request.get("chapters_only")) and not request.get(
        "audio_only"
    ):
        return []
    if not audio:
        return []

    ad_only = bool(request.get("audio_description_only"))
    ad_enabled = bool(request.get("audio_description")) or ad_only
    exact_lang = bool(request.get("exact_lang"))

    pool = (
        [t for t in audio if t["descriptive"]]
        if ad_only
        else list(audio)
        if ad_enabled
        else [t for t in audio if not t["descriptive"]]
    )
    if not pool:
        return []

    acodec_tokens = [_canonical_audio_codec(tok) for tok in _normalize_tokens(request.get("acodec"))]
    acodec_list = list(dict.fromkeys(tok for tok in acodec_tokens if tok))
    if acodec_list:
        acodec_set = set(acodec_list)
        pool = [t for t in pool if _audio_codec_matches(t, acodec_set)]

    req_channels = request.get("channels")
    target_channels = _channel_total(req_channels)
    if target_channels > 0:
        target_ceil = math.ceil(target_channels)
        pool = [t for t in pool if t.get("channels") and math.ceil(_channel_total(t["channels"])) == target_ceil]

    if request.get("no_atmos"):
        pool = [t for t in pool if not t.get("atmos")]

    req_abitrate = request.get("abitrate")
    if isinstance(req_abitrate, (int, float)) and not isinstance(req_abitrate, bool) and req_abitrate > 0:
        target_ab = int(req_abitrate)
        pool = [t for t in pool if t.get("bitrate") is not None and int(t["bitrate"]) == target_ab]
    elif isinstance(req_abitrate, str) and req_abitrate.strip().isdigit() and int(req_abitrate.strip()) > 0:
        target_ab = int(req_abitrate.strip())
        pool = [t for t in pool if t.get("bitrate") is not None and int(t["bitrate"]) == target_ab]

    raw_abr = request.get("abitrate_range")
    if isinstance(raw_abr, str) and "-" in raw_abr:
        lo_s, _, hi_s = raw_abr.partition("-")
        if lo_s.strip().isdigit() and hi_s.strip().isdigit():
            lo_ab, hi_ab = int(lo_s.strip()), int(hi_s.strip())
            pool = [t for t in pool if t.get("bitrate") is not None and lo_ab <= int(t["bitrate"]) <= hi_ab]

    if not pool:
        return []

    codec_priority = _priority_list(request, "acodec_priority")
    channel_priority = _priority_list(request, "audio_quality_priority")
    if not ladder and (codec_priority or channel_priority):
        original = _original_language(parts, raw_audio.values())
        return _preferred_audio_ids(pool, raw_audio, request, original, codec_priority, channel_priority)

    a_inc, a_excl = _partition_exclusions(_normalize_tokens(request.get("a_lang")))
    l_inc, l_excl = _partition_exclusions(_normalize_tokens(request.get("lang")))
    eff_excl = a_excl if (a_inc or a_excl) else l_excl
    eff_inc = a_inc or l_inc

    if not eff_inc and not request.get("require_audio") and isinstance(ladder, Mapping) and ladder.get("audio"):
        raw_parts = [dict(p) for p in parts if isinstance(p, Mapping)]
        if raw_parts:
            common = quality.common_language(list(ladder["audio"]), [p.get("audio") or [] for p in raw_parts])
            if common:
                eff_inc = [common]
        elif first := quality.first_language(list(ladder["audio"]), [dict(t) for t in pool]):
            eff_inc = [first]

    orig_langs = list(dict.fromkeys(str(t["language"]) for t in pool if t.get("is_original") and t.get("language")))
    if eff_excl:
        pool = [
            t
            for t in pool
            if not _lang_matches_any(str(t.get("language") or ""), eff_excl, orig_langs=orig_langs, exact=exact_lang)
        ]
        if not pool:
            return []

    if not eff_inc:
        eff_inc = ["orig"]

    codec_groups: list[set[str] | None] = [{c} for c in acodec_list] if len(acodec_list) > 1 else [None]
    selected: list[str] = []
    seen_ids: set[str] = set()

    def _pick_from(candidates: Sequence[Mapping[str, Any]]) -> None:
        if ad_only:
            picks = list(candidates[:1])
        elif ad_enabled:
            picks = [
                *[t for t in candidates if not t.get("descriptive")][:1],
                *[t for t in candidates if t.get("descriptive")][:1],
            ]
        else:
            picks = list(candidates[:1])
        for item in picks:
            tid = str(item["id"])
            if tid not in seen_ids:
                seen_ids.add(tid)
                selected.append(tid)

    if any(tok.lower() in ("all", "best") for tok in eff_inc):
        langs_in_order = list(dict.fromkeys(str(t.get("language") or "") for t in pool))
        for lang in langs_in_order:
            for codec_group in codec_groups:
                candidates = [
                    t
                    for t in pool
                    if str(t.get("language") or "") == lang
                    and (codec_group is None or _audio_codec_matches(t, codec_group))
                ]
                _pick_from(candidates)
        return selected

    for token in eff_inc:
        low = token.lower()
        for codec_group in codec_groups:
            if low == "orig":
                orig_candidates = [
                    t
                    for t in pool
                    if t.get("is_original") and (codec_group is None or _audio_codec_matches(t, codec_group))
                ]
                if orig_candidates:
                    _pick_from(orig_candidates)
                else:
                    fallback_candidates = [
                        t for t in pool if codec_group is None or _audio_codec_matches(t, codec_group)
                    ]
                    _pick_from(fallback_candidates)
            else:
                candidates = [
                    t
                    for t in pool
                    if _lang_matches(str(t.get("language") or ""), token, exact=exact_lang)
                    and (codec_group is None or _audio_codec_matches(t, codec_group))
                ]
                _pick_from(candidates)

    return selected


def _default_subtitle_ids(
    subtitles: Sequence[Mapping[str, Any]],
    audio: Sequence[Mapping[str, Any]],
    ladder: Mapping[str, Any] | None,
    request: Mapping[str, Any],
    parts: Sequence[Mapping[str, Any]],
) -> list[str]:
    if request.get("no_subs"):
        return []
    if (request.get("video_only") or request.get("audio_only") or request.get("chapters_only")) and not request.get(
        "subs_only"
    ):
        return []
    if not subtitles:
        return []

    exact_lang = bool(request.get("exact_lang"))
    forced_subs_only = bool(request.get("forced_subs_only"))
    fsl_inc, fsl_excl = _partition_exclusions(_normalize_tokens(request.get("forced_s_lang")))
    forced_subs = bool(request.get("forced_subs")) or forced_subs_only or bool(fsl_inc) or bool(fsl_excl)
    raw_sdh_mode = str(request.get("sdh_mode") or "in_addition").strip().lower()
    sdh_mode = raw_sdh_mode if raw_sdh_mode in _VALID_SDH_MODES else "in_addition"

    raw_s_lang = _normalize_tokens(request.get("s_lang"))
    if not raw_s_lang and not request.get("require_subs") and isinstance(ladder, Mapping) and ladder.get("subtitles"):
        raw_parts = [dict(p) for p in parts if isinstance(p, Mapping)]
        if raw_parts:
            common = quality.common_language(list(ladder["subtitles"]), [p.get("subtitles") or [] for p in raw_parts])
            if common:
                raw_s_lang = [common]
        elif first := quality.first_language(list(ladder["subtitles"]), [dict(t) for t in subtitles]):
            raw_s_lang = [first]

    s_inc, s_excl = _partition_exclusions(raw_s_lang)
    if s_excl and not s_inc:
        s_inc = ["all"]
    if not s_inc and not s_excl:
        s_inc = ["all"]

    orig_langs = list(dict.fromkeys(str(t["language"]) for t in audio if t.get("is_original") and t.get("language")))
    pool = list(subtitles)

    if forced_subs_only:
        pool = [t for t in pool if t.get("forced")]
        if s_excl:
            pool = [
                t
                for t in pool
                if not _lang_matches_any(str(t.get("language") or ""), s_excl, orig_langs=orig_langs, exact=exact_lang)
            ]
        if fsl_excl:
            pool = [
                t
                for t in pool
                if not _lang_matches_any(
                    str(t.get("language") or ""), fsl_excl, orig_langs=orig_langs, exact=exact_lang
                )
            ]
        forced_target = fsl_inc if fsl_inc else s_inc
        if forced_target and not any(tok.lower() == "all" for tok in forced_target):
            pool = [
                t
                for t in pool
                if _lang_matches_any(
                    str(t.get("language") or ""), forced_target, orig_langs=orig_langs, exact=exact_lang
                )
            ]
        return [str(t["id"]) for t in pool]

    if sdh_mode == "off":
        pool = [t for t in pool if t.get("forced") or not (t.get("sdh") or t.get("cc"))]

    if s_excl:
        pool = [
            t
            for t in pool
            if not _lang_matches_any(str(t.get("language") or ""), s_excl, orig_langs=orig_langs, exact=exact_lang)
        ]

    if s_inc and not any(tok.lower() == "all" for tok in s_inc):
        forced_tokens = [*s_inc, *fsl_inc]
        pool = [
            t
            for t in pool
            if _lang_matches_any(
                str(t.get("language") or ""),
                forced_tokens if t.get("forced") else s_inc,
                orig_langs=orig_langs,
                exact=exact_lang,
            )
        ]

    if fsl_inc and not any(tok.lower() == "all" for tok in fsl_inc):
        pool = [
            t
            for t in pool
            if not t.get("forced")
            or _lang_matches_any(str(t.get("language") or ""), fsl_inc, orig_langs=orig_langs, exact=exact_lang)
        ]
    elif not forced_subs:
        pool = [t for t in pool if not t.get("forced")]

    if fsl_excl:
        pool = [
            t
            for t in pool
            if not (
                t.get("forced")
                and _lang_matches_any(str(t.get("language") or ""), fsl_excl, orig_langs=orig_langs, exact=exact_lang)
            )
        ]

    if sdh_mode == "instead":
        sdh_langs = [
            str(t.get("language") or "") for t in pool if not t.get("forced") and (t.get("sdh") or t.get("cc"))
        ]
        if sdh_langs:
            pool = [
                t
                for t in pool
                if t.get("forced")
                or t.get("sdh")
                or t.get("cc")
                or not any(_lang_matches(str(t.get("language") or ""), s_lang, exact=True) for s_lang in sdh_langs)
            ]

    return [str(t["id"]) for t in pool]


def compute_default_selection(
    video: Sequence[Mapping[str, Any]],
    audio: Sequence[Mapping[str, Any]],
    subtitles: Sequence[Mapping[str, Any]],
    chapters: Sequence[Mapping[str, Any]],
    show: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    request: Mapping[str, Any] | None,
    parts: Sequence[Mapping[str, Any]] | None,
    raw_video: Mapping[str, Mapping[str, Any]],
    raw_audio: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Compute default track selections reflecting what DownStream downloads for this show and request.

    ``raw_video`` and ``raw_audio`` hold each track as the downloader listed it, by picker ID.
    """
    req = request if isinstance(request, Mapping) else {}
    raw_parts = [p for p in (parts or ()) if isinstance(p, Mapping)]
    ladder = (
        sonarr_sync.series_ladder_of(dict(show), dict(config))
        if isinstance(show, Mapping) and isinstance(config, Mapping)
        else None
    )
    chapters_only_blocked = bool(
        req.get("video_only") or req.get("audio_only") or req.get("subs_only")
    ) and not req.get("chapters_only")
    if ladder and "profile" in ladder and show and config:
        decision = profiles.select(
            ladder, str(show.get("service")), raw_parts, req, sonarr_sync.profile_source(dict(show), dict(config))
        )
        part = decision.parts[0] if decision.parts and not decision.reasons else {}

        def ids(rows: Sequence[Mapping[str, Any]], selected: Sequence[dict]) -> list[str]:
            return [
                row["id"]
                for row in rows
                if any(
                    all(
                        str(row.get(k) or "") == str(track.get(k) or "")
                        for k in track.keys() & row.keys()
                        if k not in ("width", "is_original", "hdr10_base", "hdr10plus")
                    )
                    for track in selected
                )
            ]

        return {
            "video": next(iter(ids(video, [part["video"]])), None) if part else None,
            "audio": ids(audio, [part["audio"], *part["other_audio"]]) if part else [],
            "subtitles": ids(subtitles, part.get("subtitles") or []),
            "chapters": bool(chapters) and not req.get("no_chapters") and not chapters_only_blocked,
            "estimate": decision.public(),
        }
    default_video, video_range, video_max_kbps = _default_video_id(video, ladder, req, raw_parts, raw_video)
    defaults: dict[str, Any] = {
        "video": default_video,
        "audio": _default_audio_ids(audio, ladder, req, raw_parts, raw_audio),
        "subtitles": _default_subtitle_ids(subtitles, audio, ladder, req, raw_parts),
        "chapters": bool(chapters) and not bool(req.get("no_chapters")) and not chapters_only_blocked,
    }
    if video_range:
        defaults["video_range"] = video_range
    if video_max_kbps:
        defaults["video_max_kbps"] = video_max_kbps
    return defaults


def build_season_tracks(
    parts: Sequence[Mapping[str, Any]],
    *,
    runtime_minutes: int | float | None = None,
    show: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    request: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize raw list_tracks episode parts into sorted UI-ready video, audio, subtitles, chapters, and defaults."""
    raw_parts = [p for p in (parts or ()) if isinstance(p, Mapping)]

    seen_video: set[str] = set()
    seen_video_sig: dict[str, tuple[Any, ...]] = {}
    video_pairs: list[tuple[dict[str, Any], int, int]] = []
    raw_video: dict[str, Mapping[str, Any]] = {}
    v_idx = 0
    for part in raw_parts:
        for raw in part.get("video") or ():
            if not isinstance(raw, Mapping):
                continue
            v_sig = (
                int(raw.get("height") or 0),
                int(raw.get("width") or 0),
                _clean_codec(raw.get("codec")),
                str(raw.get("range") or "").strip().upper() or "SDR",
                _bitrate_kbps(raw),
                str(raw.get("language") or "").strip(),
            )
            tid = _stable_id(raw, "v", v_idx, seen_video, seen_video_sig, v_sig)
            v_idx += 1
            if not tid:
                continue
            raw_video[tid] = raw
            item = _normalize_video_track(raw, tid, runtime_minutes)
            sort_height = quality.eq_height(raw) or item["height"]
            sort_bitrate = _bitrate_bps(raw)
            video_pairs.append((item, sort_height, sort_bitrate))
    video_pairs.sort(key=lambda pair: (pair[1], pair[2]), reverse=True)
    video = [pair[0] for pair in video_pairs]

    seen_audio: set[str] = set()
    seen_audio_sig: dict[str, tuple[Any, ...]] = {}
    audio: list[dict[str, Any]] = []
    raw_audio: dict[str, Mapping[str, Any]] = {}
    a_idx = 0
    for part in raw_parts:
        for raw in part.get("audio") or ():
            if not isinstance(raw, Mapping):
                continue
            a_sig = (
                str(raw.get("language") or "").strip(),
                _clean_codec(raw.get("codec")),
                str(raw.get("channels") or "").strip(),
                bool(raw.get("atmos")),
                bool(raw.get("descriptive")),
                _bitrate_kbps(raw),
                str(raw.get("track_name") or raw.get("name") or "").strip(),
            )
            tid = _stable_id(raw, "a", a_idx, seen_audio, seen_audio_sig, a_sig)
            a_idx += 1
            if not tid:
                continue
            raw_audio[tid] = raw
            audio.append(_normalize_audio_track(raw, tid, runtime_minutes))
    audio.sort(
        key=lambda item: (
            quality.audio_layout(item["channels"]),
            bool(item["atmos"]),
            int(item["bitrate"] or 0),
            not bool(item["descriptive"]),
        ),
        reverse=True,
    )

    seen_subs: set[str] = set()
    seen_subs_sig: dict[str, tuple[Any, ...]] = {}
    subtitles: list[dict[str, Any]] = []
    s_idx = 0
    for part in raw_parts:
        for raw in part.get("subtitles") or ():
            if not isinstance(raw, Mapping):
                continue
            s_sig = (
                str(raw.get("language") or "").strip(),
                _clean_codec(raw.get("codec")),
                bool(raw.get("forced")),
                bool(raw.get("sdh")),
                bool(raw.get("cc")),
                str(raw.get("track_name") or raw.get("name") or "").strip(),
            )
            tid = _stable_id(raw, "s", s_idx, seen_subs, seen_subs_sig, s_sig)
            s_idx += 1
            if not tid:
                continue
            subtitles.append(_normalize_subtitle_track(raw, tid))

    chapters: list[dict[str, str]] = []
    for part in raw_parts:
        for ch in part.get("chapters") or ():
            if not isinstance(ch, Mapping):
                continue
            chapters.append(
                {
                    "timestamp": str(ch.get("timestamp") or ""),
                    "name": str(ch.get("name") or ""),
                }
            )

    defaults = compute_default_selection(
        video, audio, subtitles, chapters, show, config, request, raw_parts, raw_video, raw_audio
    )
    return {
        "video": video,
        "audio": audio,
        "subtitles": subtitles,
        "chapters": chapters,
        "defaults": defaults,
    }


def empty_tracks_payload() -> dict[str, Any]:
    """Return an empty normalized tracks payload for error or unavailable season responses."""
    return {
        "video": [],
        "audio": [],
        "subtitles": [],
        "chapters": [],
        "defaults": {"video": None, "audio": [], "subtitles": [], "chapters": False},
    }


def configured_service_tags(show: Mapping[str, Any], config: Mapping[str, Any]) -> list[str]:
    """Collect distinct configured service tags for a series in priority order, including season pages."""
    ordered = sources.ordered_sources(show, config)
    tags: list[str] = []
    seen: set[str] = set()

    def _add(tag: object) -> None:
        cleaned = str(tag or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            tags.append(cleaned)

    for src in ordered:
        _add(src.get("service"))
    if not ordered:
        _add(show.get("service"))
    for owner in (show, *ordered):
        raw_pages = owner.get("season_pages")
        if isinstance(raw_pages, Mapping):
            for page_cfg in raw_pages.values():
                if isinstance(page_cfg, Mapping):
                    _add(page_cfg.get("service"))
    return tags


def resolve_season_page(
    show: Mapping[str, Any],
    ordered: Sequence[dict[str, Any]],
    season: int,
    target_service: str,
    cached_qualities: Mapping[str, Any],
    configured_tags: Sequence[str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Resolve the active single-source page and owning source entry for probing one season."""

    def _for_service(svc_tag: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        for src in ordered:
            paged = sonarr_sync.season_page(src, season)
            if str(paged.get("service") or "").strip() == svc_tag:
                return paged, src
        paged_show = sonarr_sync.season_page(dict(show), season)
        if str(paged_show.get("service") or "").strip() == svc_tag:
            return paged_show, dict(show)
        return None, None

    if target_service:
        return _for_service(target_service)

    winner_info = cached_qualities.get(str(season))
    winner_svc = str(winner_info.get("service") or "").strip() if isinstance(winner_info, Mapping) else ""
    if winner_svc and winner_svc in configured_tags:
        page, owner = _for_service(winner_svc)
        if page is not None:
            return page, owner

    if ordered:
        return sonarr_sync.season_page(ordered[0], season), ordered[0]
    paged_show = sonarr_sync.season_page(dict(show), season)
    if paged_show.get("service"):
        return paged_show, dict(show)
    return None, None


def _episode_is_aired(ep: Mapping[str, Any], now: datetime) -> bool:
    raw = ep.get("airDateUtc")
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt <= now
        except ValueError:
            return False
    return False


def pick_representative_episode(
    season_eps: Sequence[Mapping[str, Any]],
    requested_ep_id: int | Sequence[int] | None,
    available: Mapping[str, Any],
    now: datetime,
) -> Mapping[str, Any] | None:
    """Pick the representative Sonarr episode for a season.

    A single requested id returns that episode directly; a list restricts candidates to the
    selected episodes and prefers an aired/available episode among them before falling back.
    """
    if not season_eps:
        return None
    pool: Sequence[Mapping[str, Any]] = season_eps
    if isinstance(requested_ep_id, int) and not isinstance(requested_ep_id, bool):
        return next((e for e in season_eps if e.get("id") == requested_ep_id), None)
    if isinstance(requested_ep_id, Sequence) and not isinstance(requested_ep_id, (str, bytes)):
        wanted = {ep_id for ep_id in requested_ep_id if isinstance(ep_id, int) and not isinstance(ep_id, bool)}
        if wanted:
            selected = [e for e in season_eps if e.get("id") in wanted]
            if not selected:
                return None
            pool = selected
    aired = [e for e in pool if _episode_is_aired(e, now)]
    aired_avail = [e for e in aired if str(e.get("id")) in available]
    if aired_avail:
        return max(aired_avail, key=lambda e: (int(e.get("episodeNumber") or 0), int(e.get("id") or 0)))
    avail = [e for e in pool if str(e.get("id")) in available]
    if avail:
        return max(avail, key=lambda e: (int(e.get("episodeNumber") or 0), int(e.get("id") or 0)))
    if aired:
        return max(aired, key=lambda e: (int(e.get("episodeNumber") or 0), int(e.get("id") or 0)))
    return min(pool, key=lambda e: (int(e.get("episodeNumber") or 0), int(e.get("id") or 0)))

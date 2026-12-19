"""Consolidated quality evaluation, ladder climbing, label formatting, and candidate ranking.

All ladder steps in this module use a single 1-indexed convention:
- ``1 .. len(steps)`` represents a matched step on the ladder (``1`` is the best/first step).
- ``None`` represents a track or candidate that matches no step on the ladder.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

# Two- and three-letter codes of the same language, as mkvmerge may write them (fre/fra/fr).
# mkvmerge's older three-letter language codes, as the two-letter ones --a-lang and the page use
LANGS = {
    "fre": "fr",
    "fra": "fr",
    "eng": "en",
    "ger": "de",
    "deu": "de",
    "spa": "es",
    "ita": "it",
    "jpn": "ja",
    "por": "pt",
    "dut": "nl",
    "nld": "nl",
    "kor": "ko",
    "chi": "zh",
    "zho": "zh",
    "rus": "ru",
    "swe": "sv",
}

CODECS: tuple[str, ...] = ("AVC", "HEVC", "AV1", "VP9", "VP8", "VC1")
RANGES: tuple[str, ...] = (
    "SDR",
    "HDR10",
    "HDR10P",
    "DV",
    "HLG",
    "HYBRID",
)  # HYBRID: Downloader merges a DV track onto an HDR10 one
HDR_BASES: tuple[str, ...] = ("HDR10", "HDR10P")
HYBRID_ALIASES: frozenset[str] = frozenset({"HYBRID", "DV+HDR10", "DV+HDR10P"})

HEIGHTS: tuple[int, ...] = (
    4320,
    2160,
    1440,
    1080,
    720,
    576,
    540,
    480,
    360,
    240,
)  # Standard resolution classes

HDR_RANK: dict[str, int] = {
    "HYBRID": 5,
    "DV": 4,
    "HDR10P": 3,
    "HDR10": 2,
    "HLG": 1,
    "SDR": 0,
    "": 0,
}

EVERY_TRACK: dict[str, Any] = {
    "name": "every track",
    "steps": [{"codec": "", "range": ""}],
}

BUILTIN_LADDERS: list[dict[str, Any]] = [
    {
        "name": "1080p",
        "steps": [
            {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080},
            {"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080},
            {"codec": "AVC", "range": "SDR", "min": 720, "max": 720},
            {"codec": "HEVC", "range": "SDR", "min": 720, "max": 720},
        ],
    },
    {
        "name": "4K, then 1080p",
        "steps": [
            {"codec": "", "range": "DV", "min": 2160, "max": 0},
            {"codec": "", "range": "HDR10", "min": 2160, "max": 0},
            {"codec": "", "range": "SDR", "min": 2160, "max": 0},
            {"codec": "", "range": "SDR", "min": 1080, "max": 1080},
        ],
    },
    {"name": "Archival", "steps": [{"codec": "", "range": "", "min": 0, "max": 0}]},
]

_CODEC_ALIASES: dict[str, str] = {
    "H264": "AVC",
    "H.264": "AVC",
    "X264": "AVC",
    "H265": "HEVC",
    "H.265": "HEVC",
    "X265": "HEVC",
    "H266": "VVC",
    "H.266": "VVC",
}

_TOKEN_SPLIT_RE = re.compile(r"[,\s]+")


# ---- Normalization ----


def norm_codec_name(value: object) -> str:
    """Normalize a video codec string to Downloader's canonical short name."""
    raw = str(value or "").strip().upper()
    return _CODEC_ALIASES.get(raw, raw)


def norm_range_name(value: object) -> str:
    """Normalize a dynamic-range string (uppercased, ``HDR10+`` -> ``HDR10P``)."""
    return str(value or "").strip().upper().replace("HDR10+", "HDR10P")


def is_hybrid_range(value: object) -> bool:
    """Return True when ``value`` (str or iterable of tokens) requests a Hybrid DV range."""
    if isinstance(value, str):
        tokens = [norm_range_name(tok) for tok in _TOKEN_SPLIT_RE.split(value) if tok.strip()]
    elif isinstance(value, (list, tuple, set, frozenset)):
        tokens = [norm_range_name(tok) for tok in value if str(tok or "").strip()]
    else:
        return False
    return any(tok in HYBRID_ALIASES for tok in tokens)


def ladder_uses_hybrid(ladder: Mapping[str, Any] | None) -> bool:
    """Return True when any step in ``ladder`` requests a HYBRID dynamic range."""
    if not isinstance(ladder, Mapping):
        return False
    return any(
        isinstance(step, Mapping) and norm_range_name(step.get("range")) == "HYBRID"
        for step in (ladder.get("steps") or ())
    )


def _validate_step(step: int | None, name: str = "ladder_step") -> int | None:
    if step is None:
        return None
    if isinstance(step, bool) or not isinstance(step, int) or step < 1:
        raise ValueError(f"{name} must be a 1-indexed positive integer or None, got {step!r}")
    return step


# ---- Track metrics & canonical ranking keys ----


def eq_height(track: Mapping[str, Any] | None) -> int:
    """A track's resolution class as ladders read it.

    Takes the track's height or its 16:9 width-equivalent height, snapping values within 2% of a
    standard class to that class (e.g. 1920x800 and 1918x802 -> 1080, 3840x1920 -> 2160). A height
    already on a standard class stays there when the width-equivalent is slightly above it without
    hitting another standard class (e.g. 1998x1080 -> 1080).
    """
    if not isinstance(track, Mapping):
        return 0

    def _classed(value: float) -> int:
        return next((h for h in HEIGHTS if abs(value - h) <= h * 0.02), int(value))

    by_height = _classed(int(track.get("height") or 0))
    by_width = _classed(int(track.get("width") or 0) * 9 / 16)
    return (
        by_height
        if by_height in HEIGHTS and by_width not in HEIGHTS and by_width < by_height * 1.25
        else max(by_height, by_width)
    )


def track_hdr_rank(track: Mapping[str, Any] | None) -> int:
    """Canonical layers-aware HDR rank (HYBRID=5 > DV=4 > HDR10P=3 > HDR10=2 > HLG=1 > SDR=0)."""
    if not isinstance(track, Mapping):
        return 0
    layers = track.get("layers")
    if isinstance(layers, (list, tuple, set, frozenset)) and layers:
        norm_layers = {norm_range_name(layer) for layer in layers if layer}
        if "DV" in norm_layers and bool(norm_layers & set(HDR_BASES)):
            return HDR_RANK["HYBRID"]
        if norm_layers:
            return max(HDR_RANK.get(layer, 0) for layer in norm_layers)
    raw_range = norm_range_name(track.get("range"))
    if raw_range in HYBRID_ALIASES:
        return HDR_RANK["HYBRID"]
    return HDR_RANK.get(raw_range, 0)


def audio_layout(channels: object) -> tuple[int, ...]:
    """Parse an audio channel specification (e.g. ``'5.1.4'``, ``2.0``) into a comparable tuple."""
    parts = tuple(int(part) for part in str(channels or 0).split(".") if part.isdigit())
    return parts or (0,)


def video_track_rank_key(track: Mapping[str, Any]) -> tuple[int, int, int]:
    """Canonical video track rank tuple: equivalent height, HDR rank, bitrate."""
    return (eq_height(track), track_hdr_rank(track), int(track.get("bitrate") or 0))


def audio_track_rank_key(track: Mapping[str, Any]) -> tuple[tuple[int, ...], bool, int]:
    """Canonical audio track rank tuple: channel layout, Atmos flag, bitrate."""
    return (audio_layout(track.get("channels")), bool(track.get("atmos")), int(track.get("bitrate") or 0))


def compact_video_track(track: Mapping[str, Any]) -> dict[str, Any]:
    """Reduce a raw video track dict to the compact cache-safe representation."""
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


def best_track_from_quality(quality_data: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Extract the highest-ranked video track from a persisted season quality payload."""
    if not isinstance(quality_data, Mapping):
        return None
    raw_tracks = quality_data.get("tracks")
    if isinstance(raw_tracks, Sequence) and not isinstance(raw_tracks, (str, bytes)):
        valid = [dict(t) for t in raw_tracks if isinstance(t, Mapping)]
        if valid:
            return max(valid, key=video_track_rank_key)
    height = int(quality_data.get("height") or 0)
    width = int(quality_data.get("width") or 0)
    codec = str(quality_data.get("codec") or "")
    range_name = str(quality_data.get("range") or "")
    bitrate = int(quality_data.get("bitrate") or 0)
    raw_layers = quality_data.get("layers")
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


# ---- Request filtering & track selection ----


def parts_satisfy_hybrid(parts: Sequence[Mapping[str, Any]], *, generate_dv: bool = False) -> bool:
    """Return True if any part in ``parts`` has video tracks capable of producing a Hybrid DV output."""
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        vids = [t for t in (part.get("video") or ()) if isinstance(t, Mapping)]
        p_ranges = {norm_range_name(t.get("range")) for t in vids}
        if ("DV" in p_ranges and bool(set(HDR_BASES) & p_ranges)) or (generate_dv and "HDR10P" in p_ranges):
            return True
        if any(track_hdr_rank(t) == HDR_RANK["HYBRID"] for t in vids):
            return True
    return False


def requested_heights(req: Mapping[str, object]) -> list[int]:
    """The heights ``quality`` asks for, in order, without the entries that are not a height."""
    raw = req.get("quality")
    items = raw if isinstance(raw, (list, tuple, set, frozenset)) else [raw]
    texts = [str(item).strip().rstrip("pP") for item in items]
    return [int(text) for text in texts if text.isdigit() and int(text) > 0]


def filter_parts_for_request(
    parts: Sequence[Mapping[str, Any]],
    req: Mapping[str, object] | None,
) -> list[dict[str, Any]]:
    """Filter each part's video tracks by effective constraints in ``req`` (quality, vcodec, range, bitrate)."""
    raw_parts = [dict(p) for p in parts if isinstance(p, Mapping)]
    if not req:
        return raw_parts

    allowed_q = set(requested_heights(req))

    raw_vc = req.get("vcodec")
    allowed_vc: set[str] = set()
    if raw_vc is not None:
        vc_items = raw_vc if isinstance(raw_vc, (list, tuple, set, frozenset)) else [raw_vc]
        allowed_vc = {norm_codec_name(item) for item in vc_items if str(item or "").strip()}

    raw_r = req.get("range") if req.get("range") is not None else req.get("range_")
    allowed_r: set[str] = set()
    if raw_r is not None:
        r_items = raw_r if isinstance(raw_r, (list, tuple, set, frozenset)) else [raw_r]
        allowed_r = {norm_range_name(item) for item in r_items if str(item or "").strip()}
    if "AUTO" in allowed_r:
        allowed_r = set()

    exact_br: int | None = None
    raw_exact_br = req.get("vbitrate")
    if raw_exact_br is not None and not isinstance(raw_exact_br, bool):
        br_item = (
            next(iter(raw_exact_br), None) if isinstance(raw_exact_br, (list, tuple, set, frozenset)) else raw_exact_br
        )
        if isinstance(br_item, int) and not isinstance(br_item, bool):
            if br_item > 0:
                exact_br = br_item
        elif isinstance(br_item, str) and br_item.strip().isdigit() and int(br_item.strip()) > 0:
            exact_br = int(br_item.strip())

    br_bounds: tuple[int, int] | None = None
    if raw_br := str(req.get("vbitrate_range") or "").strip():
        if m := re.fullmatch(r"(\d+)\s*-\s*(\d+)", raw_br):
            br_bounds = (int(m[1]), int(m[2]))

    if not (allowed_q or allowed_vc or allowed_r or exact_br is not None or br_bounds):
        return raw_parts

    want_hybrid = bool(allowed_r & HYBRID_ALIASES)
    plain_r = allowed_r - HYBRID_ALIASES
    gen_dv = bool(req.get("generate_dv"))

    def _apply_range_filter(cands: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        part_ranges = {norm_range_name(t.get("range")) for t in cands}
        hybrid_ok = want_hybrid and (
            ("DV" in part_ranges and bool(set(HDR_BASES) & part_ranges))
            or (gen_dv and "HDR10P" in part_ranges)
            or any(track_hdr_rank(t) == HDR_RANK["HYBRID"] for t in cands)
        )
        kept: list[Mapping[str, Any]] = []
        for t in cands:
            tr = norm_range_name(t.get("range"))
            layers = {norm_range_name(layer) for layer in (t.get("layers") or ()) if layer}
            if tr in plain_r or bool(layers & plain_r):
                kept.append(t)
            elif hybrid_ok and (
                tr in ("DV", *HDR_BASES) or tr in HYBRID_ALIASES or ("DV" in layers and bool(set(HDR_BASES) & layers))
            ):
                kept.append(t)
        return kept

    filtered: list[dict[str, Any]] = []
    for part in raw_parts:
        tracks: list[Mapping[str, Any]] = [t for t in (part.get("video") or ()) if isinstance(t, Mapping)]
        if allowed_q:
            tracks = [t for t in tracks if int(t.get("height") or 0) in allowed_q or eq_height(t) in allowed_q]
        if allowed_vc:
            tracks = [t for t in tracks if norm_codec_name(t.get("codec")) in allowed_vc]
        if allowed_r:
            tracks = _apply_range_filter(tracks)
        if exact_br is not None:
            if want_hybrid:
                tracks = [
                    t
                    for t in tracks
                    if norm_range_name(t.get("range")) == "DV"
                    or (t.get("bitrate") is not None and int(t.get("bitrate") or 0) == exact_br)
                ]
                if not any(norm_range_name(t.get("range")) != "DV" for t in tracks):
                    tracks = []
            else:
                tracks = [t for t in tracks if t.get("bitrate") is not None and int(t.get("bitrate") or 0) == exact_br]
        if br_bounds is not None:
            lo, hi = br_bounds
            tracks = [t for t in tracks if t.get("bitrate") is None or lo <= int(t.get("bitrate") or 0) <= hi]
        if allowed_r and want_hybrid and (exact_br is not None or br_bounds is not None):
            tracks = _apply_range_filter(tracks)
        filtered.append({**part, "video": [dict(t) for t in tracks]})
    return filtered


def best_video_track(
    parts: Sequence[Mapping[str, Any]],
    req: Mapping[str, object] | None = None,
) -> dict[str, Any] | None:
    """Return the highest-ranked video track across ``parts`` (optionally filtered by ``req``)."""
    scoped = filter_parts_for_request(parts, req) if req else parts
    videos = [
        dict(t)
        for part in scoped
        if isinstance(part, Mapping)
        for t in (part.get("video") or ())
        if isinstance(t, Mapping)
    ]
    return max(videos, key=video_track_rank_key, default=None)


def best_audio_track(parts: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Return the highest-ranked audio track across ``parts``."""
    audios = [
        dict(t)
        for part in parts
        if isinstance(part, Mapping)
        for t in (part.get("audio") or ())
        if isinstance(t, Mapping)
    ]
    return max(audios, key=audio_track_rank_key, default=None)


def common_language(order: Sequence[str], parts: Sequence[Sequence[Mapping[str, Any]]]) -> str | None:
    """The first language of ``order`` every part has a non-forced track in (exact match, then base language)."""

    def _base(code: str) -> str:
        return code.lower().split("-")[0]

    have = [
        {str(t["language"]) for t in p if isinstance(t, Mapping) and t.get("language") and not t.get("forced")}
        for p in parts
    ]
    for same in (lambda a, b: a.lower() == b.lower(), lambda a, b: _base(a) == _base(b)):
        if hit := next(
            (w for w in order if all(any(same(h, w) for h in langs) for langs in have)),
            None,
        ):
            return hit
    return None


def first_language(order: Sequence[str], tracks: Sequence[Mapping[str, Any]]) -> str | None:
    """The first language of ``order`` present in ``tracks`` (non-forced; exact match, then base language)."""
    have = [str(t["language"]) for t in tracks if isinstance(t, Mapping) and t.get("language") and not t.get("forced")]

    def _base(code: str) -> str:
        return code.lower().split("-")[0]

    for same in (lambda a, b: a.lower() == b.lower(), lambda a, b: _base(a) == _base(b)):
        for wanted in order:
            if hit := next((h for h in have if same(h, wanted)), None):
                return hit
    return None


# ---- Ladder evaluation (1-indexed everywhere) ----


def fits(step: Mapping[str, Any], track: Mapping[str, Any]) -> bool:
    """Return True when ``track`` satisfies ``step``'s codec, range, height, and bitrate constraints."""
    height = eq_height(track)
    step_range = norm_range_name(step.get("range"))
    raw_layers = track.get("layers")
    layers = (
        {norm_range_name(layer) for layer in raw_layers if layer}
        if isinstance(raw_layers, (list, tuple, set, frozenset))
        else set()
    )
    track_range = norm_range_name(track.get("range"))

    if step_range == "HYBRID":
        if layers:
            ranged = "DV" in layers and any(b in layers for b in HDR_BASES)
        else:
            ranged = track_range in ("DV", *HDR_BASES) or track_range in HYBRID_ALIASES
    elif step_range:
        if len(layers) > 1:
            ranged = step_range in layers or track_range == step_range
        elif track_range:
            ranged = track_range == step_range
        else:
            ranged = step_range in layers
    else:
        ranged = True

    step_codec = norm_codec_name(step.get("codec"))
    track_codec = norm_codec_name(track.get("codec"))
    return (
        (not step_codec or track_codec == step_codec)
        and ranged
        and height >= int(step.get("min") or 0)
        and (not step.get("max") or height <= int(step["max"]))
        and (not step.get("max_kbps") or int(track.get("bitrate") or 0) <= int(step["max_kbps"]))
    )


def climb(
    ladder: Mapping[str, Any],
    episodes: Sequence[Mapping[str, Any]],
    generate_dv: bool = False,
) -> tuple[int, dict[str, Any]] | None:
    """Return ``(1-indexed step number, best track)`` for the first step every part satisfies, or ``None``.

    When ``generate_dv`` is True, an HDR10+ track alone satisfies a HYBRID step.
    """

    def _hybrid(tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ranges = {norm_range_name(t.get("range")) for t in tracks}
        if "DV" in ranges and bool(set(HDR_BASES) & ranges):
            return tracks
        layered = [t for t in tracks if track_hdr_rank(t) == HDR_RANK["HYBRID"]]
        if layered:
            return layered
        return [t for t in tracks if norm_range_name(t.get("range")) == "HDR10P"] if generate_dv else []

    valid_eps = [ep for ep in episodes if isinstance(ep, Mapping)]
    for number, step in enumerate(ladder.get("steps") or (), 1):
        if not isinstance(step, Mapping):
            continue
        found = [
            [dict(t) for t in (ep.get("video") or ()) if isinstance(t, Mapping) and fits(step, t)] for ep in valid_eps
        ]
        if norm_range_name(step.get("range")) == "HYBRID":
            found = [_hybrid(f) for f in found]
        if found and all(found):
            return number, max(found[0], key=lambda t: (eq_height(t), int(t.get("bitrate") or 0)))
    return None


def blind_step(
    ladder: Mapping[str, Any],
    episodes: Sequence[Mapping[str, Any]],
    found: tuple[int, Mapping[str, Any]] | None,
) -> tuple[int, dict[str, Any]] | None:
    """Return ``(1-indexed step number, step)`` for the first unlisted-codec step above ``found`` on a blind ladder."""
    if not ladder.get("blind"):
        return None
    steps = list(ladder.get("steps") or ())
    if found is not None:
        matched_num = _validate_step(found[0], "found[0]")
        assert matched_num is not None
        higher = steps[: matched_num - 1]
    else:
        higher = steps
    listed = {
        norm_codec_name(t.get("codec"))
        for ep in episodes
        if isinstance(ep, Mapping)
        for t in (ep.get("video") or ())
        if isinstance(t, Mapping) and t.get("codec")
    }
    return next(
        (
            (i, dict(st))
            for i, st in enumerate(higher, 1)
            if isinstance(st, Mapping) and st.get("codec") and norm_codec_name(st["codec"]) not in listed
        ),
        None,
    )


def step_of(ladder: Mapping[str, Any], track: Mapping[str, Any]) -> int | None:
    """Return the 1-indexed step number of the first step in ``ladder`` that ``track`` fits, or ``None``."""
    steps = ladder.get("steps") or ()
    return next(
        (i for i, step in enumerate(steps, 1) if isinstance(step, Mapping) and fits(step, track)),
        None,
    )


def map_tracks_to_ladder(
    shared_ladder: Mapping[str, Any],
    parts: Sequence[Mapping[str, Any]],
    generate_dv: bool = False,
    *,
    source_step: Mapping[str, Any] | None = None,
    selected_track: Mapping[str, Any] | None = None,
    req: Mapping[str, object] | None = None,
) -> tuple[int, dict[str, Any]] | None:
    """Evaluate ``parts`` against ``shared_ladder`` via ``climb`` so HYBRID requires both DV and HDR10/HDR10P.

    When ``selected_track`` is given (cross-ladder ranking), restrict ``parts`` to the tracks the
    source's own ladder request will actually select rather than every track fitting ``source_step``.
    """
    raw_parts = [dict(p) for p in parts if isinstance(p, Mapping)]
    if selected_track is not None:
        eff_req: dict[str, object] = {"generate_dv": generate_dv}
        if height := (int(selected_track.get("height") or 0) or eq_height(selected_track)):
            eff_req["quality"] = [height]
        if codec := selected_track.get("codec"):
            eff_req["vcodec"] = [codec]
        raw_req_r = req.get("range") if req is not None else None
        if raw_req_r is None and req is not None:
            raw_req_r = req.get("range_")
        req_r_items = (
            raw_req_r
            if isinstance(raw_req_r, (list, tuple, set, frozenset))
            else ([raw_req_r] if raw_req_r is not None else [])
        )
        req_ranges = [str(r).strip() for r in req_r_items if norm_range_name(r) and norm_range_name(r) != "AUTO"]
        if req_ranges:
            eff_req["range"] = req_ranges
        elif source_step is not None and norm_range_name(source_step.get("range")) == "HYBRID":
            eff_req["range"] = ["HYBRID"]
        elif selected_track.get("range"):
            eff_req["range"] = [selected_track["range"]]
        if source_step is not None and source_step.get("max_kbps"):
            eff_req["vbitrate_range"] = f"0-{source_step['max_kbps']}"
        scoped = filter_parts_for_request(raw_parts, eff_req)
        picked_scoped: list[dict[str, Any]] = []
        is_hybrid = eff_req.get("range") == ["HYBRID"]
        for part in scoped:
            vids = list(part.get("video") or ())
            if not vids:
                picked_scoped.append({**part, "video": []})
                continue
            if is_hybrid:
                chosen: list[dict[str, Any]] = []
                dv_vids = [t for t in vids if norm_range_name(t.get("range")) == "DV"]
                hdr_vids = [t for t in vids if norm_range_name(t.get("range")) in HDR_BASES]
                if dv_vids:
                    chosen.append(max(dv_vids, key=lambda t: (eq_height(t), int(t.get("bitrate") or 0))))
                if hdr_vids:
                    chosen.append(max(hdr_vids, key=lambda t: (eq_height(t), int(t.get("bitrate") or 0))))
                picked_scoped.append({**part, "video": chosen})
            else:
                best = max(vids, key=lambda t: (eq_height(t), int(t.get("bitrate") or 0)))
                picked_scoped.append({**part, "video": [best]})
        scoped = picked_scoped
    elif source_step is not None:
        scoped = [{**p, "video": [t for t in (p.get("video") or ()) if fits(source_step, t)]} for p in raw_parts]
    else:
        scoped = raw_parts
    return climb(shared_ladder, scoped, generate_dv)


# ---- Label formatting & track summaries ----


def step_label(step: Mapping[str, Any]) -> str:
    """Human-readable label for a quality ladder step."""
    height = (
        f"{step.get('min') or 0}-{step['max']}p"
        if step.get("max") and step.get("max") != step.get("min")
        else f"{step['max']}p"
        if step.get("max")
        else f"{step['min']}p and up"
        if step.get("min")
        else "any height"
    )
    return " ".join(
        filter(
            None,
            [
                height,
                step.get("codec") or "any codec",
                step.get("range") or "any range",
                f"up to {step['max_kbps']} kbps" if step.get("max_kbps") else "",
            ],
        )
    )


def track_label(track: Mapping[str, Any] | None) -> str:
    """Human-readable label for a video track (e.g. ``'2160p HEVC DV + HDR10P'``)."""
    if not isinstance(track, Mapping):
        return ""
    layers = track.get("layers") or []
    range_text = " + ".join(str(layer) for layer in layers) if len(layers) > 1 else str(track.get("range") or "?")
    return f"{eq_height(track) or '?'}p {track.get('codec') or '?'} {range_text}"


def audio_label(track: Mapping[str, Any] | None) -> str:
    """Human-readable label for an audio track (e.g. ``'DD+ 5.1 Atmos'``)."""
    if not isinstance(track, Mapping):
        return ""
    codec = str(track.get("codec_display") or track.get("codec") or "").strip()
    channels = str(track["channels"]).strip() if track.get("channels") else ""
    atmos = "Atmos" if track.get("atmos") and "atmos" not in codec.lower() else ""
    return " ".join(part for part in (codec, channels, atmos) if part)


def summarize_tracks(parts: Sequence[Mapping[str, Any]]) -> dict[str, str] | None:
    """Best video and audio labels across listed parts, or None when neither track kind is present."""
    best_video = best_video_track(parts)
    best_audio = best_audio_track(parts)
    v_label = track_label(best_video) if best_video is not None else ""
    a_label = audio_label(best_audio) if best_audio is not None else ""
    if not v_label and not a_label:
        return None
    return {"video": v_label, "audio": a_label}


def extract_season_quality(
    parts: Sequence[Mapping[str, Any]],
    *,
    ladder: Mapping[str, Any] | None,
    generate_dv: bool = False,
) -> dict[str, Any]:
    """Summarize best video/audio quality, matched ladder step, and compact video tracks for a season."""
    video_tracks: list[dict[str, Any]] = [
        dict(t)
        for part in parts
        if isinstance(part, Mapping)
        for t in (part.get("video") or ())
        if isinstance(t, Mapping)
    ]
    best_audio = best_audio_track(parts)
    best_video = max(video_tracks, key=video_track_rank_key, default=None)

    seen_tracks: set[tuple[int, str, str, tuple[str, ...], int]] = set()
    compact_tracks: list[dict[str, Any]] = []
    for track in sorted(video_tracks, key=video_track_rank_key, reverse=True):
        compact = compact_video_track(track)
        key = (
            eq_height(compact),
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
        climbed = climb(ladder, [dict(p) for p in parts if isinstance(p, Mapping)], bool(generate_dv))
        if climbed is not None:
            step = int(climbed[0])
            matched_compact = compact_video_track(climbed[1])
            matched_video = track_label(climbed[1])

    best_compact = compact_video_track(best_video) if best_video is not None else None
    return {
        "video": track_label(best_video) if best_video is not None else "",
        "audio": audio_label(best_audio),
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


def evaluate_season_quality(
    quality_data: Mapping[str, Any] | None,
    *,
    ladder: Mapping[str, Any] | None,
    generate_dv: bool = False,
) -> tuple[int | None, dict[str, Any] | None, str]:
    """Evaluate a cached season quality payload against ``ladder`` -> ``(step, track, video_label)``."""
    if not isinstance(quality_data, Mapping):
        return None, None, ""
    if isinstance(ladder, Mapping) and ladder.get("steps"):
        raw_tracks = quality_data.get("tracks")
        if isinstance(raw_tracks, Sequence) and not isinstance(raw_tracks, (str, bytes)) and raw_tracks:
            tracks = [dict(t) for t in raw_tracks if isinstance(t, Mapping)]
            climbed = climb(ladder, [{"video": tracks}], bool(generate_dv))
            if climbed is not None:
                step = int(climbed[0])
                track = dict(climbed[1])
                return step, track, track_label(track)
            best = best_track_from_quality(quality_data)
            label = str(quality_data.get("video") or "") or track_label(best)
            return None, best, label
        cached_step = quality_data.get("step")
        fallback_step = (
            int(cached_step)
            if isinstance(cached_step, int) and not isinstance(cached_step, bool) and cached_step > 0
            else None
        )
        matched_raw = quality_data.get("matched_track")
        fallback_track = (
            dict(matched_raw) if isinstance(matched_raw, Mapping) else best_track_from_quality(quality_data)
        )
        label = (
            str(quality_data.get("matched_video") or "")
            if fallback_step is not None and quality_data.get("matched_video")
            else str(quality_data.get("video") or "") or track_label(fallback_track)
        )
        return fallback_step, fallback_track, label

    best = best_track_from_quality(quality_data)
    label = str(quality_data.get("video") or "") or track_label(best)
    return None, best, label


# ---- Canonical candidate ranking & upgrade comparison ----


def candidate_rank_key(
    *,
    ladder_step: int | None,
    ladder: Mapping[str, Any] | None = None,
    has_ladder: bool | None = None,
    track: Mapping[str, Any] | None = None,
    priority: int = 0,
    has_error: bool = False,
    tie_breaker: str = "",
    priority_before_bitrate: bool = True,
) -> tuple[int | str, ...]:
    """Canonical quality-first, then priority sort key (smaller tuple is better).

    ``ladder_step`` is 1-indexed (``1..len(steps)``), or ``None`` when no step matched.
    """
    validated_step = _validate_step(ladder_step, "ladder_step")
    use_ladder = (ladder is not None) if has_ladder is None else bool(has_ladder)
    height = eq_height(track) if track else 0
    hdr = track_hdr_rank(track)
    bitrate = int((track or {}).get("bitrate") or 0)

    if use_ladder:
        missing_step = (len(ladder.get("steps") or ()) + 1) if isinstance(ladder, Mapping) else 9999
        if validated_step is not None:
            step = validated_step
            unknown = 0
        else:
            step = missing_step
            unknown = 0 if track is not None else 1
        return (unknown, step, int(has_error), priority, -height, -hdr, -bitrate, tie_breaker)

    unknown = 0 if (track is not None and not has_error) else 1
    if priority_before_bitrate:
        return (unknown, int(has_error), -height, -hdr, priority, -bitrate, tie_breaker)
    return (unknown, int(has_error), -height, -hdr, -bitrate, priority, tie_breaker)


def rank_candidates(
    candidates: Sequence[Mapping[str, Any]],
    *,
    ladder: Mapping[str, Any] | None,
    priority_fn: Callable[[str], int] | None = None,
) -> list[dict[str, Any]]:
    """Return copies of ``candidates`` ordered best-first by canonical quality, then service priority."""

    def _key(cand: Mapping[str, Any]) -> tuple[int | str, ...]:
        raw_show = cand.get("show")
        service = str(cand.get("service") or (raw_show.get("service") if isinstance(raw_show, Mapping) else "") or "")
        step = cand["ladder_step"] if "ladder_step" in cand else cand.get("step")
        track = cand.get("track")
        prio = priority_fn(service) if priority_fn is not None else 0
        return candidate_rank_key(
            ladder_step=step,
            ladder=ladder,
            track=track if isinstance(track, Mapping) else None,
            priority=prio,
        )

    return [dict(cand) for cand in sorted(candidates, key=_key)]


def should_upgrade_candidate(
    *,
    current_step: int | None,
    candidate_step: int | None,
    current_priority: int | None = None,
    candidate_priority: int | None = None,
    allow_service_priority_upgrade: bool = True,
) -> tuple[bool, str]:
    """Decide whether a candidate should replace an existing file using 1-indexed steps (``None`` = unmatched)."""
    cur = _validate_step(current_step, "current_step")
    cand = _validate_step(candidate_step, "candidate_step")
    if cand is None:
        return False, ""
    if cur is None or cand < cur:
        return True, "quality"
    if (
        cand == cur
        and allow_service_priority_upgrade
        and current_priority is not None
        and candidate_priority is not None
        and candidate_priority < current_priority
    ):
        return True, "service"
    return False, ""

"""Shared Brightcove CODE cue-point chapter parsing."""

from __future__ import annotations

import math
import re

from downstream.downloader.core.tracks import Chapter, Chapters

__all__ = [
    "BRIGHTCOVE_CHAPTER_NAMES",
    "MAX_CHAPTER_TIMESTAMP_MS",
    "parse_brightcove_cue_points",
]

BRIGHTCOVE_CHAPTER_NAMES: dict[str, str] = {
    "intro": "Intro",
    "introstart": "Intro",
    "recap": "Recap",
    "recapstart": "Recap",
    "credits": "Credits",
    "creditsstart": "Credits",
    "endcredits": "Credits",
}

# Chapter only accepts timestamps with two-digit hours (< 100h).
MAX_CHAPTER_TIMESTAMP_MS = 100 * 60 * 60 * 1000

_NUMBERED_CHAPTER_RE = re.compile(
    r"chapter[ \t]+([0-9]+)([ \t]*[:–—-][ \t]*\S[^\r\n]*)?",
    re.IGNORECASE,
)


def _parse_positive_duration_ms(raw_duration: object) -> float | None:
    if not isinstance(raw_duration, (int, float)) or isinstance(raw_duration, bool):
        return None
    try:
        parsed = float(raw_duration)
    except OverflowError:
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def parse_brightcove_cue_points(
    raw_cues: object,
    *,
    duration_ms: object = None,
    allow_numbered_chapters: bool = False,
) -> Chapters:
    """Convert Brightcove ``CODE`` cue points into sorted, deduplicated chapters.

    ``AD`` cue points, malformed/non-finite timestamps, timestamps outside
    ``[0, 100h)`` or at/beyond ``duration_ms``, and unencodable names are skipped.
    """
    if not isinstance(raw_cues, list):
        return Chapters()

    parsed_duration_ms = _parse_positive_duration_ms(duration_ms)
    chapters: dict[int, Chapter] = {}
    for raw_cue in raw_cues:
        if not isinstance(raw_cue, dict) or str(raw_cue.get("type", "")).upper() != "CODE":
            continue
        raw_name = raw_cue.get("name")
        if not isinstance(raw_name, str):
            continue
        name = raw_name.strip()
        marker = re.sub(r"[^a-z]", "", name.casefold())
        chapter_name = BRIGHTCOVE_CHAPTER_NAMES.get(marker)
        if chapter_name is None and allow_numbered_chapters:
            chapter_match = _NUMBERED_CHAPTER_RE.fullmatch(name)
            if chapter_match is not None:
                chapter_name = name if chapter_match.group(2) else f"Chapter {chapter_match.group(1)}"
        if chapter_name is None:
            continue
        try:
            chapter_name.encode("utf-8")
        except UnicodeEncodeError:
            continue

        raw_time = raw_cue.get("time")
        if not isinstance(raw_time, (int, float)) or isinstance(raw_time, bool):
            continue
        try:
            seconds = float(raw_time)
        except OverflowError:
            continue
        if not math.isfinite(seconds) or seconds < 0:
            continue
        milliseconds = seconds * 1000
        if not math.isfinite(milliseconds):
            continue
        timestamp_ms = round(milliseconds)
        if not 0 <= timestamp_ms < MAX_CHAPTER_TIMESTAMP_MS:
            continue
        if parsed_duration_ms is not None and timestamp_ms >= parsed_duration_ms:
            continue
        chapters.setdefault(timestamp_ms, Chapter(timestamp_ms, chapter_name))

    return Chapters(sorted(chapters.values(), key=lambda chapter: chapter.timestamp))

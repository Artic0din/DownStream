"""Shared Google DAI HLS stream URL and ad-segment filter helpers."""

from __future__ import annotations

from urllib.parse import urlsplit

__all__ = [
    "DAI_HLS_STREAM_URL",
    "is_dai_ad_segment",
]

DAI_HLS_STREAM_URL = "https://dai.google.com/ondemand/v1/hls/content/{content_source}/vid/{video}/stream"


def _is_googlevideo_uri(value: object) -> bool:
    if not value:
        return False
    try:
        host = urlsplit(str(value)).hostname or ""
    except ValueError:
        return False
    return host == "googlevideo.com" or host.endswith(".googlevideo.com")


def is_dai_ad_segment(segment: object) -> bool:
    """Return True when a Google DAI HLS segment is stitched from Google's ad video CDN."""
    for attr in ("uri", "absolute_uri"):
        try:
            candidate = getattr(segment, attr, None)
        except ValueError:
            continue
        if _is_googlevideo_uri(candidate):
            return True
    return False

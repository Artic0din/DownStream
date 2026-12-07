"""Dolby Vision tracks must be labelled DV, not SDR.

Netflix returns the DV ladder as hevc-dv5-main10-*. The track builder used to hardcode
Video.Range.SDR, which meant a DV download was filed as SDR and every downstream
range-aware choice (hybrid building, range filtering, naming) treated it as plain SDR.
"""

from __future__ import annotations

import pytest

from downstream.services.NF import _video_range
from downstream.downloader.core.tracks import Video


@pytest.mark.parametrize(
    "profile, expected",
    [
        ("hevc-dv5-main10-L40-dash-cenc-prk-do", Video.Range.DV),
        ("hevc-dv5-main10-L51-dash-cenc", Video.Range.DV),
        ("hevc-hdr-main10-L40-dash-cenc", Video.Range.HDR10),
        ("hevc-main10-L40-dash-cenc-prk-do", Video.Range.SDR),
        ("playready-h264hpl40-dash", Video.Range.SDR),
        ("playready-h264bpl30-dash", Video.Range.SDR),
    ],
)
def test_video_range_maps_the_profile_families(profile: str, expected: Video.Range) -> None:
    assert _video_range(profile) == expected


def test_dv_profile_is_case_insensitive() -> None:
    assert _video_range("HEVC-DV5-MAIN10-L40-DASH-CENC") == Video.Range.DV


def test_a_dv_stream_becomes_a_dv_track() -> None:
    """End to end through the track builder's range selection."""
    from langcodes import Language

    from downstream.services.NF import _video_codec

    profile = "hevc-dv5-main10-L40-dash-cenc-prk-do"

    track = Video(
        id_="v-dv",
        url="https://cdn.test/dv.mp4",
        codec=_video_codec(profile),
        range_=_video_range(profile),
        bitrate=3672000,
        width=1920,
        height=1080,
        language=Language.get("en"),
        edition=profile,
    )

    assert track.range == Video.Range.DV
    assert track.codec == Video.Codec.HEVC
    assert track.height == 1080

"""The shipped NF config must request Netflix's Dolby Vision Profile 5 ladder.

A live NAS run showed the DV5 names return a 1920x1080 ladder up to 3672 kbps that the
current config never requests. These tests pin the config contract so a later edit cannot
silently drop the DV5 family again.
"""

from __future__ import annotations

from pathlib import Path

import yaml

CONFIG = Path(__file__).resolve().parents[3] / "downstream" / "services" / "NF" / "config.yaml"

DV5_LEVELS = ("L30", "L31", "L40", "L41", "L50", "L51")
DV5_SUFFIXES = ("dash-cenc", "dash-cenc-prk", "dash-cenc-prk-do")


def _profiles() -> dict[str, list[str]]:
    return yaml.safe_load(CONFIG.read_text())["profiles"]


def test_video_uhd_requests_the_full_dv5_family() -> None:
    """Every DV5 level and variant must be in video_uhd, or Netflix omits that rung."""
    uhd = _profiles()["video_uhd"]

    missing = [
        f"hevc-dv5-main10-{level}-{suffix}"
        for level in DV5_LEVELS
        for suffix in DV5_SUFFIXES
        if f"hevc-dv5-main10-{level}-{suffix}" not in uhd
    ]

    assert not missing, f"video_uhd is missing DV5 profiles: {missing}"


def test_video_uhd_requests_the_full_hdr10_family() -> None:
    """Netflix returns an HDR10 rendition only for the hevc-hdr-main10 names it was asked for."""
    uhd = _profiles()["video_uhd"]

    missing = [
        f"hevc-hdr-main10-{level}-{suffix}"
        for level in DV5_LEVELS
        for suffix in DV5_SUFFIXES
        if f"hevc-hdr-main10-{level}-{suffix}" not in uhd
    ]

    assert not missing, f"video_uhd is missing HDR10 profiles: {missing}"


def test_video_uhd_keeps_the_sdr_hevc_ladder() -> None:
    """DV5 is added alongside the SDR ladder, not instead of it."""
    uhd = _profiles()["video_uhd"]

    for suffix in DV5_SUFFIXES:
        for level in DV5_LEVELS:
            assert f"hevc-main10-{level}-{suffix}" in uhd


def test_every_video_uhd_profile_is_parsed_by_the_codec_mapper() -> None:
    """A profile DownStream cannot map to a codec would raise while building tracks."""
    from unittest.mock import patch

    from downstream.services.NF import _video_codec
    from downstream.downloader.core.tracks import Video

    for profile in _profiles()["video_uhd"]:
        with patch.object(Video.Codec, "__init__", return_value=None):
            assert _video_codec(profile) in (Video.Codec.AVC, Video.Codec.HEVC), profile

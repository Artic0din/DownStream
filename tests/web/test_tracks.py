"""Tests for per-season track normalization, default selection, POST /api/series/{tvdb}/tracks, and bypass_ladder."""

from __future__ import annotations

import copy
import importlib
import json
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.engine import FakeEngine
from downstream.downloader.core.engine.types import TrackList
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.web import sources, tracks
from downstream.web import sync as sonarr_sync

FOUR_K_LADDER: dict[str, Any] = {
    "name": "4K-1080p",
    "steps": [
        {"codec": "HEVC", "range": "DV", "min": 2160, "max": 2160},
        {"codec": "HEVC", "range": "HDR10", "min": 2160, "max": 2160},
        {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080},
    ],
}

TEN_EIGHTY_LADDER: dict[str, Any] = {
    "name": "1080p-AVC",
    "steps": [
        {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080},
        {"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080},
    ],
}

HYBRID_LADDER: dict[str, Any] = {
    "name": "Hybrid-4K",
    "steps": [
        {"codec": "HEVC", "range": "HYBRID", "min": 2160, "max": 2160},
        {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080},
    ],
}


def _reload_web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    import downstream.web.sync as sync_mod
    import downstream.web.web as web_mod

    importlib.reload(sync_mod)
    return importlib.reload(web_mod)


def _sample_parts() -> list[dict[str, Any]]:
    return [
        {
            "video": [
                {
                    "id": "v-720-avc",
                    "height": 720,
                    "width": 1280,
                    "codec": "AVC",
                    "codec_display": "H.264",
                    "range": "SDR",
                    "bitrate": 3500,
                    "bitrate_bps": 3_500_000,
                    "fps": 23.976,
                    "drm": [{"type": "widevine"}],
                    "language": "en",
                },
                {
                    "id": "v-2160-dv",
                    "height": 2160,
                    "width": 3840,
                    "codec": "HEVC",
                    "codec_display": "H.265",
                    "range": "DV",
                    "hdr10_base": True,
                    "bitrate": 16000,
                    "bitrate_bps": 16_000_000,
                    "fps": 23.976,
                    "drm": [{"type": "widevine"}, {"type": "playready"}],
                    "language": "en",
                },
                {
                    "id": "v-1080-avc",
                    "height": 1080,
                    "width": 1920,
                    "codec": "AVC",
                    "codec_display": "H.264",
                    "range": "SDR",
                    "bitrate": 8000,
                    "fps": 23.976,
                    "drm": [{"type": "clearkeycenc"}],
                    "language": "en",
                },
            ],
            "audio": [
                {
                    "id": "a-en-20",
                    "language": "en",
                    "codec": "AAC",
                    "codec_display": "AAC",
                    "channels": "2.0",
                    "atmos": False,
                    "descriptive": False,
                    "is_original": True,
                    "bitrate": 192,
                    "track_name": "English Stereo",
                },
                {
                    "id": "a-en-51-ad",
                    "language": "en",
                    "codec": "EC3",
                    "codec_display": "DD+",
                    "channels": "5.1",
                    "atmos": False,
                    "descriptive": True,
                    "is_original": True,
                    "bitrate": 384,
                    "track_name": "English Audio Description",
                },
                {
                    "id": "a-en-51",
                    "language": "en",
                    "codec": "EC3",
                    "codec_display": "DD+",
                    "channels": "5.1",
                    "atmos": False,
                    "descriptive": False,
                    "is_original": True,
                    "bitrate": 384,
                    "track_name": "English",
                },
                {
                    "id": "a-en-atmos",
                    "language": "en",
                    "codec": "EC3",
                    "codec_display": "DD+",
                    "channels": "5.1",
                    "atmos": True,
                    "descriptive": False,
                    "is_original": True,
                    "bitrate": 768,
                    "bitrate_bps": 768_000,
                    "track_name": "English Atmos",
                },
                {
                    "id": "a-fr-51",
                    "language": "fr-FR",
                    "codec": "EC3",
                    "codec_display": "DD+",
                    "channels": "5.1",
                    "atmos": False,
                    "descriptive": False,
                    "is_original": False,
                    "bitrate": 640,
                    "track_name": "French",
                },
            ],
            "subtitles": [
                {"id": "s-en", "language": "en", "codec": "VTT", "forced": False, "sdh": False, "cc": False},
                {"id": "s-en-sdh", "language": "en", "codec": "VTT", "forced": False, "sdh": True, "cc": False},
                {"id": "s-en-cc", "language": "en-US", "codec": "SRT", "forced": False, "sdh": False, "cc": True},
                {"id": "s-en-forced", "language": "en", "codec": "VTT", "forced": True, "sdh": False, "cc": False},
                {"id": "s-fr", "language": "fr", "codec": "VTT", "forced": False, "sdh": False, "cc": False},
            ],
            "chapters": [
                {"timestamp": "00:00:00.000", "name": "Intro"},
                {"timestamp": "00:01:30.000", "name": "Episode"},
            ],
        }
    ]


# ---- Track normalization ----


def test_build_season_tracks_normalizes_and_sorts_all_track_kinds():
    parts = [
        {
            "video": [
                {
                    "id": "v-1080-low",
                    "height": 1080,
                    "width": 1920,
                    "codec": "AVC",
                    "range": "SDR",
                    "bitrate": 4000,
                    "drm": [{"type": "clearkeycenc"}],
                },
                {
                    "id": "v-4k-dv-hdr10p",
                    "height": 1600,
                    "width": 3840,
                    "codec": "HEVC",
                    "range": "DV",
                    "hdr10plus": True,
                    "bitrate_bps": 20_000_000,
                    "fps": 24,
                    "drm": [{"type": "widevine"}, {"type": "playready"}],
                    "language": "en",
                },
                {
                    "id": "v-4k-dv-compat",
                    "height": 2160,
                    "width": 3840,
                    "codec": "HEVC",
                    "range": "DV",
                    "dv_compatible_bitstream": True,
                    "bitrate": 15000,
                    "drm": [{"type": "widevine"}],
                },
                {
                    "id": "v-1080-hdr10p",
                    "height": 1080,
                    "width": 1920,
                    "codec": "HEVC",
                    "range": "HDR10P",
                    "bitrate": 9000,
                },
                {
                    "id": "v-720-hlg",
                    "height": 720,
                    "width": 1280,
                    "codec": "HEVC",
                    "range": "HLG",
                    "bitrate": 5000,
                },
                {
                    "height": 0,
                    "width": 0,
                    "codec": "VP9",
                    "range": "HDR10",
                },
            ],
            "audio": [
                {
                    "id": "a-20",
                    "language": "en",
                    "codec": "AAC",
                    "channels": "2.0",
                    "bitrate": 256,
                },
                {
                    "id": "a-51-ad",
                    "language": "en",
                    "codec": "EC3",
                    "channels": "5.1",
                    "descriptive": True,
                    "bitrate": 384,
                },
                {
                    "id": "a-51-std",
                    "language": "en",
                    "codec": "EC3",
                    "channels": "5.1",
                    "descriptive": False,
                    "bitrate": 384,
                    "is_original_lang": True,
                },
                {
                    "id": "a-51-atmos",
                    "language": "en-US",
                    "codec": "EC3",
                    "codec_display": "DD+",
                    "channels": "5.1",
                    "atmos": True,
                    "bitrate": 768,
                    "is_original": True,
                },
                {
                    "id": "a-514-atmos",
                    "language": "ja",
                    "codec": "EC3",
                    "codec_display": "DD+ Atmos",
                    "channels": "5.1.4",
                    "atmos": True,
                    "bitrate": 768,
                },
                {
                    "language": "",
                    "codec": "AC3",
                    "channels": "2.0",
                    "bitrate": 192,
                },
            ],
            "subtitles": [
                {"id": "s1", "language": "en", "codec": "VTT"},
                {"id": "s2", "language": "en", "codec": "VTT", "sdh": True},
                {"id": "s3", "language": "en", "codec": "SRT", "cc": True},
                {"id": "s4", "language": "fr", "codec": "VTT", "forced": True},
                {"language": "???", "codec": "TTML"},
            ],
            "chapters": [{"timestamp": "00:00:00.000", "name": "Cold Open"}],
        }
    ]

    result = tracks.build_season_tracks(parts, runtime_minutes=60)

    # Video sorted by eq_height desc, then bitrate desc.
    assert [v["id"] for v in result["video"]] == [
        "v-4k-dv-hdr10p",
        "v-4k-dv-compat",
        "v-1080-hdr10p",
        "v-1080-low",
        "v-720-hlg",
        "v-5",
    ]
    v_dv_p = result["video"][0]
    assert v_dv_p["label"] == "4K"
    assert v_dv_p["resolution"] == "3840x1600"
    assert v_dv_p["codec_display"] == "H.265"
    assert v_dv_p["range_badges"] == ["DV", "HDR10+"]
    assert v_dv_p["drm"] == "Widevine / PlayReady"
    assert v_dv_p["estimated_bytes"] == int(20_000_000 * 60 * 60 / 8)

    v_dv_compat = result["video"][1]
    assert v_dv_compat["range_badges"] == ["DV", "HDR10"]
    assert v_dv_compat["estimated_bytes"] == int(15_000_000 * 60 * 60 / 8)

    assert result["video"][2]["range_badges"] == ["HDR10+"]
    assert result["video"][2]["label"] == "1080p"
    assert result["video"][3]["drm"] == "CENC"
    assert result["video"][3]["range_badges"] == ["SDR"]
    assert result["video"][4]["range_badges"] == ["HLG"]
    assert result["video"][5]["label"] == ""
    assert result["video"][5]["range_badges"] == ["HDR10"]
    assert result["video"][5]["estimated_bytes"] is None

    # Audio sorted by channel layout desc, atmos desc, bitrate desc, non-descriptive before descriptive.
    assert [a["id"] for a in result["audio"]] == [
        "a-514-atmos",
        "a-51-atmos",
        "a-51-std",
        "a-51-ad",
        "a-20",
        "a-5",
    ]
    assert result["audio"][0]["codec_display"] == "DD+ Atmos"
    assert result["audio"][0]["language_name"] == "Japanese"
    assert result["audio"][1]["codec_display"] == "DD+ Atmos"
    assert result["audio"][1]["language_name"] == "English (United States)"
    assert result["audio"][2]["is_original"] is True
    assert result["audio"][2]["estimated_bytes"] == int(384_000 * 60 * 60 / 8)
    assert result["audio"][5]["language_name"] == "Unknown"

    # Subtitles preserve kinds, language names, and deterministic fallback IDs.
    assert [(s["id"], s["kind"], s["language_name"]) for s in result["subtitles"]] == [
        ("s1", "Subtitle", "English"),
        ("s2", "SDH", "English"),
        ("s3", "CC", "English"),
        ("s4", "Forced", "French"),
        ("s-4", "Subtitle", "???"),
    ]
    assert result["chapters"] == [{"timestamp": "00:00:00.000", "name": "Cold Open"}]


def test_build_season_tracks_no_runtime_leaves_estimated_bytes_none():
    result = tracks.build_season_tracks(_sample_parts(), runtime_minutes=0)
    assert all(v["estimated_bytes"] is None for v in result["video"])
    assert all(a["estimated_bytes"] is None for a in result["audio"])


# ---- compute_default_selection ----


def test_compute_default_selection_with_and_without_ladder():
    parts = _sample_parts()
    config = {"quality_ladders": [FOUR_K_LADDER, TEN_EIGHTY_LADDER], "settings": {}}

    # Ladder selects 1080p AVC SDR even though 4K DV exists.
    with_1080 = tracks.build_season_tracks(
        parts,
        show={"service": "ATVP", "title": "show-1", "ladder": "1080p-AVC"},
        config=config,
        request={},
    )
    assert with_1080["defaults"]["video"] == "v-1080-avc"
    assert with_1080["defaults"]["audio"] == ["a-en-atmos"]
    assert with_1080["defaults"]["subtitles"] == ["s-en", "s-en-sdh", "s-en-cc", "s-fr"]
    assert with_1080["defaults"]["chapters"] is True

    # Without a ladder, picks highest video track (4K DV).
    no_ladder = tracks.build_season_tracks(
        parts,
        show={"service": "ATVP", "title": "show-1", "ladder": "off"},
        config=config,
        request={},
    )
    assert no_ladder["defaults"]["video"] == "v-2160-dv"


def test_compute_default_selection_hybrid_ladder_with_generate_dv_and_missing_ids():
    parts = [
        {
            "video": [
                {"height": 2160, "width": 3840, "codec": "HEVC", "range": "HDR10P", "bitrate": 14000},
                {"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 6000},
            ],
            "audio": [{"language": "en", "codec": "EC3", "channels": "5.1", "bitrate": 384}],
            "subtitles": [],
            "chapters": [],
        }
    ]
    config = {"quality_ladders": [HYBRID_LADDER], "settings": {}}
    show = {"service": "AMZN", "title": "show-1", "ladder": "Hybrid-4K"}

    without_gen_dv = tracks.build_season_tracks(parts, show=show, config=config, request={"generate_dv": False})
    with_gen_dv = tracks.build_season_tracks(parts, show=show, config=config, request={"generate_dv": True})
    assert without_gen_dv["defaults"]["video"] == "v-1"
    assert with_gen_dv["defaults"]["video"] == "v-0"
    assert with_gen_dv["defaults"]["audio"] == ["a-0"]
    assert with_gen_dv["defaults"]["chapters"] is False


def test_compute_default_selection_audio_and_subtitle_options():
    parts = _sample_parts()
    config = {"quality_ladders": [], "settings": {}}
    show = {"service": "ATVP", "title": "show-1", "ladder": "off"}

    # Audio: a_lang multi-language + no_atmos skips Atmos and picks best non-Atmos per language.
    r_audio = tracks.build_season_tracks(
        parts,
        show=show,
        config=config,
        request={"a_lang": ["en", "fr"], "no_atmos": True},
    )
    assert r_audio["defaults"]["audio"] == ["a-en-51", "a-fr-51"]

    # Audio: channels=2.0 + acodec=AAC selects stereo AAC.
    r_stereo = tracks.build_season_tracks(
        parts,
        show=show,
        config=config,
        request={"acodec": "AAC", "channels": 2.0},
    )
    assert r_stereo["defaults"]["audio"] == ["a-en-20"]

    # Audio: abitrate and abitrate_range narrow default audio before choosing the top track.
    r_ab_exact = tracks.build_season_tracks(
        parts, show=show, config=config, request={"a_lang": ["en"], "abitrate": 384}
    )
    assert r_ab_exact["defaults"]["audio"] == ["a-en-51"]
    r_ab_range = tracks.build_season_tracks(
        parts, show=show, config=config, request={"a_lang": ["en"], "abitrate_range": "0-250"}
    )
    assert r_ab_range["defaults"]["audio"] == ["a-en-20"]

    # Audio: audio_description includes standard + descriptive; audio_description_only picks descriptive only.
    r_ad = tracks.build_season_tracks(parts, show=show, config=config, request={"audio_description": True})
    assert r_ad["defaults"]["audio"] == ["a-en-atmos", "a-en-51-ad"]
    r_ad_only = tracks.build_season_tracks(parts, show=show, config=config, request={"audio_description_only": True})
    assert r_ad_only["defaults"]["audio"] == ["a-en-51-ad"]

    # Audio: no_audio -> [].
    r_no_audio = tracks.build_season_tracks(parts, show=show, config=config, request={"no_audio": True})
    assert r_no_audio["defaults"]["audio"] == []

    # Subtitles: no_subs -> [], no_chapters -> False.
    r_no_subs = tracks.build_season_tracks(
        parts, show=show, config=config, request={"no_subs": True, "no_chapters": True}
    )
    assert r_no_subs["defaults"]["subtitles"] == []
    assert r_no_subs["defaults"]["chapters"] is False

    # Subtitles: sdh_mode off drops SDH and CC; sdh_mode instead replaces plain en with SDH en.
    r_sdh_off = tracks.build_season_tracks(parts, show=show, config=config, request={"sdh_mode": "off"})
    assert r_sdh_off["defaults"]["subtitles"] == ["s-en", "s-fr"]
    r_sdh_instead = tracks.build_season_tracks(parts, show=show, config=config, request={"sdh_mode": "instead"})
    assert r_sdh_instead["defaults"]["subtitles"] == ["s-en-sdh", "s-en-cc", "s-fr"]

    # Subtitles: forced_subs includes forced; forced_subs_only keeps only forced matching forced_s_lang/s_lang.
    r_forced = tracks.build_season_tracks(
        parts, show=show, config=config, request={"s_lang": ["en"], "forced_subs": True}
    )
    assert r_forced["defaults"]["subtitles"] == ["s-en", "s-en-sdh", "s-en-cc", "s-en-forced"]
    r_forced_only = tracks.build_season_tracks(
        parts, show=show, config=config, request={"forced_subs_only": True, "forced_s_lang": ["en"]}
    )
    assert r_forced_only["defaults"]["subtitles"] == ["s-en-forced"]
    r_forced_miss = tracks.build_season_tracks(
        parts, show=show, config=config, request={"forced_subs_only": True, "forced_s_lang": ["fr"]}
    )
    assert r_forced_miss["defaults"]["subtitles"] == []


@pytest.mark.parametrize("ladder", ["off", "1080p-AVC"])
@pytest.mark.parametrize(
    "request_",
    [
        {"s_lang": ["all"]},
        {"s_lang": ["all", "ko"]},
        {"s_lang": ["all", "-es"]},
        {"s_lang": ["all"], "sdh_mode": "instead"},
        {"s_lang": ["all"], "sdh_mode": "off", "exact_lang": True},
        {"s_lang": ["all"], "forced_subs": True},
        {"s_lang": ["all"], "forced_subs_only": True},
        {"s_lang": ["en"], "forced_s_lang": ["all", "-es"]},
        {"forced_s_lang": ["all"], "forced_subs_only": True},
    ],
)
def test_the_preview_shows_the_subtitles_of_all_for_best(request_: dict[str, Any], ladder: str):
    subtitles = [
        {"id": f"{tag}-{kind}", "language": tag, "codec": "WebVTT", kind: True}
        for tag in ("en", "es-419", "pt-BR", "")
        for kind in ("plain", "forced", "sdh")
    ]
    parts = [{**_sample_parts()[0], "subtitles": subtitles}]
    show = {"service": "ATVP", "title": "show-1", "ladder": ladder}
    config = {"quality_ladders": [TEN_EIGHTY_LADDER], "settings": {}}

    def shown(request: dict[str, Any]) -> list[str]:
        return tracks.build_season_tracks(parts, show=show, config=config, request=request)["defaults"]["subtitles"]

    expected = shown(request_)
    assert expected
    for every in ("best", "BEST", "ALL"):
        named = {k: [every if t == "all" else t for t in v] if isinstance(v, list) else v for k, v in request_.items()}
        assert shown(named) == expected


def test_compute_default_selection_respects_ladder_languages():
    parts = _sample_parts()
    lang_ladder = {
        "name": "French-Pref",
        "steps": [{"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080}],
        "audio": ["fr-FR", "en"],
        "subtitles": ["fr", "en"],
    }
    config = {"quality_ladders": [lang_ladder], "settings": {}}
    show = {"service": "ATVP", "title": "show-1", "ladder": "French-Pref"}
    res = tracks.build_season_tracks(parts, show=show, config=config, request={})
    assert res["defaults"]["audio"] == ["a-fr-51"]
    assert res["defaults"]["subtitles"] == ["s-fr"]

    # Base-language ladder preference matches regional fr-FR when no exact match precedes it.
    base_ladder = {
        "name": "French-Only",
        "steps": [{"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080}],
        "audio": ["fr", "es"],
        "subtitles": ["fr", "es"],
    }
    res_base = tracks.build_season_tracks(
        parts,
        show={"service": "ATVP", "title": "show-1", "ladder": "French-Only"},
        config={"quality_ladders": [base_ladder], "settings": {}},
        request={},
    )
    assert res_base["defaults"]["audio"] == ["a-fr-51"]
    assert res_base["defaults"]["subtitles"] == ["s-fr"]


# ---- POST /api/series/{tvdb}/tracks endpoint ----


def _seed_tracks_engine() -> FakeEngine:
    fake = FakeEngine()
    fake._catalogue.services = [
        {"tag": "ATVP", "url": "https://tv.apple.com", "help": "Service code for Apple TV+ (https://tv.apple.com)"},
        {"tag": "STAN", "url": "https://www.stan.com.au", "help": "Service code for Stan (https://www.stan.com.au)"},
        {"tag": "NF", "url": "https://www.netflix.com", "help": "Service code for Netflix (https://www.netflix.com)"},
    ]
    fake._catalogue.tracks[("ATVP", "https://tv.apple.com/show/demo")] = {"episodes": _sample_parts()}
    fake._catalogue.tracks[("STAN", "https://www.stan.com.au/watch/demo")] = {
        "episodes": [
            {
                "video": [
                    {
                        "id": "stan-1080",
                        "height": 1080,
                        "width": 1920,
                        "codec": "AVC",
                        "range": "SDR",
                        "bitrate": 6500,
                    }
                ],
                "audio": [
                    {
                        "id": "stan-a-en",
                        "language": "en",
                        "codec": "AAC",
                        "channels": "2.0",
                        "bitrate": 192,
                        "is_original": True,
                    }
                ],
                "subtitles": [],
                "chapters": [],
            }
        ]
    }
    return fake


async def test_series_tracks_endpoint_multi_service_episode_override_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod = _reload_web(tmp_path, monkeypatch)
    fake = _seed_tracks_engine()
    web_mod.sonarr_sync.set_engine(fake)

    password = secrets.token_hex(12)
    cfg = web_mod.read_config()
    cfg["auth"] = {"password": web_mod.hash_password(password), "secret": "tracks-test-secret"}
    cfg["settings"]["service_priority"] = ["ATVP", "STAN"]
    cfg["settings"]["quality_ladder"] = "4K-1080p"
    cfg["quality_ladders"] = [FOUR_K_LADDER, TEN_EIGHTY_LADDER]
    cfg["series"] = {
        12345: {
            "sources": [
                {"service": "ATVP", "title": "https://tv.apple.com/show/demo"},
                {
                    "service": "STAN",
                    "title": "https://www.stan.com.au/watch/demo",
                    "season_offset": 1,
                    "episode_offset": 1,
                },
            ],
            "options": {},
            "service_options": {},
        }
    }
    web_mod.write_config(cfg)

    now = datetime.now(timezone.utc)
    past1 = (now - timedelta(days=14)).isoformat().replace("+00:00", "Z")
    past2 = (now - timedelta(days=7)).isoformat().replace("+00:00", "Z")
    future = (now + timedelta(days=7)).isoformat().replace("+00:00", "Z")

    serie = {"id": 42, "tvdbId": 12345, "title": "Demo Show", "runtime": 50}
    episodes = [
        {"id": 101, "seasonNumber": 1, "episodeNumber": 1, "title": "Pilot", "airDateUtc": past1, "runtime": 45},
        {"id": 102, "seasonNumber": 1, "episodeNumber": 2, "title": "Second", "airDateUtc": past2, "runtime": 48},
        {"id": 103, "seasonNumber": 1, "episodeNumber": 3, "title": "Upcoming", "airDateUtc": future, "runtime": 50},
        {"id": 201, "seasonNumber": 2, "episodeNumber": 1, "title": "S2 Unaired", "airDateUtc": future, "runtime": 0},
    ]

    monkeypatch.setattr(web_mod.sonarr_sync, "sonarr_series", lambda wanted, keep=3600: {12345: serie})
    monkeypatch.setattr(web_mod.sonarr_sync, "sonarr_get", lambda path, **kw: episodes if path == "episode" else [])

    # Seed cached service_lists.json with matching signature and season 1 winner = STAN, available mapping for ep 102.
    show_cfg = cfg["series"][12345]
    service_lists_payload = {
        "12345": {
            "sources_signature": web_mod._sources_signature(show_cfg, cfg),
            "available": {"102": {"service": "S01E02"}},
            "sources": {
                "ATVP": {"available": {"101": {"service": "S01E01"}, "102": {"service": "S01E02"}}},
                "STAN": {"available": {"102": {"service": "S02E03"}}},
            },
            "qualities": {
                "1": {"service": "STAN", "video": "1080p AVC SDR"},
            },
        }
    }
    web_mod.SERVICE_LISTS.write_text(json.dumps(service_lists_payload), encoding="utf-8")

    app = web_mod.build_app(
        engine=fake,
        register_loops=False,
        serve_cfg={"api_secret": "tracks-dl-secret"},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )

    hdr = {"X-DownStream": "1"}
    async with TestClient(TestServer(app)) as client:
        # Unauthenticated -> 401.
        assert (await client.post("/api/series/12345/tracks", json={"seasons": [1]}, headers=hdr)).status == 401

        assert (await client.post("/api/login", json={"password": password}, headers=hdr)).status == 200
        # Missing CSRF header -> 403.
        assert (await client.post("/api/series/12345/tracks", json={"seasons": [1]})).status == 403

        # Validation errors.
        assert (await client.post("/api/series/99999/tracks", json={"seasons": [1]}, headers=hdr)).status == 404
        assert (await client.post("/api/series/12345/tracks", json={"seasons": []}, headers=hdr)).status == 400
        assert (await client.post("/api/series/12345/tracks", json={"seasons": [True]}, headers=hdr)).status == 400
        assert (
            await client.post("/api/series/12345/tracks", json={"seasons": list(range(51))}, headers=hdr)
        ).status == 400
        assert (
            await client.post("/api/series/12345/tracks", json={"seasons": [1], "service": "NF"}, headers=hdr)
        ).status == 400
        assert (
            await client.post("/api/series/12345/tracks", json={"seasons": [1], "service": "BAD TAG!"}, headers=hdr)
        ).status == 400
        assert (
            await client.post("/api/series/12345/tracks", json={"seasons": [1], "episodeIds": {"1": -5}}, headers=hdr)
        ).status == 400

        # Multi-season request without service override:
        # Season 1 uses cached winning service STAN and ep 102 (latest aired in available) -> S02E03 from cache.
        # Season 2 has no cached winner -> uses priority #1 ATVP and ep 201 (first unaired) with serie runtime 50.
        r1 = await client.post("/api/series/12345/tracks", json={"seasons": [1, 2]}, headers=hdr)
        assert r1.status == 200
        data1 = await r1.json()
        assert data1["services"] == [
            {"tag": "ATVP", "name": "Apple TV+"},
            {"tag": "STAN", "name": "Stan"},
        ]
        s1 = data1["seasons"]["1"]
        assert s1["service"] == "STAN"
        assert s1["episodeId"] == 102
        assert s1["episode"] == "S01E02"
        assert s1["serviceEpisode"] == "S02E03"
        assert s1["video"][0]["id"] == "stan-1080"
        assert s1["defaults"]["video"] == "stan-1080"

        s2 = data1["seasons"]["2"]
        assert s2["service"] == "ATVP"
        assert s2["episodeId"] == 201
        assert s2["episode"] == "S02E01"
        assert s2["runtime"] == 50
        assert s2["defaults"]["video"] == "v-2160-dv"

        # Explicit service switch to ATVP + explicit episodeIds override for Season 1 (ep 101).
        r2 = await client.post(
            "/api/series/12345/tracks",
            json={"seasons": [1], "service": "ATVP", "episodeIds": {"1": 101}},
            headers=hdr,
        )
        assert r2.status == 200
        data2 = await r2.json()
        s1_atvp = data2["seasons"]["1"]
        assert s1_atvp["service"] == "ATVP"
        assert s1_atvp["episodeId"] == 101
        assert s1_atvp["episode"] == "S01E01"
        assert s1_atvp["serviceEpisode"] == "S01E01"
        assert s1_atvp["runtime"] == 45
        assert s1_atvp["defaults"]["video"] == "v-2160-dv"
        assert s1_atvp["defaults"]["audio"] == ["a-en-atmos"]

        # Explicit service switch to STAN for Season 2 (not in cached available -> falls back to service_episode
        # respecting season_offset=1, episode_offset=1 -> S03E02).
        r3 = await client.post(
            "/api/series/12345/tracks",
            json={"seasons": [2], "service": "STAN"},
            headers=hdr,
        )
        assert r3.status == 200
        s2_stan = (await r3.json())["seasons"]["2"]
        assert s2_stan["service"] == "STAN"
        assert s2_stan["serviceEpisode"] == "S03E02"


async def test_series_tracks_per_season_error_isolation_and_remote_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod = _reload_web(tmp_path, monkeypatch)
    fake = _seed_tracks_engine()
    web_mod.sonarr_sync.set_engine(fake)

    password = secrets.token_hex(12)
    cfg = web_mod.read_config()
    cfg["auth"] = {"password": web_mod.hash_password(password), "secret": "tracks-err-secret"}
    cfg["series"] = {
        777: {
            "service": "ATVP",
            "title": "https://tv.apple.com/show/demo",
            "options": {},
            "service_options": {},
        },
        888: {
            "service": "ATVP",
            "title": "https://tv.apple.com/show/remote",
            "options": {"--remote": True},
            "service_options": {},
        },
    }
    web_mod.write_config(cfg)

    now = datetime.now(timezone.utc)
    past = (now - timedelta(days=5)).isoformat().replace("+00:00", "Z")
    episodes_by_series = {
        70: [
            {"id": 701, "seasonNumber": 1, "episodeNumber": 1, "title": "Fails", "airDateUtc": past, "runtime": 40},
            {"id": 702, "seasonNumber": 2, "episodeNumber": 1, "title": "Works", "airDateUtc": past, "runtime": 40},
        ],
        80: [
            {"id": 801, "seasonNumber": 1, "episodeNumber": 1, "title": "Remote", "airDateUtc": past, "runtime": 40},
        ],
    }
    monkeypatch.setattr(
        web_mod.sonarr_sync,
        "sonarr_series",
        lambda wanted, keep=3600: {
            777: {"id": 70, "tvdbId": 777, "title": "Partial Fail", "runtime": 40},
            888: {"id": 80, "tvdbId": 888, "title": "Remote Show", "runtime": 40},
        },
    )
    monkeypatch.setattr(
        web_mod.sonarr_sync,
        "sonarr_get",
        lambda path, **kw: episodes_by_series.get(kw.get("seriesId"), []) if path == "episode" else [],
    )

    # Make season 1 fail with a credential-bearing EngineError while season 2 succeeds.
    dummy_user = "alice"
    dummy_token = "redacted-test-token"

    def _fail_s1(service: str, title_id: str, *, wanted=None, options=None, remote=None, policy=None):
        if wanted == ["S01E01"]:
            raise EngineError(APIErrorCode.SERVICE_ERROR, f"Proxy https://{dummy_user}:{dummy_token}@proxy.test failed")
        return TrackList(raw={"episodes": _sample_parts()})

    fake.on_call("catalogue.list_tracks", _fail_s1)

    app = web_mod.build_app(
        engine=fake,
        register_loops=False,
        serve_cfg={"api_secret": "tracks-err-dl"},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )

    hdr = {"X-DownStream": "1"}
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/api/login", json={"password": password}, headers=hdr)).status == 200

        # Season 1 errors cleanly (credentials redacted); Season 2 still returns full tracks.
        r_partial = await client.post("/api/series/777/tracks", json={"seasons": [1, 2]}, headers=hdr)
        assert r_partial.status == 200
        body = await r_partial.json()
        assert dummy_token not in body["seasons"]["1"]["error"]
        assert "proxy.test" in body["seasons"]["1"]["error"]
        assert body["seasons"]["1"]["video"] == []
        assert "error" not in body["seasons"]["2"]
        assert len(body["seasons"]["2"]["video"]) == 3

        # Remote service returns a clean season-level error without calling list_tracks.
        calls_before = len(fake.recorded("catalogue.list_tracks"))
        r_remote = await client.post("/api/series/888/tracks", json={"seasons": [1]}, headers=hdr)
        assert r_remote.status == 200
        remote_body = await r_remote.json()
        assert "remote" in remote_body["seasons"]["1"]["error"].lower()
        assert len(fake.recorded("catalogue.list_tracks")) == calls_before


async def test_series_tracks_quality_ladder_and_season_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web_mod = _reload_web(tmp_path, monkeypatch)
    fake = _seed_tracks_engine()
    fake._catalogue.tracks[("STAN", "https://www.stan.com.au/watch/demo-s2")] = fake._catalogue.tracks[
        ("STAN", "https://www.stan.com.au/watch/demo")
    ]
    web_mod.sonarr_sync.set_engine(fake)

    password = secrets.token_hex(12)
    cfg = web_mod.read_config()
    cfg["auth"] = {"password": web_mod.hash_password(password), "secret": "tracks-inst-secret"}
    cfg["settings"]["quality_ladder"] = "1080p-AVC"
    cfg["quality_ladders"] = [FOUR_K_LADDER, TEN_EIGHTY_LADDER]
    cfg["series"] = {
        55555: {
            "service": "ATVP",
            "title": "https://tv.apple.com/show/demo",
            "season_pages": {
                2: {"service": "STAN", "url": "https://www.stan.com.au/watch/demo-s2", "season": 1},
            },
            "options": {},
            "service_options": {},
        }
    }
    web_mod.write_config(cfg)

    from downstream.web.sonarr import FakeSonarr

    now = datetime.now(timezone.utc)
    past = (now - timedelta(days=3)).isoformat().replace("+00:00", "Z")
    eps = [
        {
            "id": 501,
            "seriesId": 55,
            "seasonNumber": 1,
            "episodeNumber": 1,
            "title": "S1E1",
            "airDateUtc": past,
            "runtime": 42,
        },
        {
            "id": 502,
            "seriesId": 55,
            "seasonNumber": 2,
            "episodeNumber": 1,
            "title": "S2E1",
            "airDateUtc": past,
            "runtime": 42,
        },
    ]
    fake_sonarr = FakeSonarr(
        series=[{"id": 55, "tvdbId": 55555, "title": "Paged Show", "runtime": 42}],
        episodes=eps,
    )
    web_mod.sonarr_sync.set_sonarr(fake_sonarr)

    app = web_mod.build_app(
        engine=fake,
        register_loops=False,
        serve_cfg={"api_secret": "tracks-inst-dl"},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )

    hdr = {"X-DownStream": "1"}
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/api/login", json={"password": password}, headers=hdr)).status == 200

        resp = await client.post("/api/series/55555/tracks", json={"seasons": [1, 2]}, headers=hdr)
        assert resp.status == 200
        body = await resp.json()
        assert [s["tag"] for s in body["services"]] == ["ATVP", "STAN"]
        assert body["seasons"]["1"]["service"] == "ATVP"
        assert body["seasons"]["1"]["defaults"]["video"] == "v-1080-avc"
        assert body["seasons"]["2"]["service"] == "STAN"
        assert body["seasons"]["2"]["serviceEpisode"] == "S01E01"


# ---- bypass_ladder in with_options & POST /api/ui/download ----


def test_with_options_bypass_ladder_disables_ladder_and_accept_without_mutating_show():
    config = {
        "settings": {"quality_ladder": "4K-1080p", "audio_accept": "en", "subs_accept": "en"},
        "quality_ladders": [FOUR_K_LADDER, TEN_EIGHTY_LADDER],
    }
    saved_show = {
        "service": "ATVP",
        "title": "https://tv.apple.com/show/demo",
        "ladder": "4K-1080p",
        "audio_accept": "en",
        "subs_accept": "en",
        "options": {"--a-lang": "en"},
        "service_options": {},
        "sources": [
            {"service": "ATVP", "title": "https://tv.apple.com/show/demo", "ladder": "4K-1080p"},
            {"service": "STAN", "title": "https://www.stan.com.au/watch/demo", "ladder": "1080p-AVC"},
        ],
    }
    snapshot = copy.deepcopy(saved_show)

    # 1. Explicit target service + bypass_ladder applies manual options only to that source,
    #    disabling ladder and both accept policies without leaking onto other sources.
    merged = sonarr_sync.with_options(
        saved_show,
        {
            "options": {"--quality": "1080", "--a-lang": "ja", "--no-subs": True},
            "service_options": {},
            "service": "ATVP",
            "bypass_ladder": True,
        },
    )
    assert saved_show == snapshot
    assert merged["_strict_target_service"] == "ATVP"
    by_svc = {src["service"]: src for src in sources.ordered_sources(merged, config)}
    assert by_svc["ATVP"]["ladder"] == "off"
    assert by_svc["ATVP"]["_bypass_audio_accept"] is True
    assert by_svc["ATVP"]["_bypass_subs_accept"] is True
    assert sonarr_sync.ladder_of(by_svc["ATVP"], config) is None
    assert sonarr_sync.accepted_audio(by_svc["ATVP"], config) == []
    assert sonarr_sync.accepted_subs(by_svc["ATVP"], config) == []
    assert by_svc["ATVP"]["options"].get("--a-lang") == "ja"
    # Non-target source (STAN) is not mutated with ATVP's manual track options or bypass flags.
    assert by_svc["STAN"]["ladder"] == "1080p-AVC"
    assert "--quality" not in (by_svc["STAN"].get("options") or {})
    assert by_svc["STAN"]["options"].get("--a-lang") == "en"
    assert "_bypass_track_defaults" not in by_svc["STAN"]

    # 2. Language-less manual track pick with bypass_ladder still bypasses saved audio/subs accept policies.
    langless = sonarr_sync.with_options(
        saved_show,
        {
            "options": {"--quality": "720", "--vcodec": "AVC"},
            "bypass_ladder": True,
        },
    )
    assert langless["ladder"] == "off"
    assert langless["_bypass_audio_accept"] is True
    assert langless["_bypass_subs_accept"] is True
    assert sonarr_sync.ladder_of(langless, config) is None
    assert sonarr_sync.accepted_audio(langless, config) == []
    assert sonarr_sync.accepted_subs(langless, config) == []
    for src in sources.ordered_sources(langless, config):
        assert src["ladder"] == "off"
        assert sonarr_sync.accepted_audio(src, config) == []
        assert sonarr_sync.accepted_subs(src, config) == []

    # 3. Normal with_options without bypass_ladder preserves saved accept policies.
    normal = sonarr_sync.with_options(
        saved_show,
        {
            "options": {"--quality": "1080"},
        },
    )
    assert "_bypass_audio_accept" not in normal
    assert "_bypass_subs_accept" not in normal
    assert sonarr_sync.accepted_audio(normal, config) == ["en"]
    assert sonarr_sync.accepted_subs(normal, config) == ["en"]


async def test_ui_download_bypass_ladder_validation_and_forwarding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web_mod = _reload_web(tmp_path, monkeypatch)
    fake = _seed_tracks_engine()
    web_mod.sonarr_sync.set_engine(fake)

    password = secrets.token_hex(12)
    cfg = web_mod.read_config()
    cfg["auth"] = {"password": web_mod.hash_password(password), "secret": "dl-bypass-secret"}
    cfg["series"] = {
        12345: {
            "service": "ATVP",
            "title": "https://tv.apple.com/show/demo",
            "ladder": "4K-1080p",
            "options": {},
            "service_options": {},
        }
    }
    web_mod.write_config(cfg)

    captured: list[dict[str, Any]] = []

    async def _fake_request_admission(store, normalized, batch, ids, **kwargs):
        captured.append({"normalized": normalized, "ids": ids, "extra": kwargs.get("extra")})
        return web_mod.jobs.Added("20261215-000001-abcdef")

    monkeypatch.setattr(web_mod, "request_admission", _fake_request_admission)

    app = web_mod.build_app(
        engine=fake,
        register_loops=False,
        serve_cfg={"api_secret": "dl-bypass-api"},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )

    hdr = {"X-DownStream": "1"}
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/api/login", json={"password": password}, headers=hdr)).status == 200

        # Non-bool bypass_ladder -> 400.
        r_bad_type = await client.post(
            "/api/ui/download",
            json={"episodeIds": [101], "options": {"--quality": "1080"}, "bypass_ladder": "yes"},
            headers=hdr,
        )
        assert r_bad_type.status == 400

        # bypass_ladder: true without options -> 400.
        r_no_opts = await client.post(
            "/api/ui/download",
            json={"episodeIds": [101], "bypass_ladder": True},
            headers=hdr,
        )
        assert r_no_opts.status == 400
        assert "bypass_ladder requires explicit options" in await r_no_opts.text()

        # bypass_ladder: true with empty options dict -> 400.
        r_empty_opts = await client.post(
            "/api/ui/download",
            json={"episodeIds": [101], "options": {}, "bypass_ladder": True},
            headers=hdr,
        )
        assert r_empty_opts.status == 400
        assert "bypass_ladder requires explicit options" in await r_empty_opts.text()

        # bypass_ladder: true with explicit options -> 200 and forwards extra["bypass_ladder"] = True.
        r_ok = await client.post(
            "/api/ui/download",
            json={
                "episodeIds": [101],
                "service": "ATVP",
                "options": {"--quality": "1080", "--vcodec": "AVC", "--a-lang": "ja", "--no-subs": True},
                "bypass_ladder": True,
            },
            headers=hdr,
        )
        assert r_ok.status == 200
        assert len(captured) == 1
        extra = captured[0]["extra"]
        assert extra["bypass_ladder"] is True
        assert extra["options"]["--quality"] == "1080"
        assert extra["options"]["--a-lang"] == "ja"
        assert extra["options"]["--no-subs"] is True
        assert captured[0]["normalized"].effective_options["extra"]["bypass_ladder"] is True

        # Saved config was never mutated.
        assert web_mod.read_config()["series"][12345]["ladder"] == "4K-1080p"


def test_sync_bypass_ladder_allows_manual_tracks_past_ladder_and_accept_policies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod = _reload_web(tmp_path, monkeypatch)
    sync_mod = web_mod.sonarr_sync
    fake = _seed_tracks_engine()
    fake.on_call(
        "catalogue.list_tracks",
        lambda service, title_id, *, wanted=None, options=None, remote=None, policy=None: TrackList(
            raw={
                "episodes": [
                    {
                        "video": [
                            {
                                "id": "v-1080",
                                "height": 1080,
                                "width": 1920,
                                "codec": "AVC",
                                "range": "SDR",
                                "bitrate": 5000,
                            }
                        ],
                        "audio": [
                            {
                                "id": "a-ja",
                                "language": "ja",
                                "codec": "AAC",
                                "channels": "2.0",
                                "bitrate": 192,
                                "is_original": True,
                            }
                        ],
                        "subtitles": [{"id": "s-ja", "language": "ja", "codec": "VTT"}],
                    }
                ]
            }
        ),
    )
    sync_mod.set_engine(fake.sync())
    monkeypatch.setattr(sync_mod, "no_cdm", lambda tag, config=None, engine=None: "")
    monkeypatch.setattr(sync_mod, "notify", lambda *a, **k: None)

    captured_requests: list[dict[str, Any]] = []
    monkeypatch.setattr(
        sync_mod,
        "run_job_retrying",
        lambda payload, run=None, **kw: captured_requests.append(dict(payload)),
    )

    four_k_only = {
        "name": "4K-Only",
        "steps": [{"codec": "HEVC", "range": "DV", "min": 2160, "max": 2160}],
    }
    config = sync_mod.read_file()
    config["quality_ladders"] = [four_k_only]
    config["series"] = {
        321: {
            "service": "ATVP",
            "title": "https://tv.apple.com/show/demo",
            "ladder": "4K-Only",
            "audio_accept": "en",
            "subs_accept": "en",
            "options": {},
            "service_options": {},
        }
    }
    ep = {
        "id": 901,
        "seriesId": 32,
        "seasonNumber": 1,
        "episodeNumber": 1,
        "title": "Ep 1",
        "hasFile": False,
        "monitored": True,
        "series": {"id": 32, "tvdbId": 321, "title": "Anime Show"},
    }

    # Without bypass_ladder: blocked by audio_accept / subs_accept / 4K-only ladder.
    sync_mod.sync(config, {}, [ep], manual=True, kind="manual")
    assert captured_requests == []

    # With bypass_ladder + explicit manual track options: reaches downloader with the chosen flags.
    sync_mod.sync(
        config,
        {},
        [ep],
        manual=True,
        kind="manual",
        extra={
            "options": {"--quality": "1080", "--vcodec": "AVC", "--a-lang": "ja", "--no-subs": True},
            "service_options": {},
            "bypass_ladder": True,
        },
    )
    assert len(captured_requests) == 1
    sent = captured_requests[0]
    assert sent["quality"] == [1080]
    assert sent["vcodec"] == ["AVC"]
    assert sent["a_lang"] == ["ja"]
    assert sent["no_subs"] is True
    assert config["series"][321]["ladder"] == "4K-Only"


def test_bypass_ladder_blocks_saved_and_yaml_track_defaults_from_leaking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod = _reload_web(tmp_path, monkeypatch)
    sync_mod = web_mod.sonarr_sync
    fake = _seed_tracks_engine()
    fake._system.config_data.dl.update(
        {
            "no_subs": True,
            "no_atmos": True,
            "vbitrate_range": "0-5000",
            "acodec": "AAC",
            "channels": 2.0,
            "proxy": "http://yaml-proxy.test:8080",
        }
    )
    sync_mod.set_engine(fake.sync())
    monkeypatch.setattr(sync_mod, "no_cdm", lambda tag, config=None, engine=None: "")
    monkeypatch.setattr(sync_mod, "notify", lambda *a, **k: None)

    captured_requests: list[dict[str, Any]] = []
    monkeypatch.setattr(
        sync_mod,
        "run_job_retrying",
        lambda payload, run=None, **kw: captured_requests.append(dict(payload)),
    )

    config = sync_mod.read_file()
    config["defaults"] = {"--no-chapters": True, "--workers": 4}
    config["service_defaults"] = {"ATVP": {"options": {"--worst": True}, "service_options": {}}}
    config["series"] = {
        654: {
            "service": "ATVP",
            "title": "https://tv.apple.com/show/demo",
            "ladder": "4K-1080p",
            "options": {
                "--no-subs": True,
                "--noatmos": True,
                "--vbitrate-range": "0-5000",
                "--tag": "KEEPME",
            },
            "service_options": {},
            "sources": [
                {
                    "service": "ATVP",
                    "title": "https://tv.apple.com/show/demo",
                    "options": {"--no-subs": True, "--noatmos": True, "--vbitrate-range": "0-5000"},
                }
            ],
        }
    }
    ep = {
        "id": 954,
        "seriesId": 65,
        "seasonNumber": 1,
        "episodeNumber": 1,
        "title": "Pilot",
        "hasFile": False,
        "monitored": True,
        "series": {"id": 65, "tvdbId": 654, "title": "Leak Test Show"},
    }

    sync_mod.sync(
        config,
        {},
        [ep],
        manual=True,
        kind="manual",
        extra={
            "options": {
                "--quality": "1080",
                "--vcodec": "AVC",
                "--range": "SDR",
                "--vbitrate": 8000,
                "--a-lang": "en",
                "--s-lang": "en",
            },
            "service_options": {},
            "bypass_ladder": True,
        },
    )

    assert len(captured_requests) == 1
    sent = captured_requests[0]
    assert sent["quality"] == [1080]
    assert sent["vcodec"] == ["AVC"]
    assert sent["range"] == ["SDR"]
    assert sent["vbitrate"] == 8000
    assert sent["a_lang"] == ["en"]
    assert sent["s_lang"] == ["en"]
    for leaked in ("no_subs", "no_atmos", "vbitrate_range", "acodec", "channels", "no_chapters", "worst"):
        assert leaked not in sent, f"{leaked} leaked into manual bypass_ladder request: {sent}"
    # Non-track defaults across YAML, global defaults, and series options are preserved.
    assert sent["proxy"] == "http://yaml-proxy.test:8080"
    assert sent["workers"] == 4
    assert sent["tag"] == "KEEPME"


def test_default_video_respects_request_constraints_without_ladder_and_preserves_hybrid():
    parts = [
        {
            "video": [
                {
                    "id": "v-2160-dv",
                    "height": 2160,
                    "width": 3840,
                    "codec": "HEVC",
                    "range": "DV",
                    "bitrate": 16000,
                },
                {
                    "id": "v-2160-hdr10",
                    "height": 2160,
                    "width": 3840,
                    "codec": "HEVC",
                    "range": "HDR10",
                    "bitrate": 15000,
                },
                {
                    "id": "v-1080-avc",
                    "height": 1080,
                    "width": 1920,
                    "codec": "AVC",
                    "range": "SDR",
                    "bitrate": 8000,
                },
                {
                    "id": "v-720-avc",
                    "height": 720,
                    "width": 1280,
                    "codec": "AVC",
                    "range": "SDR",
                    "bitrate": 3500,
                },
            ],
            "audio": [{"id": "a-en", "language": "en", "codec": "EC3", "channels": "5.1", "bitrate": 640}],
            "subtitles": [],
            "chapters": [],
        }
    ]
    config = {"quality_ladders": [HYBRID_LADDER], "settings": {}}

    # Without a ladder, request constraints narrow default video instead of blindly picking video[0].
    no_ladder = {"service": "ATVP", "title": "show-1", "ladder": "off"}
    constrained_1080 = tracks.build_season_tracks(
        parts,
        show=no_ladder,
        config=config,
        request={"quality": [1080], "vcodec": ["AVC"], "range": ["SDR"]},
    )
    assert constrained_1080["defaults"]["video"] == "v-1080-avc"
    assert "video_range" not in constrained_1080["defaults"]

    constrained_720 = tracks.build_season_tracks(
        parts,
        show=no_ladder,
        config=config,
        request={"quality": [720]},
    )
    assert constrained_720["defaults"]["video"] == "v-720-avc"

    # With a HYBRID ladder step matched, defaults reports video_range == "HYBRID".
    with_hybrid = tracks.build_season_tracks(
        parts,
        show={"service": "ATVP", "title": "show-1", "ladder": "Hybrid-4K"},
        config=config,
        request={},
    )
    assert with_hybrid["defaults"]["video"] == "v-2160-dv"
    assert with_hybrid["defaults"]["video_range"] == "HYBRID"

    # When fallback non-HYBRID step matches, video_range is omitted.
    sdr_only_parts = [{**parts[0], "video": [parts[0]["video"][2]]}]
    sdr_fallback = tracks.build_season_tracks(
        sdr_only_parts,
        show={"service": "ATVP", "title": "show-1", "ladder": "Hybrid-4K"},
        config=config,
        request={},
    )
    assert sdr_fallback["defaults"]["video"] == "v-1080-avc"
    assert "video_range" not in sdr_fallback["defaults"]

    # Without a ladder, HYBRID + SDR/HDR10 request only emits video_range == "HYBRID" when hybrid is actually possible.
    no_ladder_sdr = tracks.build_season_tracks(
        sdr_only_parts,
        show=no_ladder,
        config=config,
        request={"range": ["HYBRID", "SDR"]},
    )
    assert no_ladder_sdr["defaults"]["video"] == "v-1080-avc"
    assert "video_range" not in no_ladder_sdr["defaults"]

    hdr10_only_parts = [{**parts[0], "video": [parts[0]["video"][1]]}]
    no_ladder_hdr10 = tracks.build_season_tracks(
        hdr10_only_parts,
        show=no_ladder,
        config=config,
        request={"range": ["HYBRID", "HDR10"]},
    )
    assert no_ladder_hdr10["defaults"]["video"] == "v-2160-hdr10"
    assert "video_range" not in no_ladder_hdr10["defaults"]

    no_ladder_hybrid_ok = tracks.build_season_tracks(
        parts,
        show=no_ladder,
        config=config,
        request={"range": ["HYBRID", "SDR"]},
    )
    assert no_ladder_hybrid_ok["defaults"]["video"] == "v-2160-dv"
    assert no_ladder_hybrid_ok["defaults"]["video_range"] == "HYBRID"


def test_none_codec_string_is_treated_as_empty():
    parts = [
        {
            "video": [
                {
                    "id": "v-none",
                    "height": 1080,
                    "width": 1920,
                    "codec": "None",
                    "codec_display": "None",
                    "range": "SDR",
                    "bitrate": 5000,
                }
            ],
            "audio": [
                {
                    "id": "a-none",
                    "language": "en",
                    "codec": "none",
                    "codec_display": "NONE",
                    "channels": "2.0",
                    "bitrate": 192,
                },
                {
                    "id": "a-none-atmos",
                    "language": "en",
                    "codec": "None",
                    "channels": "5.1",
                    "atmos": True,
                    "bitrate": 768,
                },
            ],
            "subtitles": [{"id": "s-none", "language": "en", "codec": "None"}],
            "chapters": [],
        }
    ]
    res = tracks.build_season_tracks(parts)
    assert res["video"][0]["codec"] == ""
    assert res["video"][0]["codec_display"] == ""
    audio_by_id = {t["id"]: t for t in res["audio"]}
    assert audio_by_id["a-none"]["codec"] == ""
    assert audio_by_id["a-none"]["codec_display"] == ""
    assert audio_by_id["a-none-atmos"]["codec"] == ""
    assert audio_by_id["a-none-atmos"]["codec_display"] == "Atmos"
    assert res["subtitles"][0]["codec"] == ""


async def test_series_tracks_programmes_series_and_episode_id_lists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web_mod = _reload_web(tmp_path, monkeypatch)
    fake = _seed_tracks_engine()
    fake._catalogue.tracks[("ATVP", "https://tv.apple.com/prog/ep1")] = {"episodes": _sample_parts()}
    web_mod.sonarr_sync.set_engine(fake)

    password = secrets.token_hex(12)
    cfg = web_mod.read_config()
    cfg["auth"] = {"password": web_mod.hash_password(password), "secret": "prog-tracks-secret"}
    cfg["series"] = {
        44444: {
            "service": "ATVP",
            "programmes": True,
            "options": {},
            "service_options": {},
        },
        44445: {
            "service": "ATVP",
            "title": "https://tv.apple.com/show/demo",
            "options": {},
            "service_options": {},
        },
    }
    web_mod.write_config(cfg)

    now = datetime.now(timezone.utc)
    past1 = (now - timedelta(days=10)).isoformat().replace("+00:00", "Z")
    past2 = (now - timedelta(days=5)).isoformat().replace("+00:00", "Z")
    future = (now + timedelta(days=5)).isoformat().replace("+00:00", "Z")
    episodes_by_series = {
        44: [
            {
                "id": 401,
                "seasonNumber": 1,
                "episodeNumber": 1,
                "title": "Matched Doc",
                "airDateUtc": past1,
                "runtime": 52,
            },
            {
                "id": 402,
                "seasonNumber": 2,
                "episodeNumber": 1,
                "title": "Missing Doc",
                "airDateUtc": past2,
                "runtime": 50,
            },
        ],
        45: [
            {"id": 451, "seasonNumber": 1, "episodeNumber": 1, "title": "Unlisted", "airDateUtc": past1, "runtime": 45},
            {"id": 452, "seasonNumber": 1, "episodeNumber": 2, "title": "Listed", "airDateUtc": past2, "runtime": 45},
            {"id": 453, "seasonNumber": 1, "episodeNumber": 3, "title": "Unaired", "airDateUtc": future, "runtime": 45},
        ],
    }

    monkeypatch.setattr(
        web_mod.sonarr_sync,
        "sonarr_series",
        lambda wanted, keep=3600: {
            44444: {"id": 44, "tvdbId": 44444, "title": "Doc Series", "runtime": 50},
            44445: {"id": 45, "tvdbId": 44445, "title": "List Pick Show", "runtime": 45},
        },
    )
    monkeypatch.setattr(
        web_mod.sonarr_sync,
        "sonarr_get",
        lambda path, **kw: episodes_by_series.get(kw.get("seriesId"), []) if path == "episode" else [],
    )

    def _fake_programme_for(page, ep, config, manual=False):
        if ep["id"] == 401:
            return {"title": "https://tv.apple.com/prog/ep1", "code": "S01E01", "name": "Matched Doc", "how": "pasted"}
        raise web_mod.sonarr_sync.Unmatched("No programme on ATVP is titled 'Missing Doc' yet")

    monkeypatch.setattr(web_mod.sonarr_sync, "programme_for", _fake_programme_for)

    # Seed service_lists.json so only ep 452 is available on ATVP for series 44445.
    show_45 = cfg["series"][44445]
    web_mod.SERVICE_LISTS.write_text(
        json.dumps(
            {
                "44445": {
                    "sources_signature": web_mod._sources_signature(show_45, cfg),
                    "service": "ATVP",
                    "available": {"452": {"service": "S01E02"}},
                }
            }
        ),
        encoding="utf-8",
    )

    app = web_mod.build_app(
        engine=fake,
        register_loops=False,
        serve_cfg={"api_secret": "prog-tracks-api"},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )

    hdr = {"X-DownStream": "1"}
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/api/login", json={"password": password}, headers=hdr)).status == 200

        # programmes=True series (no top-level title): season 1 resolves tracks, season 2 returns clean per-season error.
        r_prog = await client.post("/api/series/44444/tracks", json={"seasons": [1, 2]}, headers=hdr)
        assert r_prog.status == 200
        prog_body = await r_prog.json()
        assert "error" not in prog_body["seasons"]["1"]
        assert len(prog_body["seasons"]["1"]["video"]) == 3
        assert "Missing Doc" in prog_body["seasons"]["2"]["error"]
        assert prog_body["seasons"]["2"]["video"] == []

        # episodeIds list prefers the available/aired episode (452) over unlisted first episode (451).
        r_list = await client.post(
            "/api/series/44445/tracks",
            json={"seasons": [1], "episodeIds": {"1": [451, 452, 453]}},
            headers=hdr,
        )
        assert r_list.status == 200
        list_body = await r_list.json()
        assert list_body["seasons"]["1"]["episodeId"] == 452
        assert list_body["seasons"]["1"]["episode"] == "S01E02"

        # Invalid list episodeIds are rejected with 400.
        assert (
            await client.post("/api/series/44445/tracks", json={"seasons": [1], "episodeIds": {"1": []}}, headers=hdr)
        ).status == 400
        assert (
            await client.post(
                "/api/series/44445/tracks", json={"seasons": [1], "episodeIds": {"1": [True]}}, headers=hdr
            )
        ).status == 400


async def test_plain_retry_preserves_manual_track_extra_and_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web_mod = _reload_web(tmp_path, monkeypatch)
    fake = _seed_tracks_engine()
    web_mod.sonarr_sync.set_engine(fake)

    password = secrets.token_hex(12)
    cfg = web_mod.read_config()
    cfg["auth"] = {"password": web_mod.hash_password(password), "secret": "retry-tracks-secret"}
    cfg["series"] = {
        12345: {
            "service": "ATVP",
            "title": "https://tv.apple.com/show/demo",
            "sources": [
                {"service": "ATVP", "title": "https://tv.apple.com/show/demo"},
                {"service": "STAN", "title": "https://www.stan.com.au/watch/demo"},
            ],
            "options": {},
            "service_options": {},
        }
    }
    web_mod.write_config(cfg)

    monkeypatch.setattr(web_mod, "cdm_refusal", lambda ids, **kw: "")
    monkeypatch.setattr(web_mod, "still_on_serve", lambda ids, **kw: "")

    started: list[dict[str, Any]] = []
    started_groups: list[list[Any]] = []

    def _fake_start(result, ids, **kwargs):
        started.append({"job_id": result.job_id, "ids": list(ids), **kwargs})
        web_mod.sonarr_sync.release_reserved_start(result.job_id)

    def _fake_start_groups(result, groups, **kwargs):
        started_groups.append(list(groups))
        web_mod.sonarr_sync.release_reserved_start(result.job_id)

    monkeypatch.setattr(web_mod, "start_admitted_download", _fake_start)
    monkeypatch.setattr(web_mod, "start_admitted_retry_groups", _fake_start_groups)

    app = web_mod.build_app(
        engine=fake,
        register_loops=False,
        serve_cfg={"api_secret": "retry-tracks-api"},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )

    hdr = {"X-DownStream": "1"}
    chosen_opts = {"--quality": "1080", "--vcodec": "AVC", "--a-lang": "ja", "--no-subs": True}
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/api/login", json={"password": password}, headers=hdr)).status == 200

        # 1. Submit manual Choose Tracks download targeting STAN with bypass_ladder.
        r1 = await client.post(
            "/api/ui/download",
            json={
                "episodeIds": [101],
                "service": "STAN",
                "options": chosen_opts,
                "bypass_ladder": True,
            },
            headers=hdr,
        )
        assert r1.status == 200
        batch_id = (await r1.json())["job_id"]
        assert len(started) == 1
        assert started[0]["service"] == "STAN"
        assert started[0]["extra"]["bypass_ladder"] is True

        # 2. Mark item 101 as failed in the durable job store.
        store = web_mod.sonarr_sync.job_store()
        item_id = web_mod.jobs.episode_item(101).id
        store.fail_child(batch_id, item_id, web_mod.jobs.FailureClassification(scope="child", code="download"))

        # 3. Plain Retry (no options, no service_options, no service, no bypass_ladder).
        r2 = await client.post(
            "/api/ui/download",
            json={"episodeIds": [101], "retry": True, "batch": batch_id},
            headers=hdr,
        )
        assert r2.status == 200
        assert len(started) == 2
        retry_call = started[1]
        assert retry_call["service"] == "STAN"
        assert retry_call["extra"]["bypass_ladder"] is True
        assert retry_call["extra"]["options"] == chosen_opts

        # Durable job item_options also preserves extra and service across restart.
        updated = store.get_job(batch_id)
        assert updated is not None
        item_eff = updated.request.options_for_item(item_id)
        assert item_eff["service"] == "STAN"
        assert item_eff["extra"]["bypass_ladder"] is True
        assert dict(item_eff["extra"]["options"]) == chosen_opts

        # 4. Explicit Retry With Options overrides old extra/service instead of resurrecting them.
        store.fail_child(batch_id, item_id, web_mod.jobs.FailureClassification(scope="child", code="download"))
        r3 = await client.post(
            "/api/ui/download",
            json={
                "episodeIds": [101],
                "retry": True,
                "batch": batch_id,
                "service": "ATVP",
                "options": {"--quality": "720"},
            },
            headers=hdr,
        )
        assert r3.status == 200
        assert len(started) == 3
        override_call = started[2]
        assert override_call["service"] == "ATVP"
        assert override_call["extra"]["options"] == {"--quality": "720"}
        assert "bypass_ladder" not in override_call["extra"]

        # 5. Multi-group plain retry preserves distinct per-episode service and extra options in separate calls.
        r_multi = await client.post("/api/ui/download", json={"episodeIds": [201, 202]}, headers=hdr)
        assert r_multi.status == 200
        multi_batch = (await r_multi.json())["job_id"]
        id_201 = web_mod.jobs.episode_item(201).id
        id_202 = web_mod.jobs.episode_item(202).id
        store.fail_child(multi_batch, id_201, web_mod.jobs.FailureClassification(scope="child", code="download"))
        store.fail_child(multi_batch, id_202, web_mod.jobs.FailureClassification(scope="child", code="download"))
        # Give ep 201 STAN + bypass_ladder and ep 202 ATVP + plain options via individual retries with options.
        r_set_201 = await client.post(
            "/api/ui/download",
            json={
                "episodeIds": [201],
                "retry": True,
                "batch": multi_batch,
                "service": "STAN",
                "options": chosen_opts,
                "bypass_ladder": True,
            },
            headers=hdr,
        )
        assert r_set_201.status == 200
        r_set_202 = await client.post(
            "/api/ui/download",
            json={
                "episodeIds": [202],
                "retry": True,
                "batch": multi_batch,
                "service": "ATVP",
                "options": {"--quality": "720"},
            },
            headers=hdr,
        )
        assert r_set_202.status == 200
        store.fail_child(multi_batch, id_201, web_mod.jobs.FailureClassification(scope="child", code="download"))
        store.fail_child(multi_batch, id_202, web_mod.jobs.FailureClassification(scope="child", code="download"))
        r_plain_both = await client.post(
            "/api/ui/download",
            json={"episodeIds": [201, 202], "retry": True, "batch": multi_batch},
            headers=hdr,
        )
        assert r_plain_both.status == 200
        assert len(started_groups) == 1
        by_svc = {grp[5]: grp for grp in started_groups[0]}
        assert set(by_svc) == {"STAN", "ATVP"}
        assert by_svc["STAN"][0] == [201]
        assert by_svc["STAN"][4]["bypass_ladder"] is True
        assert by_svc["STAN"][4]["options"] == chosen_opts
        assert by_svc["ATVP"][0] == [202]
        assert "bypass_ladder" not in by_svc["ATVP"][4]
        assert by_svc["ATVP"][4]["options"] == {"--quality": "720"}


def test_review_fixes_eq_height_hybrid_cap_ladder_miss_and_selection():
    from downstream.downloader.core.titles import Episode
    from downstream.downloader.core.tracks import Audio, Tracks, Video
    from downstream.downloader.core.tracks.selection import Kept, TrackSelection

    # 1. Cropped 1920x960 track exposes eq_height=1080 alongside literal height=960.
    cropped_parts = [
        {
            "video": [{"id": "v-crop", "height": 960, "width": 1920, "codec": "HEVC", "range": "SDR", "bitrate": 7000}],
            "audio": [{"id": "a-en", "language": "en", "codec": "EC3", "channels": "5.1", "bitrate": 640}],
            "subtitles": [],
            "chapters": [],
        }
    ]
    cropped = tracks.build_season_tracks(cropped_parts)
    assert cropped["video"][0]["height"] == 960
    assert cropped["video"][0]["eq_height"] == 1080

    # Duplicate raw track IDs: identical content is deduplicated, distinct content gets a synthesized unique ID.
    dup_parts = [
        {
            "video": [
                {"id": "dup-v", "height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 8000},
                {"id": "dup-v", "height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 8000},
                {"id": "dup-v", "height": 720, "width": 1280, "codec": "AVC", "range": "SDR", "bitrate": 4000},
            ],
            "audio": [],
            "subtitles": [],
            "chapters": [],
        }
    ]
    dup_res = tracks.build_season_tracks(dup_parts)
    assert len(dup_res["video"]) == 2
    assert dup_res["video"][0]["id"] == "dup-v"
    assert dup_res["video"][1]["id"] == "dup-v-2"

    # 2. Capped HYBRID ladder exposes video_max_kbps=15000 and real TrackSelection keeps BOTH DV and HDR10 ingredients.
    capped_ladder = {
        "name": "Capped-Hybrid",
        "steps": [{"min": 2160, "max": 2160, "codec": "HEVC", "range": "HYBRID", "max_kbps": 15000}],
    }
    hybrid_parts = [
        {
            "video": [
                {"id": "v-dv-hi", "height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 24000},
                {"id": "v-dv-lo", "height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 12000},
                {"id": "v-hdr-hi", "height": 2160, "width": 3840, "codec": "HEVC", "range": "HDR10", "bitrate": 22000},
                {"id": "v-hdr-lo", "height": 2160, "width": 3840, "codec": "HEVC", "range": "HDR10", "bitrate": 14000},
            ],
            "audio": [{"id": "a-en", "language": "en", "codec": "EC3", "channels": "5.1", "bitrate": 640}],
            "subtitles": [],
            "chapters": [],
        }
    ]
    hyb = tracks.build_season_tracks(
        hybrid_parts,
        show={"service": "ATVP", "title": "show-1", "ladder": "Capped-Hybrid"},
        config={"quality_ladders": [capped_ladder], "settings": {}},
        request={},
    )
    assert hyb["defaults"]["video"] in ("v-dv-lo", "v-hdr-lo")
    assert hyb["defaults"]["video_range"] == "HYBRID"
    assert hyb["defaults"]["video_max_kbps"] == 15000

    ep_title = Episode(
        id_="ep-0001",
        service=object,  # type: ignore[arg-type]
        title="Show",
        season=1,
        number=1,
        name="Pilot",
        language="en",
    )
    ep_title.tracks = Tracks(
        [
            Video(
                id_="v-dv-hi",
                url="u1",
                codec=Video.Codec.HEVC,
                range_=Video.Range.DV,
                bitrate=24_000_000,
                width=3840,
                height=2160,
                language="en",
            ),
            Video(
                id_="v-dv-lo",
                url="u2",
                codec=Video.Codec.HEVC,
                range_=Video.Range.DV,
                bitrate=12_000_000,
                width=3840,
                height=2160,
                language="en",
            ),
            Video(
                id_="v-hdr-hi",
                url="u3",
                codec=Video.Codec.HEVC,
                range_=Video.Range.HDR10,
                bitrate=22_000_000,
                width=3840,
                height=2160,
                language="en",
            ),
            Video(
                id_="v-hdr-lo",
                url="u4",
                codec=Video.Codec.HEVC,
                range_=Video.Range.HDR10,
                bitrate=14_000_000,
                width=3840,
                height=2160,
                language="en",
            ),
            Audio(id_="a-en", url="a1", codec=Audio.Codec.EC3, bitrate=640_000, channels=6, language="en"),
        ]
    )
    sel = TrackSelection(
        quality=[2160],
        vcodec=[Video.Codec.HEVC],
        acodec=[],
        vbitrate=None,
        abitrate=None,
        vbitrate_min=0,
        vbitrate_max=hyb["defaults"]["video_max_kbps"],
        abitrate_min=None,
        abitrate_max=None,
        range_=[Video.Range.HYBRID],
        generated_dv_bases=[],
        channels=None,
        no_atmos=False,
        lang=["orig"],
        v_lang=None,
        a_lang=["en"],
        s_lang=None,
        video_excl=[],
        audio_excl=[],
        s_lang_excl=[],
        fsl_excl=[],
        forced_s_lang=[],
        require_audio=[],
        require_video=[],
        require_subs=[],
        forced_subs=False,
        forced_subs_only=False,
        sdh_mode="in_addition",
        exact_lang=False,
        video_only=False,
        audio_only=False,
        subs_only=False,
        chapters_only=False,
        no_subs=True,
        no_audio=False,
        no_chapters=False,
        no_video=False,
        no_attachments=False,
        audio_description=False,
        audio_description_only=False,
        worst=False,
        best_available=False,
        generate_dv=False,
    )
    outcome = sel.select(ep_title, subtitles_unsupported=False)
    assert isinstance(outcome, Kept)
    assert {v.id for v in outcome.tracks.videos} == {"v-dv-lo", "v-hdr-lo"}

    # 3. Ladder miss or strict no-ladder miss does not fall back to unconstrained video[0].
    four_k_only = {"name": "4K-Only", "steps": [{"min": 2160, "max": 2160, "codec": "HEVC", "range": "DV"}]}
    miss_ladder = tracks.build_season_tracks(
        cropped_parts,
        show={"service": "ATVP", "title": "show-1", "ladder": "4K-Only"},
        config={"quality_ladders": [four_k_only], "settings": {}},
        request={},
    )
    assert miss_ladder["defaults"]["video"] is None
    miss_req = tracks.build_season_tracks(
        cropped_parts,
        show={"service": "ATVP", "title": "show-1", "ladder": "off"},
        config={"quality_ladders": [], "settings": {}},
        request={"quality": [2160]},
    )
    assert miss_req["defaults"]["video"] is None
    best_avail_req = tracks.build_season_tracks(
        cropped_parts,
        show={"service": "ATVP", "title": "show-1", "ladder": "off"},
        config={"quality_ladders": [], "settings": {}},
        request={"quality": [2160], "best_available": True},
    )
    assert best_avail_req["defaults"]["video"] == "v-crop"


async def test_series_tracks_rejects_unpaged_season_service_invalid_ep_ids_and_isolates_request_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import requests as req_lib

    web_mod = _reload_web(tmp_path, monkeypatch)
    fake = _seed_tracks_engine()
    fake._catalogue.tracks[("STAN", "https://www.stan.com.au/watch/demo-s2")] = fake._catalogue.tracks[
        ("STAN", "https://www.stan.com.au/watch/demo")
    ]
    web_mod.sonarr_sync.set_engine(fake)

    password = secrets.token_hex(12)
    cfg = web_mod.read_config()
    cfg["auth"] = {"password": web_mod.hash_password(password), "secret": "review-tracks-secret"}
    cfg["series"] = {
        55555: {
            "service": "ATVP",
            "title": "https://tv.apple.com/show/demo",
            "season_pages": {
                2: {"service": "STAN", "url": "https://www.stan.com.au/watch/demo-s2", "season": 1},
            },
            "options": {},
            "service_options": {},
        },
        77777: {
            "service": "ATVP",
            "title": "https://tv.apple.com/show/demo",
            "options": {},
            "service_options": {},
        },
    }
    web_mod.write_config(cfg)

    now = datetime.now(timezone.utc)
    past = (now - timedelta(days=3)).isoformat().replace("+00:00", "Z")
    eps_by_series = {
        55: [
            {"id": 501, "seasonNumber": 1, "episodeNumber": 1, "title": "S1E1", "airDateUtc": past, "runtime": 42},
            {"id": 502, "seasonNumber": 2, "episodeNumber": 1, "title": "S2E1", "airDateUtc": past, "runtime": 42},
        ],
        77: [
            {"id": 701, "seasonNumber": 1, "episodeNumber": 1, "title": "S1E1", "airDateUtc": past, "runtime": 42},
            {"id": 702, "seasonNumber": 2, "episodeNumber": 1, "title": "S2E1", "airDateUtc": past, "runtime": 42},
        ],
    }
    monkeypatch.setattr(
        web_mod.sonarr_sync,
        "sonarr_series",
        lambda wanted, keep=3600: {
            55555: {"id": 55, "tvdbId": 55555, "title": "Paged Show", "runtime": 42},
            77777: {"id": 77, "tvdbId": 77777, "title": "NetErr Show", "runtime": 42},
        },
    )
    monkeypatch.setattr(
        web_mod.sonarr_sync,
        "sonarr_get",
        lambda path, **kw: eps_by_series.get(kw.get("seriesId"), []) if path == "episode" else [],
    )

    def _net_err_s1(service: str, title_id: str, *, wanted=None, options=None, remote=None, policy=None):
        if title_id == "https://tv.apple.com/show/demo" and wanted == ["S01E01"] and service == "ATVP":
            raise req_lib.ConnectionError("upstream reset")
        return TrackList(raw={"episodes": _sample_parts()})

    app = web_mod.build_app(
        engine=fake,
        register_loops=False,
        serve_cfg={"api_secret": "review-tracks-dl"},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )

    hdr = {"X-DownStream": "1"}
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/api/login", json={"password": password}, headers=hdr)).status == 200

        # 1. Switching Season 2 back to ATVP is rejected because Season 2 executes STAN's season_page.
        r_paged = await client.post("/api/series/55555/tracks", json={"seasons": [2], "service": "ATVP"}, headers=hdr)
        assert r_paged.status == 200
        s2_err = (await r_paged.json())["seasons"]["2"]
        assert "not configured on ATVP" in s2_err["error"]
        assert s2_err["video"] == []

        # 2. Invalid/wrong-season episodeIds return a per-season error instead of falling back to another episode.
        r_bad_ep = await client.post(
            "/api/series/55555/tracks", json={"seasons": [1], "episodeIds": {"1": [99999]}}, headers=hdr
        )
        assert r_bad_ep.status == 200
        bad_ep_body = (await r_bad_ep.json())["seasons"]["1"]
        assert "not found in season 1" in bad_ep_body["error"]
        assert bad_ep_body["video"] == []

        # 3. requests.RequestException on Season 1 is isolated per-season; Season 2 still returns tracks.
        fake.on_call("catalogue.list_tracks", _net_err_s1)
        r_net = await client.post("/api/series/77777/tracks", json={"seasons": [1, 2]}, headers=hdr)
        assert r_net.status == 200
        net_body = await r_net.json()
        assert "upstream reset" in net_body["seasons"]["1"]["error"]
        assert "error" not in net_body["seasons"]["2"]
        assert len(net_body["seasons"]["2"]["video"]) == 3


def test_bypass_ladder_strips_generate_dv_for_non_hybrid_and_pins_target_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod = _reload_web(tmp_path, monkeypatch)
    sync_mod = web_mod.sonarr_sync
    fake = _seed_tracks_engine()
    fake._system.config_data.dl.update({"generate_dv": True})
    sync_mod.set_engine(fake.sync())
    monkeypatch.setattr(sync_mod, "no_cdm", lambda tag, config=None, engine=None: "")
    monkeypatch.setattr(sync_mod, "notify", lambda *a, **k: None)

    captured_requests: list[dict[str, Any]] = []
    monkeypatch.setattr(
        sync_mod,
        "run_job_retrying",
        lambda payload, run=None, **kw: captured_requests.append(dict(payload)),
    )

    config = sync_mod.read_file()
    config["series"] = {
        655: {
            "service": "ATVP",
            "title": "https://tv.apple.com/show/demo",
            "options": {"--generate-dv": True},
            "service_options": {},
            "sources": [
                {"service": "ATVP", "title": "https://tv.apple.com/show/demo", "options": {"--generate-dv": True}},
                {"service": "STAN", "title": "https://www.stan.com.au/watch/demo"},
            ],
        }
    }
    ep = {
        "id": 955,
        "seriesId": 66,
        "seasonNumber": 1,
        "episodeNumber": 1,
        "title": "Pilot",
        "hasFile": False,
        "monitored": True,
        "series": {"id": 66, "tvdbId": 655, "title": "GenDV Pin Show"},
    }

    # 1. Explicit HDR10+ pick strips inherited generate_dv so it does not convert to HYBRID.
    sync_mod.sync(
        config,
        {},
        [ep],
        manual=True,
        kind="manual",
        service="ATVP",
        extra={
            "service": "ATVP",
            "options": {
                "--quality": "2160",
                "--vcodec": "HEVC",
                "--range": "HDR10+",
                "--a-lang": "en",
                "--no-subs": True,
            },
            "service_options": {},
            "bypass_ladder": True,
        },
    )
    assert len(captured_requests) == 1
    assert captured_requests[0]["range"] == ["HDR10+"]
    assert "generate_dv" not in captured_requests[0]

    # 2. Explicit HYBRID pick preserves inherited generate_dv.
    sync_mod.sync(
        config,
        {},
        [ep],
        manual=True,
        kind="manual",
        service="ATVP",
        extra={
            "service": "ATVP",
            "options": {
                "--quality": "2160",
                "--vcodec": "HEVC",
                "--range": "HYBRID",
                "--a-lang": "en",
                "--no-subs": True,
            },
            "service_options": {},
            "bypass_ladder": True,
        },
    )
    assert len(captured_requests) == 2
    assert captured_requests[1]["range"] == ["HYBRID"]
    assert captured_requests[1].get("generate_dv") is True

    # 3. When target_service (ATVP) fails on a manual bypass_ladder download, sync does NOT fall back to STAN.
    def _fail_atvp_only(service: str, title_id: str, *, wanted=None, options=None, remote=None, policy=None):
        if service == "ATVP":
            raise EngineError(APIErrorCode.TRACK_NOT_FOUND, "S01E01 missing on ATVP")
        return TrackList(raw={"episodes": _sample_parts()})

    fake.on_call("catalogue.list_tracks", _fail_atvp_only)
    sync_mod.sync(
        config,
        {},
        [ep],
        manual=True,
        kind="manual",
        service="ATVP",
        extra={
            "service": "ATVP",
            "options": {"--quality": "1080", "--vcodec": "AVC", "--a-lang": "en", "--no-subs": True},
            "service_options": {},
            "bypass_ladder": True,
        },
    )
    assert len(captured_requests) == 2

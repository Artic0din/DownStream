"""Choose Tracks pre-selects what the downloader's own selection keeps when a priority list applies."""

from __future__ import annotations

import inspect
import secrets
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer
from langcodes import Language

from downstream.downloader.commands.dl import apply_priority_lists, dl
from downstream.downloader.core.config import config as downloader_config
from downstream.downloader.core.engine import EmbeddedEngine, EngineConfig, FakeEngine
from downstream.downloader.core.run_plan import cast_plan
from downstream.downloader.core.titles import Episode, Series
from downstream.downloader.core.tracks import Tracks
from downstream.downloader.core.wire import build_tracks
from downstream.web import tracks
from tests.downloader.lang_selection import test_kind_only_selection as harness
from tests.web.test_stream_profiles import config_for
from tests.web.test_tracks import _reload_web

SHOW = {"service": "NF", "title": "show-1", "ladder": "off"}
LISTS = ("range_priority", "vcodec_priority", "acodec_priority", "audio_quality_priority")


def video(id_: str, codec: str, range_: str, height: int = 2160, kbps: int | None = 9000, **extra: Any) -> dict:
    return {
        "id": id_,
        "codec": codec,
        "range": range_,
        "width": height * 16 // 9,
        "height": height,
        "bitrate": kbps,
        "language": "en",
        "is_original_lang": extra.get("language", "en") == "en",
        **extra,
    }


def audio(id_: str, codec: str, channels: str | None, kbps: int | None, **extra: Any) -> dict:
    original = extra.get("language", "en") == "en"
    return {
        "id": id_,
        "codec": codec,
        "channels": channels,
        "bitrate": kbps,
        "language": "en",
        "is_original": original,
        "is_original_lang": original,
        **extra,
    }


# Each kind in the order the downloader's listing sends it: highest bitrate first.
VIDEOS: dict[str, list[dict]] = {
    "one-height": [
        video("hevc-dv", "HEVC", "DV", kbps=18000),
        video("hevc-hdr10", "HEVC", "HDR10", kbps=16000),
        video("hevc-sdr", "HEVC", "SDR", kbps=14000),
        video("avc-sdr", "AVC", "SDR", kbps=12000),
    ],
    "best-height-is-hdr-only": [
        video("hevc-dv-2160", "HEVC", "DV", kbps=18000),
        video("hevc-hdr10-1080", "HEVC", "HDR10", 1080, 8000),
        video("avc-sdr-1080", "AVC", "SDR", 1080, 6000),
        video("hevc-sdr-1080", "HEVC", "SDR", 1080, 5000),
        video("avc-sdr-720", "AVC", "SDR", 720, 3000),
    ],
    "dv-bases": [
        video("dv", "HEVC", "DV", kbps=18000),
        video("dv-hdr10", "HEVC", "DV", kbps=17000, hdr10_base=True),
        video("dv-hdr10p", "HEVC", "DV", kbps=16000, hdr10plus=True),
        video("hdr10-dv", "HEVC", "HDR10", kbps=15000, dv_compatible_bitstream=True),
        video("hdr10p", "HEVC", "HDR10P", kbps=14000),
        video("sdr", "AVC", "SDR", kbps=9000),
    ],
    "cropped-and-3d": [
        video("3d", "HEVC", "SDR", kbps=30000, stereo=True),
        video("cropped", "AVC", "SDR", 1606, 10000, width=3840),
        video("uncropped", "AVC", "SDR", kbps=9000),
    ],
    "ties": [
        video("avc-first", "AVC", "SDR"),
        video("avc-second", "AVC", "SDR"),
        video("hevc-first", "HEVC", "SDR"),
        video("hevc-second", "HEVC", "SDR"),
    ],
    "lcevc": [video("lcevc", "LCEVC", "SDR", kbps=20000), video("hevc-sdr", "HEVC", "SDR")],
    "missing-facts": [
        video("avc-sdr", "AVC", "SDR", kbps=4000),
        video("no-bitrate", "AVC", "SDR", kbps=None),
        video("no-codec", "None", "SDR", kbps=None),
        video("no-range", "HEVC", "", kbps=None),
    ],
    "unknown-range": [
        video("hevc-hdr10", "HEVC", "HDR10", kbps=16000),
        video("avc-sdr", "AVC", "SDR", kbps=12000),
        video("hevc-hdr11", "HEVC", "HDR11", kbps=8000),
    ],
    "hdr-only": [video("hevc-dv", "HEVC", "DV", kbps=18000), video("hevc-hdr10", "HEVC", "HDR10", kbps=16000)],
    "several-languages": [
        video("de-dv", "HEVC", "DV", kbps=18000, language="de"),
        video("de-sdr", "AVC", "SDR", kbps=17000, language="de"),
        video("en-hdr10", "HEVC", "HDR10", kbps=16000),
        video("en-sdr", "AVC", "SDR", kbps=9000),
        video("fr-dv", "HEVC", "DV", kbps=8000, language="fr"),
    ],
    "regional-languages": [
        video("en-gb-1080", "HEVC", "SDR", 1080, 9000, language="en-GB", is_original_lang=True),
        video("en-us", "AVC", "SDR", kbps=6000, language="en-US", is_original_lang=True),
        video("en-us-hevc", "HEVC", "HDR10", kbps=5000, language="en-US", is_original_lang=True),
    ],
    "best-height-in-another-language": [
        video("fr-sdr", "HEVC", "SDR", kbps=14000, language="fr"),
        video("en-hdr10-1080", "HEVC", "HDR10", 1080, 8000),
        video("en-sdr-1080", "AVC", "SDR", 1080, 6000),
    ],
}

AUDIO: dict[str, list[dict]] = {
    "formats": [
        audio("atmos-51", "EC3", "5.1", 768, atmos=True, joc=16),
        audio("ec3-51", "EC3", "5.1", 640),
        audio("ac3-51", "AC3", "5.1", 448),
        audio("ec3-20", "EC3", "2.0", 224),
        audio("aac-51", "AAC", "5.1", 192),
        audio("aac-20", "AAC", "2.0", 128),
    ],
    "no-atmos": [audio("ec3-51", "EC3", "5.1", 640), audio("aac-20", "AAC", "2.0", 128)],
    "ties": [
        audio("aac-51", "AAC", "5.1", 192),
        audio("aac-20-first", "AAC", "2.0", 192),
        audio("aac-20-second", "AAC", "2.0", 192),
        audio("ec3-20", "EC3", "2.0", 192),
    ],
    "missing-facts": [
        audio("aac-20", "AAC", "2.0", 128),
        audio("aac-no-channels", "AAC", None, 96),
        audio("ec3-no-bitrate", "EC3", "5.1", None),
        audio("no-codec", "None", "2.0", None),
    ],
    "layouts": [
        audio("ec3-514", "EC3", "5.1.4", 1024),
        audio("ec3-60", "EC3", "6.0", 640),
        audio("ec3-71", "EC3", "7.1", 512),
        audio("aac-10", "AAC", "1.0", 64),
    ],
    "several-languages": [
        audio("en-ec3", "EC3", "5.1", 640),
        audio("fr-ec3", "EC3", "5.1", 640, language="fr"),
        audio("de-ec3", "EC3", "5.1", 640, language="de"),
        audio("en-aac", "AAC", "2.0", 128),
        audio("fr-aac", "AAC", "2.0", 128, language="fr"),
    ],
    "regional-languages": [
        audio("en-ec3", "EC3", "5.1", 640),
        audio("en-gb-aac", "AAC", "2.0", 128, language="en-GB", is_original_lang=True),
        audio("es-ec3", "EC3", "5.1", 640, language="es-419"),
        audio("es-es-aac", "AAC", "2.0", 128, language="es-ES"),
    ],
    "audio-description": [
        audio("ad-ec3", "EC3", "5.1", 640, descriptive=True),
        audio("ec3", "EC3", "5.1", 448),
        audio("aac", "AAC", "2.0", 128),
        audio("ad-aac", "AAC", "2.0", 96, descriptive=True),
    ],
}

# The requests under which the downloader ranks the video by a list.
VIDEO_REQUESTS: dict[str, dict[str, Any]] = {
    "range": {"range_priority": ["SDR"]},
    "range-order": {"range_priority": ["DV+HDR10+", "DV+HDR10", "HDR10", "SDR", "DV"]},
    "codec": {"vcodec_priority": ["AVC"]},
    "codec-of-no-range": {"vcodec_priority": ["HEVC"]},
    "codec-order": {"vcodec_priority": ["OTHER", "AVC", "HEVC"]},
    "both": {"range_priority": ["HDR10", "SDR"], "vcodec_priority": ["AVC", "HEVC"]},
    "other-spellings": {"range_priority": ["hdr10p", "sdr"], "vcodec_priority": ["h.264"]},
    "no-match": {"range_priority": ["HLG"], "vcodec_priority": ["AV1"]},
    "named-codec": {"vcodec": ["HEVC"], "range_priority": ["SDR"], "vcodec_priority": ["AVC"]},
    "named-codecs": {"vcodec": ["HEVC", "AVC"], "range_priority": ["SDR", "HDR10"]},
    "named-lcevc": {"vcodec": ["LCEVC"], "range_priority": ["SDR"]},
    "named-range": {"range": ["HDR10"], "range_priority": ["SDR"], "vcodec_priority": ["AVC"]},
    "named-ranges": {"range": ["HDR10", "SDR"], "vcodec_priority": ["AVC"]},
    "generate-dv": {"generate_dv": True, "range_priority": ["DV"], "vcodec_priority": ["AVC"]},
    "quality": {"quality": [1080], "range_priority": ["SDR"], "vcodec_priority": ["HEVC"]},
    "exact-height": {"quality": [2160], "best_available": True, "range_priority": ["HLG", "SDR"]},
    "lowest-quality-first": {"quality": [1080, 2160], "best_available": True, "range_priority": ["SDR"]},
    "missing-quality": {"quality": [480], "range_priority": ["SDR"]},
    "best-available": {"quality": [480], "best_available": True, "vcodec_priority": ["AVC"]},
    "best-available-range": {"quality": [480], "best_available": True, "range_priority": ["HDR10", "SDR"]},
    "bitrate-range": {"vbitrate_range": "5000-16500", "range_priority": ["DV", "SDR"]},
    "worst": {"worst": True, "vcodec_priority": ["AVC"]},
    "language": {"lang": ["fr", "en"], "best_available": True, "range_priority": ["SDR"]},
    "video-language": {"v_lang": ["de"], "range_priority": ["SDR"]},
    "every-language": {"v_lang": ["all"], "range_priority": ["DV", "SDR"]},
    "best-languages": {"v_lang": ["best"], "range_priority": ["SDR"]},
    "best-and-a-language": {"v_lang": ["best", "de"], "best_available": True, "range_priority": ["SDR"]},
    "excluded-language": {"v_lang": ["all", "-de"], "range_priority": ["DV", "SDR"]},
    "exact-excluded-language": {"v_lang": ["all", "-en"], "exact_lang": True, "range_priority": ["SDR"]},
}

# The requests under which the downloader ranks the audio by a list.
AUDIO_REQUESTS: dict[str, dict[str, Any]] = {
    "format": {"acodec_priority": ["AAC"]},
    "format-order": {"acodec_priority": ["AC3", "ATMOS", "EC3"]},
    "format-without-atmos": {"acodec_priority": ["EC3"]},
    "channels": {"audio_quality_priority": ["2.0"]},
    "channel-order": {"audio_quality_priority": ["7.1", "5.1", "2.0"]},
    "both": {"acodec_priority": ["EC3", "AAC"], "audio_quality_priority": ["2.0", "5.1"]},
    "other-spellings": {"acodec_priority": ["eac3"], "audio_quality_priority": ["2"]},
    "no-match": {"acodec_priority": ["FLAC"], "audio_quality_priority": ["3.0"]},
    "named-codec": {"acodec": ["EC3"], "acodec_priority": ["AAC"], "audio_quality_priority": ["2.0"]},
    "named-codecs": {"acodec": ["EC3", "AAC"], "audio_quality_priority": ["2.0"]},
    "no-atmos": {"no_atmos": True, "audio_quality_priority": ["5.1"]},
    "languages": {"a_lang": ["fr", "en"], "acodec_priority": ["AAC"]},
    "every-language": {"a_lang": ["all"], "acodec_priority": ["AAC"]},
    "one-language": {"a_lang": ["en"], "acodec_priority": ["AAC"]},
    "a-language-and-its-region": {"a_lang": ["en", "en-GB"], "audio_quality_priority": ["2.0"]},
    "excluded-language": {"a_lang": ["all", "-es"], "acodec_priority": ["AAC"]},
    "exact-excluded-language": {"a_lang": ["all", "-en"], "exact_lang": True, "acodec_priority": ["AAC"]},
    "with-description": {"audio_description": True, "acodec_priority": ["AAC"]},
    "description-only": {"audio_description_only": True, "audio_description": True, "acodec_priority": ["AAC"]},
}


def picker_default(part: dict, request: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    kwargs = {"show": SHOW, "config": {}, **kwargs}
    return tracks.build_season_tracks([part], request=request, **kwargs)["defaults"]


def downloader_keeps(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, part: dict, request: dict[str, Any]
) -> dict[str, list[str]] | None:
    """The track ids ``dl.result`` keeps for the same listing and job request, or None when it skips the episode."""

    class Listed(harness.FakeService):
        def get_titles(self) -> Series:
            titles = super().get_titles()
            for title in titles:
                title.language = Language.get(part["title"]["language"])
            return titles

        def get_tracks(self, title: Episode) -> Tracks:
            return build_tracks(part)

    params = cast_plan(request, request.keys()).params
    apply_priority_lists(params, range_auto="range" not in request)
    flags = {k: v for k, v in params.items() if k in inspect.signature(dl.result).parameters}
    kept = harness.run(monkeypatch, caplog, {1: {}}, service=Listed({1: {}}), **flags)
    return kept if isinstance(kept, dict) else None


@pytest.fixture(autouse=True)
def no_global_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(downloader_config, "video", {})
    monkeypatch.setattr(downloader_config, "audio", {})


# Not a matter of ranking: under a bitrate range the picker keeps a video of unknown bitrate, and the downloader drops it.
FILTERED_APART = {("missing-facts", "bitrate-range")}


@pytest.mark.parametrize(
    ("listing", "request_name"), [pair for pair in product(VIDEOS, VIDEO_REQUESTS) if pair not in FILTERED_APART]
)
def test_default_video_is_the_one_the_downloader_keeps(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, listing: str, request_name: str
) -> None:
    part = {"title": {"language": "en"}, "video": VIDEOS[listing], "audio": AUDIO["no-atmos"]}
    # the audio languages are not what this test asks about
    request = {"a_lang": ["en"], **VIDEO_REQUESTS[request_name]}
    kept = downloader_keeps(monkeypatch, caplog, part, request)
    default = picker_default(part, request)["video"]
    if kept is None:
        assert default is None
    else:
        # the picker holds one video, and the downloader keeps one for each named range, codec and language
        assert default in kept["video"]
        if request_name not in ("named-codecs", "named-ranges"):  # there the picker takes the best, not the first named
            assert default == kept["video"][0]


def test_a_hybrid_that_can_be_built_is_kept_over_a_codec_list() -> None:
    part = {"video": VIDEOS["dv-bases"], "audio": AUDIO["no-atmos"]}
    default = picker_default(part, {"range": ["HYBRID"], "vcodec_priority": ["AVC"]})
    assert (default["video"], default["video_range"]) == ("dv", "HYBRID")


@pytest.mark.parametrize("request_name", AUDIO_REQUESTS)
@pytest.mark.parametrize("listing", AUDIO)
def test_default_audio_is_what_the_downloader_keeps(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, listing: str, request_name: str
) -> None:
    part = {"title": {"language": "en"}, "video": [video("v", "AVC", "SDR")], "audio": AUDIO[listing]}
    request = {"best_available": True, **AUDIO_REQUESTS[request_name]}
    kept = downloader_keeps(monkeypatch, caplog, part, request)
    assert sorted(picker_default(part, request)["audio"]) == sorted(kept["audio"] if kept else [])


@pytest.mark.parametrize("list_", [{"acodec_priority": ["AAC"]}, {"audio_quality_priority": ["2.0"]}])
@pytest.mark.parametrize(
    "languages", [{"a_lang": ["en", "en-AU"]}, {"a_lang": ["en", "orig"]}, {"lang": ["orig", "en"]}]
)
def test_a_region_asked_for_with_its_language_leaves_out_the_other_regions(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, languages: dict, list_: dict
) -> None:
    listing = [
        audio("au-ec3", "EC3", "5.1", 640, language="en-AU", is_original=True, is_original_lang=True),
        audio("gb-aac", "AAC", "2.0", 256, language="en-GB"),
        audio("au-aac", "AAC", "2.0", 128, language="en-AU", is_original=True, is_original_lang=True),
    ]
    part = {"title": {"language": "en-AU"}, "video": [video("v", "AVC", "SDR", language="en-AU")], "audio": listing}
    request = {"best_available": True, **languages, **list_}
    kept = downloader_keeps(monkeypatch, caplog, part, request)
    assert kept and picker_default(part, request)["audio"] == kept["audio"] == ["au-aac"]


@pytest.mark.parametrize("channels", ["stereo", "NaN", "inf", float("nan"), float("inf"), "9" * 400])
def test_an_unreadable_channel_layout_ranks_as_unlisted(channels: str | float) -> None:
    listing = [
        audio("odd", "EC3", channels, 640),
        audio("aac-51", "AAC", "5.1", 192),
        audio("aac-20", "AAC", "2.0", 128),
    ]  # type: ignore[arg-type]
    part = {"video": [video("v", "AVC", "SDR")], "audio": listing}
    assert picker_default(part, {"audio_quality_priority": ["2.0"]})["audio"] == ["aac-20"]
    assert picker_default(part, {"acodec_priority": ["EC3"]})["audio"] == ["odd"]


def test_every_list_together_picks_the_first_choices() -> None:
    part = {"video": VIDEOS["one-height"], "audio": AUDIO["no-atmos"]}
    lists = {
        "range_priority": ["SDR"],
        "vcodec_priority": ["AVC"],
        "acodec_priority": ["AAC"],
        "audio_quality_priority": ["2.0"],
    }
    default = picker_default(part, lists)
    assert (default["video"], default["audio"]) == ("avc-sdr", ["aac-20"])


@pytest.mark.parametrize(
    "request_",
    [
        {},
        dict.fromkeys(LISTS, []),
        {"range": ["HDR10", "DV"], "range_priority": ["SDR"]},
        {"generate_dv": True, "range_priority": ["SDR"]},
        {"vcodec": ["HEVC"], "vcodec_priority": ["AVC"]},
        {"range_priority": ["HDR11"], "vcodec_priority": ["MPEG2"], "acodec_priority": ["TRUEHD"]},
        {"audio_quality_priority": ["9" * 400]},
    ],
    ids=["unset", "cleared", "named-range", "generate-dv", "named-codec", "unreadable", "endless-channels"],
)
def test_without_a_list_that_applies_the_default_stays_the_highest_quality(request_: dict[str, Any]) -> None:
    part = {"video": VIDEOS["one-height"], "audio": AUDIO["formats"]}
    default = picker_default(part, request_)
    assert (default["video"], default["audio"]) == ("hevc-dv", ["atmos-51"])


def test_a_list_ranks_every_video_when_the_listing_marks_none_as_original() -> None:
    part = {"video": [{**v, "is_original_lang": False} for v in VIDEOS["one-height"]], "audio": AUDIO["no-atmos"]}
    assert picker_default(part, {"range_priority": ["SDR"], "vcodec_priority": ["AVC"]})["video"] == "avc-sdr"


def test_a_quality_ladder_decides_before_any_list() -> None:
    part = {"video": VIDEOS["best-height-is-hdr-only"], "audio": AUDIO["formats"]}
    ladder = {"name": "HDR", "steps": [{"codec": "HEVC", "range": "HDR10", "min": 1080, "max": 1080}], "audio": ["en"]}
    laddered = {"show": {**SHOW, "ladder": "HDR"}, "config": {"quality_ladders": [ladder]}}
    lists = {"range_priority": ["SDR"], "vcodec_priority": ["AVC"], "acodec_priority": ["AAC"]}
    default = picker_default(part, lists, **laddered)
    assert default["video"] == "hevc-hdr10-1080"
    assert default == picker_default(part, {}, **laddered)


def test_a_streaming_profile_decides_before_any_list() -> None:
    part = {"video": VIDEOS["one-height"], "audio": AUDIO["formats"]}
    profiled = {"show": {"service": "NF", "title": "1"}, "config": config_for("Maximum Quality")}
    lists = {"range_priority": ["SDR"], "vcodec_priority": ["AVC"], "acodec_priority": ["AAC"]}
    default = picker_default(part, lists, **profiled)
    assert default["video"] == "hevc-dv"
    assert default == picker_default(part, {}, **profiled)


CLEAR = {"clear": True}


@pytest.mark.parametrize(
    ("defaults", "series", "expected"),
    [
        ({}, {}, ("avc-sdr", ["aac-20"])),
        ({"--vcodec-priority": "HEVC", "--acodec-priority": "EC3"}, {}, ("hevc-sdr", ["ec3-51"])),
        (
            {"--vcodec-priority": "HEVC", "--acodec-priority": "EC3"},
            {"--vcodec-priority": "AVC", "--acodec-priority": "AAC"},
            ("avc-sdr", ["aac-20"]),
        ),
        ({}, {"--range-priority": "HDR10,SDR"}, ("hevc-hdr10", ["aac-20"])),
        ({}, {"--range": "DV"}, ("hevc-dv", ["aac-20"])),
        ({}, {"--range-priority": CLEAR, "--vcodec-priority": CLEAR}, ("hevc-dv", ["aac-20"])),
        ({}, {"--acodec-priority": CLEAR, "--audio-quality-priority": CLEAR}, ("avc-sdr", ["ec3-51"])),
    ],
    ids=[
        "downloader-only",
        "web-defaults",
        "series-over-defaults",
        "series-range-list",
        "named-range",
        "no-video",
        "no-audio",
    ],
)
async def test_the_tracks_endpoint_reads_the_lists_each_layer_sets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defaults: dict, series: dict, expected: tuple[str, list[str]]
) -> None:
    monkeypatch.setattr(downloader_config, "video", {"range_priority": ["SDR"], "codec_priority": ["AVC"]})
    monkeypatch.setattr(downloader_config, "audio", {"codec_priority": ["AAC"], "channel_priority": ["2.0"]})
    downloader = replace(await EmbeddedEngine().system.config(), dl={}, cdm={})

    web_mod = _reload_web(tmp_path, monkeypatch)
    url = "https://www.netflix.com/title/1"
    part = {"video": VIDEOS["one-height"], "audio": AUDIO["no-atmos"], "subtitles": [], "chapters": []}
    fake = FakeEngine(
        services=[{"tag": "NF", "url": "https://www.netflix.com", "help": "Netflix"}],
        config=downloader,
        tracks={("NF", url): {"episodes": [part]}},
    )
    web_mod.sonarr_sync.set_engine(fake)
    password = secrets.token_urlsafe(16)
    cfg = web_mod.read_config()
    cfg["auth"] = {"password": web_mod.hash_password(password), "secret": secrets.token_hex(32)}
    cfg["defaults"] = defaults
    cfg["series"] = {7: {"service": "NF", "title": url, "options": series, "service_options": {}}}
    web_mod.write_config(cfg)
    episodes = [
        {"id": n, "seasonNumber": n, "episodeNumber": 1, "title": "Pilot", "airDateUtc": "2026-01-01T00:00:00Z"}
        for n in (1, 2)
    ]
    show = {"id": 70, "tvdbId": 7, "title": "Show", "runtime": 45}
    monkeypatch.setattr(web_mod.sonarr_sync, "sonarr_series", lambda wanted, keep=3600: {7: show})
    monkeypatch.setattr(web_mod.sonarr_sync, "sonarr_get", lambda path, **kw: episodes if path == "episode" else [])
    list_tracks = web_mod.sonarr_sync.list_tracks

    def list_then_clear_the_lists(*args: Any, **kwargs: Any) -> list[dict]:
        listed = list_tracks(*args, **kwargs)
        fake.system.config_data = replace(downloader, video={}, audio={})
        return listed

    monkeypatch.setattr(web_mod.sonarr_sync, "list_tracks", list_then_clear_the_lists)

    app = web_mod.build_app(
        engine=fake,
        register_loops=False,
        serve_cfg={"api_secret": secrets.token_hex(16)},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )
    headers = {"X-DownStream": "1"}
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/api/login", json={"password": password}, headers=headers)).status == 200
        answer = await client.post("/api/series/7/tracks", json={"seasons": [1, 2]}, headers=headers)
        seasons = (await answer.json())["seasons"]
    assert sorted(seasons) == ["1", "2"]
    for season in seasons.values():  # one read of the downloader's lists, before anything is listed, serves them all
        assert "error" not in season
        assert (season["defaults"]["video"], season["defaults"]["audio"]) == expected


@pytest.mark.parametrize("section", ["no", 123, True, None, ["SDR"], {"range_priority": ["SDR"], "api_key": "hidden"}])
async def test_the_downloader_reports_only_the_priority_lists(monkeypatch: pytest.MonkeyPatch, section: Any) -> None:
    monkeypatch.setattr(downloader_config, "video", section)
    monkeypatch.setattr(downloader_config, "audio", section)
    reported = await EmbeddedEngine().system.config()
    lists = {"range_priority": ["SDR"]} if isinstance(section, dict) else {}
    assert (reported.video, reported.audio) == (lists, {})
    assert tracks.with_global_priorities({}, reported)["range_priority"] == lists.get("range_priority")


def test_the_engine_config_carries_the_video_and_audio_lists() -> None:
    lists = {"video": {"range_priority": ["SDR"]}, "audio": {"codec_priority": ["AAC"]}}
    assert EngineConfig(**lists).to_dict().items() >= lists.items()

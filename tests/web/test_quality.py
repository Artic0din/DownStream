"""Direct in-process tests for the consolidated downstream.web.quality module."""

from __future__ import annotations

import pytest

from downstream.web import quality


def test_eq_height_handles_cropped_widescreen_dci_and_missing_dimensions():
    assert quality.eq_height(None) == 0
    assert quality.eq_height({}) == 0
    assert quality.eq_height({"height": 720}) == 720
    assert quality.eq_height({"height": 900}) == 900
    assert quality.eq_height({"width": 1920, "height": 800}) == 1080
    assert quality.eq_height({"width": 1920, "height": 960}) == 1080
    assert quality.eq_height({"width": 1918, "height": 802}) == 1080
    assert quality.eq_height({"width": 1998, "height": 1080}) == 1080
    assert quality.eq_height({"width": 2160, "height": 1080}) == 1080
    assert quality.eq_height({"width": 3840, "height": 1920}) == 2160
    assert quality.eq_height({"width": 4096, "height": 2160}) == 2160
    assert quality.eq_height({"width": 4096, "height": 1440}) == 2304
    assert quality.eq_height({"width": 1280, "height": 534}) == 720


def test_normalization_and_hybrid_detection():
    assert quality.norm_codec_name("h.265") == "HEVC"
    assert quality.norm_codec_name("x264") == "AVC"
    assert quality.norm_codec_name("H266") == "VVC"
    assert quality.norm_codec_name("av1") == "AV1"

    assert quality.norm_range_name("hdr10+") == "HDR10P"
    assert quality.norm_range_name(" dv ") == "DV"

    assert quality.is_hybrid_range("HYBRID") is True
    assert quality.is_hybrid_range("DV+HDR10+") is True
    assert quality.is_hybrid_range(["SDR", "DV+HDR10"]) is True
    assert quality.is_hybrid_range(["DV", "HDR10"]) is False
    assert quality.is_hybrid_range(None) is False

    assert quality.ladder_uses_hybrid({"steps": [{"range": "HYBRID"}]}) is True
    assert quality.ladder_uses_hybrid({"steps": [{"range": "DV"}]}) is False
    assert quality.ladder_uses_hybrid(None) is False


def test_track_hdr_rank_is_layers_aware_and_canonical():
    assert quality.track_hdr_rank({"layers": ["DV", "HDR10"]}) == 5
    assert quality.track_hdr_rank({"layers": ["dv", "HDR10+"]}) == 5
    assert quality.track_hdr_rank({"range": "HYBRID"}) == 5
    assert quality.track_hdr_rank({"range": "DV+HDR10P"}) == 5
    assert quality.track_hdr_rank({"range": "DV"}) == 4
    assert quality.track_hdr_rank({"layers": ["HDR10P", "HDR10"]}) == 3
    assert quality.track_hdr_rank({"range": "HDR10+"}) == 3
    assert quality.track_hdr_rank({"range": "HDR10"}) == 2
    assert quality.track_hdr_rank({"range": "HLG"}) == 1
    assert quality.track_hdr_rank({"range": "SDR"}) == 0
    assert quality.track_hdr_rank({"range": ""}) == 0
    assert quality.track_hdr_rank(None) == 0


def test_audio_layout_label_and_summarize_tracks_use_canonical_hdr_ranking():
    assert quality.audio_layout("5.1.4") == (5, 1, 4)
    assert quality.audio_layout(2.0) == (2, 0)
    assert quality.audio_layout(None) == (0,)
    assert quality.audio_layout("invalid") == (0,)

    assert quality.audio_label({"codec_display": "DD+", "channels": "5.1", "atmos": True}) == "DD+ 5.1 Atmos"
    assert quality.audio_label({"codec_display": "DD+ Atmos", "channels": "5.1", "atmos": True}) == "DD+ Atmos 5.1"
    assert quality.audio_label({"codec": "AAC", "channels": 2.0}) == "AAC 2.0"
    assert quality.audio_label(None) == ""

    assert quality.summarize_tracks([]) is None
    assert quality.summarize_tracks([{"video": [], "audio": []}]) is None

    # Canonical HDR ranking: DV beats higher-bitrate HDR10 at the same resolution.
    summary = quality.summarize_tracks(
        [
            {
                "video": [
                    {"height": 2160, "codec": "HEVC", "range": "HDR10", "bitrate": 25000},
                    {"height": 2160, "codec": "HEVC", "range": "DV", "bitrate": 16000},
                ],
                "audio": [
                    {"codec_display": "AAC", "channels": "2.0", "bitrate": 256},
                    {"codec_display": "DD+", "channels": "5.1", "atmos": True, "bitrate": 768},
                ],
            }
        ]
    )
    assert summary == {"video": "2160p HEVC DV", "audio": "DD+ 5.1 Atmos"}


def test_step_of_and_fits_use_single_1_indexed_convention_and_exact_layer_matching():
    ladder = {
        "name": "Hybrid-4K",
        "steps": [
            {"codec": "HEVC", "range": "HYBRID", "min": 2160, "max": 0},
            {"codec": "HEVC", "range": "HDR10P", "min": 2160, "max": 0},
            {"codec": "HEVC", "range": "DV", "min": 2160, "max": 0},
            {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080, "max_kbps": 8000},
        ],
    }

    assert quality.step_of(ladder, {"height": 2160, "codec": "HEVC", "range": "DV", "layers": ["DV", "HDR10"]}) == 1
    assert quality.step_of(ladder, {"height": 2160, "codec": "HEVC", "range": "HDR10P", "layers": ["HDR10P"]}) == 2
    assert quality.step_of(ladder, {"height": 2160, "codec": "HEVC", "range": "DV", "layers": ["DV"]}) == 3
    # Non-DV multi-layer track and DV+HLG (no HDR10 base) must not match HYBRID step 1.
    assert (
        quality.step_of(ladder, {"height": 2160, "codec": "HEVC", "range": "HDR10P", "layers": ["HDR10P", "HLG"]}) == 2
    )
    assert quality.step_of(ladder, {"height": 2160, "codec": "HEVC", "range": "DV", "layers": ["DV", "HLG"]}) == 3
    # Codec and range aliases normalize through fits()/step_of().
    assert quality.fits(ladder["steps"][1], {"height": 2160, "codec": "h265", "range": "HDR10+"})
    assert quality.step_of(ladder, {"height": 2160, "codec": "h265", "range": "HDR10+", "layers": ["HDR10+"]}) == 2
    # Sonarr bare "HDR" reports HDR10 range and layers; never downgraded to SDR.
    from downstream.web import web

    hdr_file = web.ladder_track({"resolution": "3840x2160", "videoCodec": "h265", "videoDynamicRangeType": "HDR"})
    assert hdr_file["range"] == "HDR10" and hdr_file["layers"] == ["HDR10"]
    four_k_builtin = next(lad for lad in quality.BUILTIN_LADDERS if lad["name"] == "4K, then 1080p")
    assert quality.step_of(four_k_builtin, hdr_file) == 2
    assert (
        quality.step_of(ladder, {"height": 1080, "codec": "AVC", "range": "SDR", "bitrate": 9000}) is None
    )  # exceeds max_kbps
    assert quality.step_of(ladder, {"height": 1080, "codec": "AVC", "range": "SDR", "bitrate": 7500}) == 4
    assert quality.step_of(ladder, {"height": 720, "codec": "AVC", "range": "SDR"}) is None


def test_climb_blind_step_and_step_label():
    ladder = {
        "name": "Blind-Hybrid",
        "blind": True,
        "steps": [
            {"codec": "AV1", "range": "HDR10", "min": 2160, "max": 0},
            {"codec": "HEVC", "range": "HYBRID", "min": 2160, "max": 0, "max_kbps": 20000},
            {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080},
        ],
    }
    hdr10p = {"height": 2160, "codec": "HEVC", "range": "HDR10P", "bitrate": 15000}
    sdr = {"height": 1080, "codec": "AVC", "range": "SDR", "bitrate": 6000}

    assert quality.climb(ladder, [{"video": [hdr10p, sdr]}], generate_dv=False) == (3, sdr)
    climbed = quality.climb(ladder, [{"video": [hdr10p, sdr]}], generate_dv=True)
    assert climbed == (2, hdr10p)
    layered_hybrid = {"height": 2160, "codec": "HEVC", "range": "DV", "layers": ["DV", "HDR10"]}
    assert quality.climb(ladder, [{"video": [layered_hybrid]}]) == (2, layered_hybrid)

    blind = quality.blind_step(ladder, [{"video": [hdr10p, sdr]}], climbed)
    assert blind == (1, ladder["steps"][0])
    assert quality.step_label(ladder["steps"][1]) == "2160p and up HEVC HYBRID up to 20000 kbps"
    assert (
        quality.track_label({"height": 2160, "codec": "HEVC", "layers": ["DV", "HDR10P"]}) == "2160p HEVC DV + HDR10P"
    )


def test_extract_and_evaluate_season_quality_recompute_across_ladders():
    four_k = {
        "name": "4K",
        "steps": [
            {"codec": "HEVC", "range": "DV", "min": 2160, "max": 0},
            {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080},
        ],
    }
    ten_eighty = {
        "name": "1080p",
        "steps": [{"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080}],
    }
    parts = [
        {
            "video": [
                {"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 16000},
                {"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 8000},
                {"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 8000},
            ],
            "audio": [{"codec_display": "DD+", "channels": "5.1", "atmos": True, "bitrate": 768}],
        }
    ]

    extracted = quality.extract_season_quality(parts, ladder=four_k)
    assert extracted["video"] == "2160p HEVC DV"
    assert extracted["audio"] == "DD+ 5.1 Atmos"
    assert extracted["step"] == 1
    assert len(extracted["tracks"]) == 2

    step_1080, track_1080, label_1080 = quality.evaluate_season_quality(extracted, ladder=ten_eighty)
    assert step_1080 == 1
    assert track_1080 is not None and track_1080["height"] == 1080
    assert label_1080 == "1080p AVC SDR"


def test_canonical_candidate_ranker_and_upgrade_decision_share_1_indexed_steps():
    ladder = {
        "name": "4K-1080p",
        "steps": [
            {"codec": "HEVC", "range": "", "min": 2160, "max": 2160},
            {"codec": "", "range": "", "min": 1080, "max": 1080},
        ],
    }
    priorities = {"ATVP": 0, "STAN": 1}
    candidates = [
        {"service": "ATVP", "ladder_step": 2, "track": {"height": 1080, "range": "DV", "bitrate": 12000}},
        {"service": "STAN", "ladder_step": 1, "track": {"height": 2160, "range": "HDR10", "bitrate": 15000}},
        {"service": "ATVP", "ladder_step": None, "track": None},
    ]
    ranked = quality.rank_candidates(candidates, ladder=ladder, priority_fn=lambda s: priorities.get(s, 99))
    assert [c["service"] for c in ranked] == ["STAN", "ATVP", "ATVP"]
    assert ranked[0]["ladder_step"] == 1
    assert ranked[-1]["track"] is None

    # 1-indexed validation on both candidate_rank_key and should_upgrade_candidate
    with pytest.raises(ValueError):
        quality.candidate_rank_key(ladder_step=0, ladder=ladder, track=None)
    with pytest.raises(ValueError):
        quality.should_upgrade_candidate(current_step=0, candidate_step=1)
    with pytest.raises(ValueError):
        quality.should_upgrade_candidate(current_step=1, candidate_step=0)

    assert quality.should_upgrade_candidate(current_step=2, candidate_step=1) == (True, "quality")
    assert quality.should_upgrade_candidate(current_step=None, candidate_step=2) == (True, "quality")
    assert quality.should_upgrade_candidate(current_step=1, candidate_step=2) == (False, "")
    assert quality.should_upgrade_candidate(current_step=None, candidate_step=None) == (False, "")
    assert quality.should_upgrade_candidate(
        current_step=2,
        candidate_step=2,
        current_priority=1,
        candidate_priority=0,
        allow_service_priority_upgrade=True,
    ) == (True, "service")
    assert quality.should_upgrade_candidate(
        current_step=2,
        candidate_step=2,
        current_priority=1,
        candidate_priority=0,
        allow_service_priority_upgrade=False,
    ) == (False, "")

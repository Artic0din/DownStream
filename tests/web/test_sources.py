"""Tests for multi-service series sources, priority ranking, and web config persistence."""

from __future__ import annotations

import copy
import importlib
import json
from pathlib import Path

import pytest
import yaml
from aiohttp import web as aio_web

from downstream.web import quality, sources
from downstream.web.config_store import ConfigSnapshot


def _reload_web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    import downstream.web.sync as sync_mod
    import downstream.web.web as web_mod

    importlib.reload(sync_mod)
    return importlib.reload(web_mod)


FOUR_K_LADDER = {
    "name": "4K-1080p",
    "steps": [
        {"codec": "HEVC", "range": "", "min": 2160, "max": 2160},
        {"codec": "", "range": "", "min": 1080, "max": 1080},
        {"codec": "", "range": "", "min": 720, "max": 720},
    ],
}

FBI_CONFIG = {
    "settings": {
        "service_priority": ["ATVP", "PMTP", "BINGE", "STAN"],
        "upgrade_by_service_priority": True,
    }
}

FBI_SHOW = {
    "file_name": "FBI",
    "ladder": "4K-1080p",
    "sources": [
        {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
        {"service": "BINGE", "title": "https://binge.com.au/shows/fbi"},
        {"service": "PMTP", "title": "https://www.paramountplus.com/shows/fbi"},
        {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
    ],
}


# ---- Quality-first + service-priority ranking (FBI scenario & no-ladder) ----


def test_fbi_4k_stan_beats_1080p_higher_priority_services():
    candidates = [
        {
            "service": "ATVP",
            "ladder_step": 2,
            "track": {"width": 1920, "height": 1080, "range": "DV", "bitrate": 12000},
        },
        {
            "service": "PMTP",
            "ladder_step": 2,
            "track": {"width": 1920, "height": 1080, "range": "SDR", "bitrate": 9000},
        },
        {
            "service": "BINGE",
            "ladder_step": 2,
            "track": {"width": 1920, "height": 1080, "range": "SDR", "bitrate": 8000},
        },
        {
            "service": "STAN",
            "ladder_step": 1,
            "track": {"width": 3840, "height": 2160, "range": "HDR10", "bitrate": 15000},
        },
    ]
    ranked = sources.rank_candidates(
        candidates,
        ladder=FOUR_K_LADDER,
        show=FBI_SHOW,
        config=FBI_CONFIG,
    )
    assert [c["service"] for c in ranked] == ["STAN", "ATVP", "PMTP", "BINGE"]


def test_fbi_same_1080p_step_orders_by_service_priority_and_falls_back_when_atvp_missing():
    candidates = [
        {
            "service": "STAN",
            "ladder_step": 2,
            "track": {"width": 1920, "height": 1080, "range": "SDR", "bitrate": 14000},
        },
        {
            "service": "BINGE",
            "ladder_step": 2,
            "track": {"width": 1920, "height": 1080, "range": "SDR", "bitrate": 12000},
        },
        {
            "service": "PMTP",
            "ladder_step": 2,
            "track": {"width": 1920, "height": 1080, "range": "SDR", "bitrate": 7000},
        },
        {
            "service": "ATVP",
            "ladder_step": 2,
            "track": {"width": 1920, "height": 1080, "range": "SDR", "bitrate": 6000},
        },
    ]
    ranked = sources.rank_candidates(
        candidates,
        ladder=FOUR_K_LADDER,
        show=FBI_SHOW,
        config=FBI_CONFIG,
    )
    assert [c["service"] for c in ranked] == ["ATVP", "PMTP", "BINGE", "STAN"]

    # ATVP missing (no step and no track): PMTP wins, missing ATVP sorts last.
    with_missing_atvp = [
        {"service": "ATVP", "ladder_step": None, "track": None},
        *candidates[:3],
    ]
    ranked_missing = sources.rank_candidates(
        with_missing_atvp,
        ladder=FOUR_K_LADDER,
        show=FBI_SHOW,
        config=FBI_CONFIG,
    )
    assert [c["service"] for c in ranked_missing] == ["PMTP", "BINGE", "STAN", "ATVP"]


def test_no_ladder_ranks_by_resolution_then_hdr_then_service_priority_then_bitrate():
    assert quality.track_hdr_rank({"layers": ["DV", "HDR10"]}) == 5
    assert quality.track_hdr_rank({"layers": ["dv", "hdr10p"]}) == 5
    assert quality.track_hdr_rank({"layers": ["HDR10P", "HDR10"]}) == 3
    assert quality.track_hdr_rank({"range": "DV"}) == 4
    assert quality.track_hdr_rank({"range": "HLG"}) == 1
    assert quality.track_hdr_rank({"range": "SDR"}) == 0
    assert quality.track_hdr_rank(None) == 0

    candidates = [
        {"service": "ATVP", "ladder_step": None, "track": None},
        {
            "service": "STAN",
            "ladder_step": None,
            "track": {"width": 1920, "height": 1080, "range": "DV", "bitrate": 8000},
        },
        {
            "service": "PMTP",
            "ladder_step": None,
            "track": {"width": 1920, "height": 1080, "range": "SDR", "bitrate": 15000},
        },
        {
            "service": "ATVP",
            "ladder_step": None,
            "track": {"width": 1920, "height": 1080, "range": "SDR", "bitrate": 5000},
        },
        {
            "service": "BINGE",
            "ladder_step": None,
            "track": {"width": 3840, "height": 2160, "range": "SDR", "bitrate": 11000},
        },
        {
            "service": "STAN",
            "ladder_step": None,
            "track": {"width": 1920, "height": 1080, "layers": ["DV", "HDR10P"], "bitrate": 7000},
        },
    ]
    ranked = sources.rank_candidates(
        candidates,
        ladder=None,
        show=FBI_SHOW,
        config=FBI_CONFIG,
    )
    assert [(c["service"], (c["track"] or {}).get("height"), quality.track_hdr_rank(c["track"])) for c in ranked] == [
        ("BINGE", 2160, 0),
        ("STAN", 1080, 5),
        ("STAN", 1080, 4),
        ("ATVP", 1080, 0),
        ("PMTP", 1080, 0),
        ("ATVP", None, 0),
    ]

    # Same resolution, HDR, and service priority: bitrate breaks tie.
    bitrate_tie = [
        {"service": "ATVP", "ladder_step": None, "track": {"height": 1080, "range": "SDR", "bitrate": 4000}},
        {"service": "ATVP", "ladder_step": None, "track": {"height": 1080, "range": "SDR", "bitrate": 9000}},
    ]
    ranked_tie = sources.rank_candidates(
        bitrate_tie,
        ladder=None,
        show=FBI_SHOW,
        config=FBI_CONFIG,
    )
    assert [c["track"]["bitrate"] for c in ranked_tie] == [9000, 4000]


# ---- Priority resolution & fallback order ----


def test_priority_normalization_and_precedence_global_vs_series_vs_fallback_order():
    assert sources.normalize_priority_list([" ATVP ", "PMTP", "", "ATVP", "  ", None, 42]) == ["ATVP", "PMTP"]
    assert sources.normalize_priority_list("ATVP, PMTP  STAN, ATVP") == ["ATVP", "PMTP", "STAN"]
    assert sources.normalize_priority_list({"ATVP": 1}) == []
    assert sources.normalize_priority_list(None) == []

    # An explicit empty list gives equal priority regardless of the global order.
    assert sources.effective_service_priority({"service_priority": ["STAN", "BINGE"]}, FBI_CONFIG) == [
        "STAN",
        "BINGE",
    ]
    assert sources.effective_service_priority({"service_priority": []}, FBI_CONFIG) == []
    assert sources.effective_service_priority({}, FBI_CONFIG) == [
        "ATVP",
        "PMTP",
        "BINGE",
        "STAN",
    ]
    assert sources.effective_service_priority({}, {}) == []

    # priority_rank uses effective list, then fallback_order, then len(eff) + len(fallback_order).
    show = {"service_priority": ["ATVP", "PMTP"]}
    fb = ["BINGE", "STAN"]
    assert sources.priority_rank("ATVP", show, None, fallback_order=fb) == 0
    assert sources.priority_rank("PMTP", show, None, fallback_order=fb) == 1
    assert sources.priority_rank("BINGE", show, None, fallback_order=fb) == 2
    assert sources.priority_rank("STAN", show, None, fallback_order=fb) == 3
    assert sources.priority_rank("NF", show, None, fallback_order=fb) == 4

    # ordered_sources applies global priority, then per-series override, then original order on ties.
    assert [s["service"] for s in sources.ordered_sources(FBI_SHOW, FBI_CONFIG)] == [
        "ATVP",
        "PMTP",
        "BINGE",
        "STAN",
    ]
    per_series = {**FBI_SHOW, "service_priority": ["BINGE"]}
    assert [s["service"] for s in sources.ordered_sources(per_series, FBI_CONFIG)] == [
        "BINGE",
        "STAN",
        "PMTP",
        "ATVP",
    ]
    assert [s["service"] for s in sources.ordered_sources(FBI_SHOW, {})] == [
        "STAN",
        "BINGE",
        "PMTP",
        "ATVP",
    ]


# ---- Legacy & multi-service source normalization ----


def test_legacy_service_title_and_fallback_materialization():
    legacy = {
        "service": "STAN",
        "title": "https://stan/show",
        "file_name": "My Show",
        "ladder": "4K-1080p",
        "options": {"--proxy": "http://proxy:8080"},
        "service_options": {"--stan-only": "1"},
        "season_map": {2: 9},
        "fallback": {
            "service": "BINGE",
            "title": "https://binge/show",
            "service_options": {"--binge-only": "2"},
            "episode_offset": 1,
        },
    }
    materialized = sources.series_sources(legacy)
    assert len(materialized) == 2
    primary, fb = materialized
    assert primary["service"] == "STAN" and primary["title"] == "https://stan/show"
    assert "fallback" not in primary and "sources" not in primary
    assert primary["season_map"] == {2: 9}
    assert primary["service_options"] == {"--stan-only": "1"}

    assert fb["service"] == "BINGE" and fb["title"] == "https://binge/show"
    assert "fallback" not in fb and "sources" not in fb
    assert fb["file_name"] == "My Show" and fb["ladder"] == "4K-1080p"
    assert fb["options"] == {"--proxy": "http://proxy:8080"}
    assert fb["service_options"] == {"--binge-only": "2"}
    assert "season_map" not in fb and fb["episode_offset"] == 1

    # Duplicate fallback or incomplete fallback without title produces only primary.
    dup = {**legacy, "fallback": {"service": "STAN", "title": "https://stan/show"}}
    assert len(sources.series_sources(dup)) == 1
    incomplete = {**legacy, "fallback": {"service": "NF"}}
    assert len(sources.series_sources(incomplete)) == 1


def test_multi_service_sources_inheritance_overrides_dedup_and_frozen_snapshot():
    show = {
        "service": "LEGACY_IGNORED",
        "title": "legacy-url",
        "file_name": "FBI",
        "since": "2026-01-01T00:00:00+00:00",
        "audio_accept": "en",
        "ladder": "4K-1080p",
        "options": {"--proxy": "http://shared:8080", "--workers": 2},
        "service_options": {"--top-only": "should-not-leak"},
        "season_map": {1: 10},
        "season_pages": {1: {"url": "https://legacy/s1"}},
        "fallback_profiles": "legacy_prof",
        "service_priority": ["ATVP", "STAN"],
        "upgrade_by_service_priority": False,
        "sources": [
            {
                "service": "STAN",
                "title": 80001,
                "options": {"--proxy": "http://stan-proxy:8080"},
                "service_options": {"--profile": "au"},
                "season_offset": 1,
                "season_pages": {2: {"url": "https://stan/s2"}},
                "programmes": True,
                "programme_map": {"S01E01": "https://stan/ep1"},
                "fallback_profiles": "backup_au",
            },
            # Duplicate of STAN 80001 (str vs int) must be deduplicated.
            {"service": "STAN", "title": "80001", "ladder": "1080p"},
            # Invalid entry (missing title) skipped.
            {"service": "BINGE", "title": ""},
            {
                "service": "ATVP",
                "title": "https://tv.apple.com/fbi",
                "ladder": "1080p",
            },
        ],
    }
    # Verify frozen ConfigSnapshot.raw (MappingProxyType + tuple) works without pickle/deepcopy errors.
    snap = ConfigSnapshot(_data={"series": {100: show}})
    frozen_show = snap.raw["series"][100]
    materialized = sources.series_sources(frozen_show)
    assert [s["service"] for s in materialized] == ["STAN", "ATVP"]

    stan, atvp = materialized
    assert stan["title"] == "80001"
    assert stan["file_name"] == "FBI" and stan["audio_accept"] == "en"
    assert stan["ladder"] == "4K-1080p"
    assert stan["options"] == {"--proxy": "http://stan-proxy:8080", "--workers": 2}
    assert stan["service_options"] == {"--profile": "au"}
    assert stan["season_offset"] == 1 and "season_map" not in stan
    assert stan["season_pages"] == {2: {"url": "https://stan/s2"}}
    assert stan["programmes"] is True
    assert stan["programme_map"] == {"S01E01": "https://stan/ep1"}
    assert stan["fallback_profiles"] == "backup_au"
    assert "sources" not in stan and "fallback" not in stan

    assert atvp["ladder"] == "1080p"
    assert atvp["options"] == {"--proxy": "http://shared:8080", "--workers": 2}
    assert atvp["service_options"] == {}
    assert "season_map" not in atvp and "season_pages" not in atvp and "fallback_profiles" not in atvp


# ---- Upgrade decision logic ----


def test_should_upgrade_candidate_quality_and_service_priority_rules():
    # Quality upgrade beats service priority even when service-priority upgrades are off.
    off_cfg = {"settings": {"service_priority": ["ATVP", "STAN"], "upgrade_by_service_priority": False}}
    assert sources.should_upgrade_candidate(
        current_step=2,
        current_service="ATVP",
        candidate_step=1,
        candidate_service="STAN",
        show=None,
        config=off_cfg,
    ) == (True, "quality")

    # Existing file outside the ladder (None) upgrades to any matched step.
    assert sources.should_upgrade_candidate(
        current_step=None,
        current_service="ATVP",
        candidate_step=3,
        candidate_service="STAN",
        show=None,
        config=off_cfg,
    ) == (True, "quality")

    # Unmatched candidate (None) never triggers an upgrade.
    assert sources.should_upgrade_candidate(
        current_step=None,
        current_service="STAN",
        candidate_step=None,
        candidate_service="ATVP",
        show=FBI_SHOW,
        config=FBI_CONFIG,
    ) == (False, "")

    # Never downgrade quality for a higher-priority service.
    assert sources.should_upgrade_candidate(
        current_step=1,
        current_service="STAN",
        candidate_step=2,
        candidate_service="ATVP",
        show=FBI_SHOW,
        config=FBI_CONFIG,
    ) == (False, "")

    # Same step upgrades to higher-priority service when enabled (default global True).
    assert sources.should_upgrade_candidate(
        current_step=2,
        current_service="STAN",
        candidate_step=2,
        candidate_service="ATVP",
        show=FBI_SHOW,
        config=FBI_CONFIG,
    ) == (True, "service")

    # Same step with lower-priority or equal-priority service does not upgrade.
    assert sources.should_upgrade_candidate(
        current_step=2,
        current_service="ATVP",
        candidate_step=2,
        candidate_service="PMTP",
        show=FBI_SHOW,
        config=FBI_CONFIG,
    ) == (False, "")
    assert sources.should_upgrade_candidate(
        current_step=2,
        current_service="ATVP",
        candidate_step=2,
        candidate_service="ATVP",
        show=FBI_SHOW,
        config=FBI_CONFIG,
    ) == (False, "")

    # Unknown / empty current_service never triggers a same-step service upgrade.
    for unknown_svc in (None, "", "   "):
        assert sources.should_upgrade_candidate(
            current_step=2,
            current_service=unknown_svc,
            candidate_step=2,
            candidate_service="ATVP",
            show=FBI_SHOW,
            config=FBI_CONFIG,
        ) == (False, "")

    # Global toggle off disables same-step service upgrade; per-series True re-enables it.
    assert sources.should_upgrade_candidate(
        current_step=2,
        current_service="STAN",
        candidate_step=2,
        candidate_service="ATVP",
        show={},
        config=off_cfg,
    ) == (False, "")
    assert sources.should_upgrade_candidate(
        current_step=2,
        current_service="STAN",
        candidate_step=2,
        candidate_service="ATVP",
        show={"upgrade_by_service_priority": True},
        config=off_cfg,
    ) == (True, "service")

    # Per-series False overrides global True.
    assert sources.should_upgrade_candidate(
        current_step=2,
        current_service="STAN",
        candidate_step=2,
        candidate_service="ATVP",
        show={"upgrade_by_service_priority": False},
        config=FBI_CONFIG,
    ) == (False, "")

    # Zero and negative (non-1-indexed) steps rejected.
    for bad_step in (0, -1):
        with pytest.raises(ValueError):
            sources.should_upgrade_candidate(
                current_step=bad_step,
                current_service="STAN",
                candidate_step=1,
                candidate_service="ATVP",
                show=None,
                config=FBI_CONFIG,
            )


# ---- Web config validation, masking, services_in_use, backup/restore & legacy round-trip ----


def test_check_settings_service_priority_and_upgrade_toggle(tmp_path, monkeypatch):
    web = _reload_web(tmp_path, monkeypatch)

    defaults = web.check_settings({}, {})
    assert defaults["service_priority"] == []
    assert defaults["upgrade_by_service_priority"] is True

    saved = web.check_settings(
        {"service_priority": [" ATVP ", "PMTP", "ATVP", "BINGE"], "upgrade_by_service_priority": False},
        {},
    )
    assert saved["service_priority"] == ["ATVP", "PMTP", "BINGE"]
    assert saved["upgrade_by_service_priority"] is False

    # Omitting keys preserves saved settings; explicit empty list clears service_priority.
    preserved = web.check_settings({}, saved)
    assert preserved["service_priority"] == ["ATVP", "PMTP", "BINGE"]
    assert preserved["upgrade_by_service_priority"] is False

    cleared = web.check_settings({"service_priority": [], "upgrade_by_service_priority": True}, saved)
    assert cleared["service_priority"] == []
    assert cleared["upgrade_by_service_priority"] is True

    # Invalid entries raise 400.
    for bad_prio in ("ATVP", ["BAD TAG"], [""], ["A" * 33], [123], [None]):
        with pytest.raises(aio_web.HTTPBadRequest):
            web.check_settings({"service_priority": bad_prio}, {})
    for bad_bool in ("false", 0, 1, []):
        with pytest.raises(aio_web.HTTPBadRequest):
            web.check_settings({"upgrade_by_service_priority": bad_bool}, {})


def test_checked_config_sources_validation_primary_sync_and_legacy_roundtrip(tmp_path, monkeypatch):
    web = _reload_web(tmp_path, monkeypatch)
    previous = web.read_config()
    known = {"STAN": [], "ATVP": [], "PMTP": [], "BINGE": []}

    # 1. Legacy single-service series save adds NO sources/priority keys (lossless round-trip).
    legacy_body = {
        "settings": {},
        "series": {
            7001: {
                "service": "STAN",
                "title": "https://stan/legacy",
                "options": {},
                "service_options": {},
                "since": "2026-01-01T00:00:00+00:00",
            }
        },
    }
    legacy_out = web.checked_config(legacy_body, previous, known)
    assert set(legacy_out["series"][7001]) == {"service", "title", "options", "service_options", "since"}
    assert "sources" not in legacy_out["series"][7001]
    assert "service_priority" not in legacy_out["series"][7001]
    assert "upgrade_by_service_priority" not in legacy_out["series"][7001]

    # 2. Multi-service sources: validates all source fields, deduplicates, syncs top-level primary to effective priority.
    multi_body = {
        "settings": {"service_priority": ["ATVP", "PMTP", "BINGE", "STAN"]},
        "quality_ladders": [FOUR_K_LADDER],
        "series": {
            7002: {
                # Omitted top-level service/title: filled from highest-priority source (ATVP).
                "since": "2026-01-01T00:00:00+00:00",
                "sources": [
                    {
                        "service": "STAN",
                        "title": "https://stan/fbi",
                        "options": {"--workers": 2},
                        "service_options": {"--region": "au"},
                        "season_offset": 1,
                        "season_pages": {1: {"url": "https://stan/fbi-s1"}},
                        "programmes": True,
                        "programme_map": {"S1E2": "https://stan/ep2"},
                        "fallback_profiles": "alt1, alt1",
                        "ladder": "4K-1080p",
                    },
                    {"service": "STAN", "title": "https://stan/fbi"},  # duplicate removed
                    {"service": "ATVP", "title": "https://tv.apple.com/fbi"},
                ],
                "upgrade_by_service_priority": False,
            },
            7003: {
                # Out-of-sync top-level service/title updated to per-series priority winner (PMTP).
                "service": "BINGE",
                "title": "https://binge/stale",
                "since": "2026-01-01T00:00:00+00:00",
                "service_priority": ["PMTP", "STAN", "PMTP"],
                "sources": [
                    {"service": "STAN", "title": "https://stan/show"},
                    {"service": "PMTP", "title": "https://pmtp/show"},
                ],
            },
            7004: {
                # No priority order anywhere: top-level primary comes from sources[0].
                "since": "2026-01-01T00:00:00+00:00",
                "service_priority": [],
                "sources": [
                    {"service": "BINGE", "title": "https://binge/first"},
                    {"service": "STAN", "title": "https://stan/second"},
                ],
            },
        },
    }
    monkeypatch.setattr(web, "known_order", lambda tvdb, settings: "aired")
    out = web.checked_config(multi_body, previous, known)
    s7002 = out["series"][7002]
    assert s7002["service"] == "ATVP"
    assert s7002["title"] == "https://tv.apple.com/fbi"
    assert len(s7002["sources"]) == 2
    assert s7002["sources"][0] == {
        "service": "STAN",
        "title": "https://stan/fbi",
        "options": {"--workers": 2},
        "service_options": {"--region": "au"},
        "season_offset": 1,
        "season_pages": {1: {"url": "https://stan/fbi-s1"}},
        "programmes": True,
        "programme_map": {"S01E02": "https://stan/ep2"},
        "fallback_profiles": "alt1",
        "ladder": "4K-1080p",
    }
    assert s7002["sonarr_order"] == "aired"
    assert s7002["upgrade_by_service_priority"] is False
    assert "service_priority" not in s7002

    s7003 = out["series"][7003]
    assert s7003["service"] == "PMTP"
    assert s7003["title"] == "https://pmtp/show"
    assert s7003["service_priority"] == ["PMTP", "STAN"]
    assert "upgrade_by_service_priority" not in s7003

    # With empty global priority, 7004 picks sources[0] (BINGE).
    no_prio_body = {
        "settings": {"service_priority": []},
        "series": {7004: multi_body["series"][7004]},
    }
    s7004 = web.checked_config(no_prio_body, previous, known)["series"][7004]
    assert s7004["service"] == "BINGE" and s7004["title"] == "https://binge/first"
    assert s7004["service_priority"] == []

    # 3. Invalid sources / per-series priority / toggle rejected with 400.
    bad_series_cases = [
        {"sources": "not-a-list"},
        {"sources": [{"service": "UNKNOWN", "title": "https://x/1"}]},
        {"sources": [{"service": "STAN", "title": ""}]},
        {"sources": [{"service": "STAN", "title": "-flag-like"}]},
        {"sources": [{"service": "STAN", "title": "https://stan/1", "ladder": "no-such-ladder"}]},
        {"sources": [{"service": "STAN", "title": "https://stan/1", "fallback_profiles": "bad profile!"}]},
        {"service": "STAN", "title": "https://stan/1", "service_priority": ["bad tag!"]},
        {"service": "STAN", "title": "https://stan/1", "upgrade_by_service_priority": "yes"},
    ]
    for bad_show in bad_series_cases:
        with pytest.raises(aio_web.HTTPBadRequest):
            web.checked_config({"settings": {}, "series": {9999: bad_show}}, previous, known)


def test_public_config_real_series_services_in_use_and_backup_roundtrip(tmp_path, monkeypatch):
    web = _reload_web(tmp_path, monkeypatch)
    stan_proxy = "http://alice:stanSecret99@stan-proxy.example:8080"
    atvp_svc_proxy = "socks5://bob:atvpSecret88@atvp-proxy.example:1080"

    # Write a config.yaml with a comment to also verify comment-preserving YAML round-trip.
    cfg_path = web.sonarr_sync.CONFIG_FILE
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text("# keep this comment\nsettings:\n  country: AU\n", encoding="utf8")

    seeded = {
        **web.read_config(),
        "settings": {
            **web.read_config()["settings"],
            "service_priority": ["ATVP", "PMTP", "ON", "STAN"],
            "upgrade_by_service_priority": False,
        },
        "series": {
            1: {
                "service": "ATVP",
                "title": "https://tv.apple.com/fbi",
                "options": {},
                "service_options": {},
                "service_priority": ["ATVP", "STAN"],
                "upgrade_by_service_priority": True,
                "sources": [
                    {
                        "service": "STAN",
                        "title": "https://stan/fbi",
                        "options": {"--proxy": stan_proxy},
                        "season_pages": {1: {"url": "https://pmtp/s1", "service": "PMTP"}},
                    },
                    {
                        "service": "ATVP",
                        "title": "https://tv.apple.com/fbi",
                        "service_options": {"--proxy": atvp_svc_proxy},
                    },
                ],
            },
            2: {
                "service": "BINGE",
                "title": "https://binge/legacy",
                "options": {},
                "service_options": {},
            },
        },
    }
    web.write_config(seeded)

    # Comment preserved and YAML-1.1-risky tag "ON" still loads back as str, not bool.
    assert "# keep this comment" in cfg_path.read_text(encoding="utf8")
    reloaded = web.read_config()
    assert reloaded["settings"]["service_priority"] == ["ATVP", "PMTP", "ON", "STAN"]
    assert reloaded["settings"]["upgrade_by_service_priority"] is False

    # services_in_use includes services from sources and their season_pages.
    assert web.services_in_use() == ["ATVP", "BINGE", "PMTP", "STAN"]

    # public_config masks options and service_options in sources, without injecting sources onto legacy series.
    shown = web.public_config(reloaded)
    shown_text = json.dumps(shown)
    assert "stanSecret99" not in shown_text
    assert "atvpSecret88" not in shown_text
    assert shown["series"][1]["sources"][0]["options"]["--proxy"] == f"http://{web.MASK}@stan-proxy.example:8080"
    assert (
        shown["series"][1]["sources"][1]["service_options"]["--proxy"] == f"socks5://{web.MASK}@atvp-proxy.example:1080"
    )
    assert "sources" not in shown["series"][2]

    # real_config restores masked secrets even when sources are reordered.
    back = copy.deepcopy(shown)
    back["series"][1]["sources"] = list(reversed(back["series"][1]["sources"]))
    web.real_config(back, reloaded)
    assert back["series"][1]["sources"][0]["service_options"]["--proxy"] == atvp_svc_proxy
    assert back["series"][1]["sources"][1]["options"]["--proxy"] == stan_proxy

    # Tampering with a masked proxy host in sources is rejected with 400.
    tampered = copy.deepcopy(shown)
    tampered["series"][1]["sources"][0]["options"]["--proxy"] = f"http://{web.MASK}@evil-proxy.example:8080"
    with pytest.raises(aio_web.HTTPBadRequest):
        web.real_config(tampered, reloaded)

    # Backup redacts secrets inside sources; restore validates and preserves local secrets.
    exported = web.backup_text(reloaded)
    assert "stanSecret99" not in exported and "atvpSecret88" not in exported
    parsed_backup = web.backup_data(exported)
    assert parsed_backup["settings"]["service_priority"] == ["ATVP", "PMTP", "ON", "STAN"]
    assert parsed_backup["settings"]["upgrade_by_service_priority"] is False
    merged = web._merge_preserved_secrets(parsed_backup, reloaded)
    assert merged["series"][1]["sources"][0]["options"]["--proxy"] == stan_proxy
    assert merged["series"][1]["sources"][1]["service_options"]["--proxy"] == atvp_svc_proxy

    # Corrupt backup with invalid service_priority is rejected by backup_data.
    bad_backup = yaml.safe_load(exported)
    bad_backup["settings"]["service_priority"] = ["INVALID TAG!"]
    with pytest.raises(aio_web.HTTPBadRequest):
        web.backup_data(yaml.safe_dump(bad_backup))


def test_materialize_single_source_preserves_entry_settings_even_with_top_level_service():
    raw = {
        "service": "STAN",
        "title": "https://www.stan.com.au/watch/show",
        "file_name": "My Show",
        "options": {"--proxy": "http://base:8080"},
        "sources": [
            {
                "service": "STAN",
                "title": "https://www.stan.com.au/watch/show",
                "options": {"--quality": "720"},
                "service_options": {"--audio-track": "en"},
                "season_map": {2: 1},
                "season_pages": {3: {"url": "https://www.stan.com.au/watch/show-s3"}},
                "ladder": "1080p",
            }
        ],
    }
    mat = sources.materialize_single_source(raw)
    assert mat["service"] == "STAN"
    assert mat["options"] == {"--proxy": "http://base:8080", "--quality": "720"}
    assert mat["service_options"] == {"--audio-track": "en"}
    assert mat["season_map"] == {2: 1}
    assert mat["season_pages"] == {3: {"url": "https://www.stan.com.au/watch/show-s3"}}
    assert mat["ladder"] == "1080p"
    assert "sources" not in mat

    # Multi-source shows are returned unmodified as a dict copy.
    multi = {
        "sources": [
            {"service": "STAN", "title": "https://www.stan.com.au/watch/a"},
            {"service": "ATVP", "title": "https://tv.apple.com/show/a"},
        ]
    }
    assert sources.materialize_single_source(multi) == multi


def test_source_key_and_lookup_disambiguate_same_service_urls_with_bare_fallback():
    unique_items = [
        {"service": "STAN", "title": "https://stan/a"},
        {"service": "ATVP", "title": "https://atvp/a"},
    ]
    unique_tags = sources.unique_service_tags(unique_items)
    assert unique_tags == frozenset({"STAN", "ATVP"})
    assert sources.source_key("STAN", "https://stan/a", unique_services=unique_tags) == "STAN"

    dup_items = [
        {"service": "STAN", "title": "https://stan/s1"},
        {"service": "STAN", "title": "https://stan/s2"},
        {"service": "ATVP", "title": "https://atvp/a"},
    ]
    dup_tags = sources.unique_service_tags(dup_items)
    assert dup_tags == frozenset({"ATVP"})
    k1 = sources.source_key("STAN", "https://stan/s1", unique_services=dup_tags)
    k2 = sources.source_key("STAN", "https://stan/s2", unique_services=dup_tags)
    assert k1 != k2
    assert k1 == "STAN:https://stan/s1"
    assert k2 == "STAN:https://stan/s2"

    cache = {
        k1: {"service": "STAN", "title": "https://stan/s1", "count": 10},
        k2: {"service": "STAN", "title": "https://stan/s2", "count": 8},
        "ATVP": {"service": "ATVP", "title": "https://atvp/a", "count": 12},
    }
    assert sources.lookup_source_entry(cache, "STAN", "https://stan/s1", unique_services=dup_tags)["count"] == 10
    assert sources.lookup_source_entry(cache, "STAN", "https://stan/s2", unique_services=dup_tags)["count"] == 8
    assert sources.lookup_source_entry(cache, "ATVP", "https://atvp/a", unique_services=dup_tags)["count"] == 12

    # Legacy cache keyed by bare service does not cross-contaminate a different title on the same service.
    legacy = {"STAN": {"title": "https://stan/s2", "count": 8}}
    assert sources.lookup_source_entry(legacy, "STAN", "https://stan/s2", unique_services=dup_tags)["count"] == 8
    assert sources.lookup_source_entry(legacy, "STAN", "https://stan/s1", unique_services=dup_tags) is None
    assert (
        sources.lookup_source_entry(legacy, "STAN", "https://stan/any", unique_services=frozenset({"STAN"}))["count"]
        == 8
    )


def test_series_sources_preserves_proxy_override_layers(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    import downstream.web.sync as sync_mod

    sync_mod = importlib.reload(sync_mod)
    monkeypatch.setattr(sync_mod, "no_cdm", lambda *a, **k: "")
    monkeypatch.setattr(sync_mod, "service_entry", lambda *a, **k: {})
    stub_engine = SimpleNamespace(system=SimpleNamespace(config=lambda: SimpleNamespace(dl={})))

    show = {
        "file_name": "FBI",
        "options": {
            "--no-proxy": True,
            "--no-proxy-download": True,
            "--workers": 2,
        },
        "sources": [
            {
                "service": "STAN",
                "title": "https://www.stan.com.au/watch/fbi",
                "options": {
                    "--proxy": "http://stan-proxy:8080",
                    "--proxy-download": "http://stan-dl:8080",
                },
            },
            {
                "service": "ATVP",
                "title": "https://tv.apple.com/show/fbi",
                "options": {"--no-proxy": True},
            },
        ],
    }
    mat = {s["service"]: s for s in sources.series_sources(show)}
    stan = mat["STAN"]
    assert stan["options"] == {
        "--workers": 2,
        "--proxy": "http://stan-proxy:8080",
        "--proxy-download": "http://stan-dl:8080",
    }

    config = {"defaults": {"--proxy": "http://default:8080"}}
    dl_opts, _ = sync_mod.stacked(stan, config)
    assert dl_opts["--proxy"] == "http://stan-proxy:8080"
    assert dl_opts["--proxy-download"] == "http://stan-dl:8080"
    assert "--no-proxy" not in dl_opts
    assert "--no-proxy-download" not in dl_opts

    req = sync_mod.download_request(stan, config, "S01E01", tmp_path, engine=stub_engine)
    assert req["proxy"] == "http://stan-proxy:8080"
    assert req["proxy_download"] == "http://stan-dl:8080"
    assert "no_proxy" not in req
    assert "no_proxy_download" not in req

    # Reverse direction: shared --proxy overridden by source --no-proxy.
    reverse_show = {
        "file_name": "FBI",
        "options": {"--proxy": "http://shared:8080"},
        "sources": [
            {
                "service": "ATVP",
                "title": "https://tv.apple.com/show/fbi",
                "options": {"--no-proxy": True},
            },
        ],
    }
    atvp = sources.series_sources(reverse_show)[0]
    assert atvp["options"] == {"--no-proxy": True}
    rev_dl, _ = sync_mod.stacked(atvp, config)
    assert rev_dl["--no-proxy"] is True
    assert "--proxy" not in rev_dl
    rev_req = sync_mod.download_request(atvp, config, "S01E01", tmp_path, engine=stub_engine)
    assert rev_req["no_proxy"] is True
    assert "proxy" not in rev_req

    # Single configured layer with both opposite flags preserves the original layer for later with_options overrides.
    single_layer_show = {
        "file_name": "FBI",
        "sources": [
            {
                "service": "STAN",
                "title": "https://www.stan.com.au/watch/fbi",
                "options": {
                    "--proxy": "http://stan-proxy:8080",
                    "--no-proxy": True,
                    "--proxy-download": "http://stan-dl:8080",
                    "--no-proxy-download": True,
                },
            },
        ],
    }
    single_stan = sources.series_sources(single_layer_show)[0]
    assert single_stan["options"] == {"--no-proxy": True, "--no-proxy-download": True}
    re_enabled = sync_mod.with_options(
        single_stan,
        {"options": {"--no-proxy": False, "--no-proxy-download": False}},
    )
    re_dl, _ = sync_mod.stacked(re_enabled, config)
    assert re_dl["--proxy"] == "http://stan-proxy:8080"
    assert re_dl["--proxy-download"] == "http://stan-dl:8080"
    assert not re_dl.get("--no-proxy")
    assert not re_dl.get("--no-proxy-download")

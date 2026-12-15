"""Tests for multi-service availability probing, winner calculation, and /api/series/{tvdb}/availability."""

from __future__ import annotations

import importlib
import json
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.engine import FakeEngine
from downstream.downloader.core.engine.types import EnginePaths
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.web import availability
from downstream.web.coordinator import JobCoordinator
from downstream.web.sync import climb, eq_height, track_label

FOUR_K_LADDER: dict[str, Any] = {
    "name": "4K-1080p",
    "steps": [
        {"codec": "HEVC", "range": "DV", "min": 2160, "max": 2160},
        {"codec": "HEVC", "range": "HDR10", "min": 2160, "max": 2160},
        {"codec": "", "range": "", "min": 1080, "max": 1080},
        {"codec": "", "range": "", "min": 720, "max": 720},
    ],
}

TEN_EIGHTY_LADDER: dict[str, Any] = {
    "name": "1080p",
    "steps": [
        {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080},
        {"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080},
        {"codec": "", "range": "SDR", "min": 720, "max": 720},
    ],
}

FBI_CONFIG: dict[str, Any] = {
    "settings": {
        "service_priority": ["ATVP", "PMTP", "BINGE", "STAN"],
        "upgrade_by_service_priority": True,
        "quality_ladder": "4K-1080p",
        "country": "AU",
    },
    "quality_ladders": [FOUR_K_LADDER, TEN_EIGHTY_LADDER],
}


def _reload_web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    import downstream.web.sync as sync_mod
    import downstream.web.web as web_mod

    importlib.reload(sync_mod)
    return importlib.reload(web_mod)


def _simple_title_key(title: str) -> str:
    import re
    import unicodedata

    cleaned = re.sub(r"\s*\(\d{4}\)\s*$", "", unicodedata.normalize("NFKD", title or ""))
    return re.sub(r"[^a-z0-9]+", "", cleaned.casefold().replace("&", "and"))


def _episode_list(season_counts: dict[int, int]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for season, count in sorted(season_counts.items()):
        for number in range(1, count + 1):
            items.append({"type": "episode", "season": season, "number": number, "name": f"Ep {number}"})
    return items


def _parts(
    video: list[dict[str, Any]],
    audio: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    return [
        {
            "video": video,
            "audio": audio
            if audio is not None
            else [{"codec": "EC3", "codec_display": "DD+", "channels": "5.1", "atmos": False, "bitrate": 384}],
        }
    ]


# ---- configured_services ----


def test_configured_services_filters_auth_cookies_geofence_search_and_orders_by_priority():
    all_services = [
        {"tag": "STAN", "name": "Stan", "has_search": True, "auth_methods": ["cookies"], "geofence": ["AU"]},
        {"tag": "ATVP", "name": "Apple TV+", "has_search": True, "auth_methods": ["cookies"], "geofence": []},
        {"tag": "PMTP", "name": "Paramount+", "has_search": True, "auth_methods": ["cookies"], "geofence": []},
        {"tag": "BINGE", "name": "Binge", "has_search": True, "auth_methods": ["cookies"], "geofence": ["AU"]},
        {"tag": "NF", "name": "Netflix", "has_search": True, "auth_methods": ["cookies"], "geofence": []},
        {"tag": "DSNP", "name": "Disney+", "has_search": True, "auth_methods": ["cookies"], "geofence": []},
        {"tag": "IVIEW", "name": "ABC iview", "has_search": True, "auth_methods": [], "geofence": ["AU"]},
        {"tag": "BBC", "name": "BBC iPlayer", "has_search": True, "auth_methods": [], "geofence": ["GB"]},
        {"tag": "FREE", "name": "Open TV", "has_search": True, "auth_methods": [], "geofence": []},
        {"tag": "NOSEARCH", "name": "No Search", "has_search": False, "auth_methods": ["cookies"], "geofence": []},
        {
            "tag": "ATTACHED_NOSEARCH",
            "name": "Attached No Search",
            "has_search": False,
            "auth_methods": ["cookies"],
            "geofence": [],
        },
        {"tag": "STALE_UNATTACHED", "name": "Stale", "has_search": True, "auth_methods": ["cookies"], "geofence": []},
        {"tag": "STALE_ATTACHED", "name": "Stale Attached", "has_search": True, "auth_methods": ["cookies"]},
        {"tag": "EXPIRED_ONLY", "name": "Expired", "has_search": True, "auth_methods": ["cookies"]},
        {"tag": "UNREADABLE_ONLY", "name": "Unreadable", "has_search": True, "auth_methods": ["cookies"]},
    ]
    config = {
        "settings": {"service_priority": ["ATVP", "PMTP", "BINGE", "STAN"]},
        "service_defaults": {"DSNP": {"options": {"--workers": 2}}},
    }
    cookie_files = {
        "ATVP": [{"profile": "default", "expired": False, "unreadable": False}],
        "EXPIRED_ONLY": [{"profile": "default", "expired": True, "unreadable": False}],
        "UNREADABLE_ONLY": [{"profile": "default", "expired": False, "unreadable": True}],
        "NOSEARCH": [{"profile": "default", "expired": False, "unreadable": False}],
        "STALE_UNATTACHED": [{"profile": "default", "expired": False, "unreadable": False}],
    }
    auth_status = {
        "PMTP": {"state": "validated", "needs_user_action": False},
        "STALE_UNATTACHED": {"state": "needs_user_action", "needs_user_action": True},
        "STALE_ATTACHED": {"state": "needs_user_action", "needs_user_action": True},
    }

    selected = availability.configured_services(
        all_services,
        config=config,
        cookie_files=cookie_files,
        auth_status=auth_status,
        used_services=["BINGE"],
        country="au",
        extra_services=["STAN", "ATTACHED_NOSEARCH", "STALE_ATTACHED"],
    )

    tags = [s["tag"] for s in selected]
    # Priority-ordered services come first, followed by remaining eligible services sorted by display name.
    assert tags == [
        "ATVP",
        "PMTP",
        "BINGE",
        "STAN",
        "IVIEW",
        "ATTACHED_NOSEARCH",
        "DSNP",
        "FREE",
        "STALE_ATTACHED",
    ]
    # Excluded: NF (no auth/cookies/defaults/use), BBC (geofence GB != AU), NOSEARCH (has_search=False & unattached),
    # STALE_UNATTACHED (needs_user_action & unattached), EXPIRED_ONLY & UNREADABLE_ONLY (no usable cookie).
    for excluded in ("NF", "BBC", "NOSEARCH", "STALE_UNATTACHED", "EXPIRED_ONLY", "UNREADABLE_ONLY"):
        assert excluded not in tags

    by_tag = {s["tag"]: s for s in selected}
    assert by_tag["STALE_ATTACHED"].get("_needs_auth") is True
    assert not by_tag["STAN"].get("_needs_auth")
    assert not by_tag["ATVP"].get("_needs_auth")


# ---- match_search_results ----


def test_match_search_results_strict_title_spinoffs_year_qualifiers_and_entitlement():
    # Spinoffs must never auto-match "FBI".
    spinoffs_only = [
        {"id": "mw", "title": "FBI: Most Wanted", "url": "https://example/mw", "label": "2020"},
        {"id": "intl", "title": "FBI: International", "url": "https://example/intl", "label": "2021"},
    ]
    match, candidates = availability.match_search_results(spinoffs_only, "FBI", 2018, title_key_fn=_simple_title_key)
    assert match is None
    assert [c["id"] for c in candidates] == ["mw", "intl"]
    assert set(candidates[0]) == {"id", "title", "url", "label", "entitlement", "channel"}

    # Exact title match ignores spinoffs and breaks ties by exact year, then +/-1 year, then Purchase/Available.
    multi_year = [
        {"id": "old", "title": "FBI", "url": "https://example/fbi-1965", "label": "1965"},
        {"id": "near", "title": "FBI", "url": "https://example/fbi-2019", "label": "2019"},
        {"id": "exact_plain", "title": "FBI", "url": "https://example/fbi-2018-plain", "label": "2018"},
        {
            "id": "exact_avail",
            "title": "FBI",
            "url": "https://example/fbi-2018-avail",
            "label": "2018",
            "entitlement": "Available",
        },
        {
            "id": "exact_purchase",
            "title": "FBI",
            "url": "https://tv.apple.com/show/fbi",
            "label": "2018 · Purchase",
            "entitlement": "Episodes available",
        },
        {"id": "extra_6", "title": "FBI: Most Wanted", "url": "https://example/mw"},
    ]
    best, top = availability.match_search_results(multi_year, "FBI", 2018, title_key_fn=_simple_title_key)
    assert best is not None
    assert best["id"] == "exact_purchase"
    assert len(top) == 5

    # +/- 1 year fallback beats distant year when exact year is missing.
    near_match, _ = availability.match_search_results(multi_year[:2], "FBI", 2018, title_key_fn=_simple_title_key)
    assert near_match is not None
    assert near_match["id"] == "near"

    # Country and year qualifiers: "Paramedics (AU)" matches "Paramedics", while "(US)" rejects "(UK)".
    au_match, _ = availability.match_search_results(
        [{"id": "p1", "title": "Paramedics", "url": "https://example/paramedics"}],
        "Paramedics (AU)",
        title_key_fn=_simple_title_key,
    )
    assert au_match is not None and au_match["id"] == "p1"

    uk_only = [{"id": "uk", "title": "The Office (UK)", "url": "https://example/office-uk"}]
    assert availability.match_search_results(uk_only, "The Office (US)", title_key_fn=_simple_title_key)[0] is None

    # Audio-description / Auslan editions are skipped as auto-matches.
    ad_and_real = [
        {"id": "ad", "title": "FBI", "url": "https://binge.com.au/shows/audio-description-fbi"},
        {"id": "real", "title": "FBI", "url": "https://binge.com.au/shows/fbi"},
    ]
    picked, _ = availability.match_search_results(ad_and_real, "FBI", 2018, title_key_fn=_simple_title_key)
    assert picked is not None and picked["id"] == "real"


# ---- probe_series_availability (parallel + error isolation + qualifier retry) ----


def test_probe_series_availability_parallel_error_isolation_and_qualifier_retry():
    barrier = threading.Barrier(2, timeout=3.0)
    ctx_seen: list[str] = []
    search_queries: list[tuple[str, str]] = []

    services = [
        {"tag": "STAN", "name": "Stan", "has_search": True},
        {"tag": "ATVP", "name": "Apple TV+", "has_search": True},
        {"tag": "PMTP", "name": "Paramount+", "has_search": True},
        {"tag": "BINGE", "name": "Binge", "has_search": True},
        {"tag": "PREAUTH", "name": "PreAuth", "has_search": True, "_needs_auth": True},
        {"tag": "EMPTYSVC", "name": "Empty", "has_search": True},
    ]
    show = {
        "sources": [
            {"service": "STAN", "title": "https://stan.com.au/watch/paramedics"},
            {"service": "PREAUTH", "title": "https://preauth.example/paramedics"},
        ]
    }

    def run_in_context(fn):
        ctx_seen.append(threading.current_thread().name)
        return fn()

    def search_fn(tag: str, query: str) -> list[dict[str, Any]]:
        search_queries.append((tag, query))
        if tag == "ATVP":
            if "(AU)" in query:
                barrier.wait()  # proves ATVP and STAN execute concurrently
                return []
            return [
                {
                    "id": "umc.cmc.paramedics",
                    "title": "Paramedics",
                    "url": "https://tv.apple.com/show/paramedics",
                    "label": "2018 · Purchase",
                    "entitlement": "Episodes available",
                }
            ]
        if tag == "PMTP":
            raise EngineError(APIErrorCode.AUTH_FAILED, "Session rejected: cookies expired")
        if tag == "BINGE":
            raise RuntimeError("Upstream 502 from https://alice:secretPass@api.binge.example/search " + "x" * 250)
        if tag == "EMPTYSVC":
            return [{"id": "e1", "title": "Paramedics", "url": "https://empty.example/paramedics"}]
        raise AssertionError(f"Unexpected search call for {tag}")

    def list_titles_fn(probe_show: dict[str, Any]) -> list[dict[str, Any]]:
        svc = probe_show["service"]
        if svc == "STAN":
            barrier.wait()  # proves STAN (attached, no search) runs concurrently with ATVP
            return _episode_list({1: 8, 2: 10})
        if svc == "ATVP":
            return _episode_list({1: 8})
        if svc == "EMPTYSVC":
            return []
        raise AssertionError(f"Unexpected list_titles for {svc}")

    def list_tracks_fn(probe_show: dict[str, Any], rep_key: str) -> list[dict[str, Any]]:
        svc = probe_show["service"]
        if svc == "STAN" and rep_key == "S01E08":
            return _parts(
                [
                    {"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 16000},
                    {"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 8000},
                ],
                [{"codec": "EC3", "codec_display": "DD+", "channels": "5.1", "atmos": True, "bitrate": 768}],
            )
        if svc == "STAN" and rep_key == "S02E10":
            raise RuntimeError("Season 2 manifest temporarily unavailable")
        if svc == "ATVP" and rep_key == "S01E08":
            return _parts([{"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 9000}])
        return []

    result = availability.probe_series_availability(
        services,
        {"tvdbId": 999, "title": "Paramedics (AU)", "year": 2018},
        show=show,
        config=FBI_CONFIG,
        ladder=FOUR_K_LADDER,
        search_fn=search_fn,
        list_titles_fn=list_titles_fn,
        list_tracks_fn=list_tracks_fn,
        title_key_fn=_simple_title_key,
        eq_height_fn=eq_height,
        climb_fn=climb,
        track_label_fn=track_label,
        max_workers=4,
        run_in_context=run_in_context,
    )

    assert len(ctx_seen) == len(services)
    # Attached STAN and _needs_auth PREAUTH skipped search completely; ATVP retried after stripping "(AU)".
    assert all(tag not in ("STAN", "PREAUTH") for tag, _ in search_queries)
    assert ("ATVP", "Paramedics (AU)") in search_queries
    assert ("ATVP", "Paramedics") in search_queries

    # Ordering: found (by priority: ATVP before STAN), then needs_auth (PMTP before PREAUTH), empty, error.
    assert [(row["service"], row["status"]) for row in result["services"]] == [
        ("ATVP", "found"),
        ("STAN", "found"),
        ("PMTP", "needs_auth"),
        ("PREAUTH", "needs_auth"),
        ("EMPTYSVC", "empty"),
        ("BINGE", "error"),
    ]

    by_svc = {row["service"]: row for row in result["services"]}
    # STAN S1 populated quality + compact tracks; S2 isolated track error to quality=None without failing STAN.
    assert by_svc["STAN"]["configured"] is True
    assert by_svc["STAN"]["seasons"]["1"]["episodes"] == 8
    assert by_svc["STAN"]["seasons"]["1"]["quality"]["video"] == "2160p HEVC DV"
    assert by_svc["STAN"]["seasons"]["1"]["quality"]["audio"] == "DD+ 5.1 Atmos"
    assert by_svc["STAN"]["seasons"]["1"]["quality"]["step"] == 1
    assert len(by_svc["STAN"]["seasons"]["1"]["quality"]["tracks"]) == 2
    assert by_svc["STAN"]["seasons"]["2"]["episodes"] == 10
    assert by_svc["STAN"]["seasons"]["2"]["quality"] is None

    # PREAUTH short-circuited cleanly; BINGE scrubbed credentials and truncated error.
    assert by_svc["PREAUTH"]["error"] == "Sign in required"
    assert "secretPass" not in by_svc["BINGE"]["error"]
    assert len(by_svc["BINGE"]["error"]) <= availability.MAX_ERROR_CHARS


# ---- compute_season_winners (Ryan's exact FBI scenario) ----


def test_compute_season_winners_fbi_scenario_and_dynamic_recomputation():
    stan_4k_quality = availability.extract_season_quality(
        _parts(
            [
                {"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 16000},
                {"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 7500},
            ]
        ),
        ladder=FOUR_K_LADDER,
        generate_dv=False,
        eq_height_fn=eq_height,
        climb_fn=climb,
        track_label_fn=track_label,
    )
    hd_1080_quality = availability.extract_season_quality(
        _parts([{"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 8500}]),
        ladder=FOUR_K_LADDER,
        generate_dv=False,
        eq_height_fn=eq_height,
        climb_fn=climb,
        track_label_fn=track_label,
    )

    service_results = [
        {
            "service": "STAN",
            "name": "Stan",
            "status": "found",
            "url": "https://www.stan.com.au/watch/fbi",
            "seasons": {
                str(s): {"episodes": 22, "sample_episode": f"S{s:02d}E22", "quality": stan_4k_quality}
                for s in range(1, 7)
            },
        },
        {
            "service": "ATVP",
            "name": "Apple TV+",
            "status": "found",
            "url": "https://tv.apple.com/show/fbi",
            "label": "2018 · Purchase",
            "entitlement": "Episodes available",
            "seasons": {
                str(s): {"episodes": 22, "sample_episode": f"S{s:02d}E22", "quality": hd_1080_quality}
                for s in range(1, 8)
            },
        },
        {
            "service": "PMTP",
            "name": "Paramount+",
            "status": "found",
            "url": "https://www.paramountplus.com/shows/fbi",
            "seasons": {
                str(s): {"episodes": 22, "sample_episode": f"S{s:02d}E22", "quality": hd_1080_quality}
                for s in range(1, 9)
            },
        },
        {
            "service": "BINGE",
            "name": "Binge",
            "status": "found",
            "url": "https://binge.com.au/shows/fbi",
            "seasons": {
                str(s): {"episodes": 22, "sample_episode": f"S{s:02d}E22", "quality": hd_1080_quality}
                for s in range(1, 10)
            },
        },
    ]

    winners = availability.compute_season_winners(
        service_results,
        ladder=FOUR_K_LADDER,
        show=None,
        config=FBI_CONFIG,
        eq_height_fn=eq_height,
        climb_fn=climb,
        track_label_fn=track_label,
    )

    # S1-S6: Stan 4K DV beats 1080p ATVP, PMTP, Binge.
    for season in range(1, 7):
        w = winners[str(season)]
        assert w["service"] == "STAN"
        assert w["video"] == "2160p HEVC DV"
        assert w["step"] == 1
        assert w["reason"] == "Higher quality (2160p HEVC DV)"
        assert [alt["service"] for alt in w["alternatives"]] == ["ATVP", "PMTP", "BINGE"]

    # S7: ATVP Purchase 1080p beats PMTP and Binge on priority.
    assert winners["7"]["service"] == "ATVP"
    assert winners["7"]["step"] == 3
    assert winners["7"]["reason"] == "Higher priority"
    assert [alt["service"] for alt in winners["7"]["alternatives"]] == ["PMTP", "BINGE"]

    # S8: PMTP 1080p beats Binge on priority.
    assert winners["8"]["service"] == "PMTP"
    assert winners["8"]["reason"] == "Higher priority"
    assert [alt["service"] for alt in winners["8"]["alternatives"]] == ["BINGE"]

    # S9: only Binge offers it.
    assert winners["9"]["service"] == "BINGE"
    assert winners["9"]["reason"] == "Only available source"
    assert winners["9"]["alternatives"] == []

    # Switching ladder to 1080p dynamically recomputes via cached `tracks`: ATVP now wins S1-S6 on priority!
    recomputed_1080 = availability.compute_season_winners(
        service_results,
        ladder=TEN_EIGHTY_LADDER,
        show=None,
        config=FBI_CONFIG,
        eq_height_fn=eq_height,
        climb_fn=climb,
        track_label_fn=track_label,
    )
    for season in range(1, 7):
        assert recomputed_1080[str(season)]["service"] == "ATVP"
        assert recomputed_1080[str(season)]["step"] == 1
        assert recomputed_1080[str(season)]["reason"] == "Higher priority"

    # Filtered to configured sources only (STAN + BINGE).
    configured_only = availability.compute_season_winners(
        service_results,
        ladder=FOUR_K_LADDER,
        show=None,
        config=FBI_CONFIG,
        eq_height_fn=eq_height,
        climb_fn=climb,
        only_services=["STAN", "BINGE"],
        track_label_fn=track_label,
    )
    assert configured_only["1"]["service"] == "STAN"
    assert configured_only["7"]["service"] == "BINGE"
    assert configured_only["7"]["reason"] == "Only available source"

    # With no ladder active, resolution + HDR still outrank service priority, and priority breaks ties.
    no_ladder = availability.compute_season_winners(
        service_results,
        ladder=None,
        show=None,
        config=FBI_CONFIG,
        eq_height_fn=eq_height,
        climb_fn=climb,
        track_label_fn=track_label,
    )
    assert no_ladder["1"]["service"] == "STAN"
    assert no_ladder["1"]["step"] is None
    assert no_ladder["1"]["reason"] == "Higher quality (2160p HEVC DV)"
    assert no_ladder["7"]["service"] == "ATVP"
    assert no_ladder["7"]["reason"] == "Higher priority"


# ---- HTTP endpoint GET /api/series/{tvdb}/availability ----


def _seed_fbi_fake_engine(tmp_path: Path) -> FakeEngine:
    cookies_dir = tmp_path / "cookies"
    cookies_dir.mkdir(exist_ok=True)
    # Write usable session cookies (expires=0 -> session cookie) for STAN, ATVP, PMTP, BINGE.
    cookie_line = "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tTRUE\t0\tsession\tok\n"
    for tag in ("STAN", "ATVP", "PMTP", "BINGE"):
        (cookies_dir / f"{tag}.txt").write_text(cookie_line, encoding="utf-8")

    return FakeEngine(
        paths=EnginePaths(
            cookies=cookies_dir,
            cache=tmp_path / "cache",
            config=tmp_path / "dl_config",
            downloads=tmp_path / "downloads",
            temp=tmp_path / "temp",
            wvds=tmp_path / "WVDs",
            prds=tmp_path / "PRDs",
        ),
        services=[
            {"tag": "STAN", "url": "https://www.stan.com.au", "has_search": True, "auth_methods": ["cookies"]},
            {"tag": "ATVP", "url": "https://tv.apple.com", "has_search": True, "auth_methods": ["cookies"]},
            {"tag": "PMTP", "url": "https://www.paramountplus.com", "has_search": True, "auth_methods": ["cookies"]},
            {"tag": "BINGE", "url": "https://binge.com.au", "has_search": True, "auth_methods": ["cookies"]},
        ],
        search_results={
            ("STAN", "FBI"): [{"id": "stan-fbi", "title": "FBI", "url": "https://www.stan.com.au/watch/fbi"}],
            ("ATVP", "FBI"): [
                {
                    "id": "umc.cmc.fbi",
                    "title": "FBI",
                    "url": "https://tv.apple.com/show/fbi",
                    "label": "2018 · Purchase",
                    "entitlement": "Episodes available",
                },
                {"id": "umc.cmc.mw", "title": "FBI: Most Wanted", "url": "https://tv.apple.com/show/fbi-mw"},
            ],
            ("PMTP", "FBI"): [{"id": "pmtp-fbi", "title": "FBI", "url": "https://www.paramountplus.com/shows/fbi"}],
            ("BINGE", "FBI"): [{"id": "binge-fbi", "title": "FBI", "url": "https://binge.com.au/shows/fbi"}],
        },
        titles={
            ("STAN", "https://www.stan.com.au/watch/fbi"): _episode_list({1: 22, 6: 13}),
            ("ATVP", "https://tv.apple.com/show/fbi"): _episode_list({1: 22, 6: 13, 7: 22}),
            ("PMTP", "https://www.paramountplus.com/shows/fbi"): _episode_list({1: 22, 6: 13, 7: 22, 8: 10}),
            ("BINGE", "https://binge.com.au/shows/fbi"): _episode_list({1: 22, 6: 13, 7: 22, 8: 10}),
        },
        tracks={
            ("STAN", "https://www.stan.com.au/watch/fbi"): {
                "episodes": _parts(
                    [
                        {"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 16000},
                        {"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 7000},
                    ]
                )
            },
            ("ATVP", "https://tv.apple.com/show/fbi"): {
                "episodes": _parts([{"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 9000}])
            },
            ("PMTP", "https://www.paramountplus.com/shows/fbi"): {
                "episodes": _parts([{"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 8500}])
            },
            ("BINGE", "https://binge.com.au/shows/fbi"): {
                "episodes": _parts([{"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 8000}])
            },
        },
    )


def _probe_call_count(fake: FakeEngine) -> int:
    return sum(
        1 for call in fake.calls if call[0] in ("catalogue.search", "catalogue.list_titles", "catalogue.list_tracks")
    )


async def test_availability_endpoint_cache_dynamic_recompute_preview_refresh_auth_and_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod = _reload_web(tmp_path, monkeypatch)
    password = secrets.token_hex(12)
    web_mod.write_config(
        {
            **web_mod.read_config(),
            "auth": {
                "password": web_mod.hash_password(password),
                "secret": "avail-session-secret",
            },
            "settings": {
                **web_mod.read_config()["settings"],
                "country": "AU",
                "service_priority": ["ATVP", "PMTP", "BINGE", "STAN"],
                "quality_ladder": "4K-1080p",
            },
            "quality_ladders": [FOUR_K_LADDER, TEN_EIGHTY_LADDER],
            "series": {
                349422: {
                    "service": "ATVP",
                    "title": "https://tv.apple.com/show/fbi",
                    "sources": [
                        {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
                        {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
                    ],
                }
            },
        }
    )

    fake = _seed_fbi_fake_engine(tmp_path)
    monkeypatch.setattr(
        web_mod,
        "sonarr_series",
        lambda: [{"id": 10, "tvdbId": 349422, "title": "FBI", "year": 2018}],
    )

    app = web_mod.build_app(
        engine=fake,
        serve_cfg={"api_secret": "dl-secret-avail"},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )

    async with TestClient(TestServer(app)) as client:
        # 1. Unauthenticated request is rejected with 401.
        r_unauth = await client.get("/api/series/349422/availability")
        assert r_unauth.status == 401
        r_dl_key = await client.get("/api/series/349422/availability", headers={"X-Secret-Key": "dl-secret-avail"})
        assert r_dl_key.status == 401

        # Log in as UI user.
        r_login = await client.post("/api/login", json={"password": password}, headers={"X-DownStream": "1"})
        assert r_login.status == 200

        # 2. Unknown TVDB ID returns 404.
        r_404 = await client.get("/api/series/999999/availability")
        assert r_404.status == 404

        # 3. Invalid ?priority parameter returns 400.
        r_bad_prio = await client.get("/api/series/349422/availability?priority=BAD%20TAG!")
        assert r_bad_prio.status == 400

        # 4. First request probes live services and caches results.
        r1 = await client.get("/api/series/349422/availability")
        assert r1.status == 200
        d1 = await r1.json()
        assert d1["cached"] is False
        assert d1["tvdb_id"] == 349422
        assert d1["title"] == "FBI"
        assert d1["configured_services"] == ["ATVP", "BINGE", "PMTP", "STAN"]
        assert d1["winners"]["1"]["service"] == "STAN"
        assert d1["winners"]["6"]["service"] == "STAN"
        assert d1["winners"]["7"]["service"] == "ATVP"
        assert d1["winners"]["8"]["service"] == "PMTP"
        # Configured winners only include attached STAN + ATVP (so S8 is absent from configured_winners).
        assert d1["configured_winners"]["1"]["service"] == "STAN"
        assert d1["configured_winners"]["7"]["service"] == "ATVP"
        assert "8" not in d1["configured_winners"]

        calls_after_first = _probe_call_count(fake)
        assert calls_after_first > 0

        # 5. Second request is served from cache with 0 extra service calls.
        r2 = await client.get("/api/series/349422/availability")
        assert r2.status == 200
        d2 = await r2.json()
        assert d2["cached"] is True
        assert _probe_call_count(fake) == calls_after_first

        # 6. ?priority=... previews unsaved priority order from cache with 0 extra service calls.
        r_preview = await client.get("/api/series/349422/availability?priority=BINGE,PMTP,ATVP,STAN")
        assert r_preview.status == 200
        d_prev = await r_preview.json()
        assert d_prev["cached"] is True
        assert _probe_call_count(fake) == calls_after_first
        assert d_prev["priority"] == ["BINGE", "PMTP", "ATVP", "STAN"]
        assert d_prev["winners"]["1"]["service"] == "STAN"  # 4K DV still beats 1080p
        assert d_prev["winners"]["7"]["service"] == "BINGE"  # preview priority lifts Binge above ATVP
        assert d_prev["winners"]["8"]["service"] == "BINGE"
        assert [row["service"] for row in d_prev["services"]] == ["BINGE", "PMTP", "ATVP", "STAN"]

        # 7. Changing saved service_priority & quality_ladder recomputes winners from cache (0 extra calls).
        cfg = web_mod.read_config()
        cfg["settings"]["service_priority"] = ["PMTP", "ATVP", "BINGE", "STAN"]
        cfg["settings"]["quality_ladder"] = "1080p"
        web_mod.write_config(cfg)

        r_recomputed = await client.get("/api/series/349422/availability")
        assert r_recomputed.status == 200
        d_rec = await r_recomputed.json()
        assert d_rec["cached"] is True
        assert _probe_call_count(fake) == calls_after_first
        assert d_rec["ladder"] == "1080p"
        # Under 1080p ladder, Stan's 1080p track ties PMTP's 1080p track, so new top-priority PMTP wins S1 and S6 too!
        assert d_rec["winners"]["1"]["service"] == "PMTP"
        assert d_rec["winners"]["6"]["service"] == "PMTP"
        assert d_rec["winners"]["7"]["service"] == "PMTP"
        assert d_rec["winners"]["8"]["service"] == "PMTP"

        # 8. ?refresh=1 forces a fresh probe.
        r_refresh = await client.get("/api/series/349422/availability?refresh=1")
        assert r_refresh.status == 200
        d_ref = await r_refresh.json()
        assert d_ref["cached"] is False
        assert _probe_call_count(fake) > calls_after_first

        # 9. Stale (>24h) cache triggers automatic re-probe.
        calls_before_stale = _probe_call_count(fake)
        cache_data = json.loads(web_mod.AVAILABILITY_CACHE.read_text(encoding="utf-8"))
        cache_data["349422"]["checked"] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        web_mod.AVAILABILITY_CACHE.write_text(json.dumps(cache_data), encoding="utf-8")
        web_mod._invalidate_json_cache(web_mod.AVAILABILITY_CACHE)

        r_stale = await client.get("/api/series/349422/availability")
        assert r_stale.status == 200
        assert (await r_stale.json())["cached"] is False
        assert _probe_call_count(fake) > calls_before_stale

        # 10. Adding cookies for a newly configured service invalidates cache and probes it.
        calls_before_new_svc = _probe_call_count(fake)
        fake._catalogue.services.append(
            {"tag": "NF", "url": "https://www.netflix.com", "has_search": True, "auth_methods": ["cookies"]}
        )
        (tmp_path / "cookies" / "NF.txt").write_text(
            "# Netscape HTTP Cookie File\n.netflix.com\tTRUE\t/\tTRUE\t0\tsession\tok\n",
            encoding="utf-8",
        )
        r_new_svc = await client.get("/api/series/349422/availability")
        assert r_new_svc.status == 200
        d_new_svc = await r_new_svc.json()
        assert d_new_svc["cached"] is False
        assert "NF" in d_new_svc["configured_services"]
        assert _probe_call_count(fake) > calls_before_new_svc


async def test_availability_endpoint_uses_isolated_coordinator_cache_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    default_dir = tmp_path / "default_data"
    isolated_dir = tmp_path / "isolated_data"
    default_dir.mkdir()
    isolated_dir.mkdir()

    web_mod = _reload_web(default_dir, monkeypatch)
    fake = _seed_fbi_fake_engine(isolated_dir)
    coord = JobCoordinator(data_dir=isolated_dir, engine=fake)
    password = secrets.token_hex(12)
    coord.config_store.write(
        {
            **web_mod.read_config(coord),
            "auth": {
                "password": web_mod.hash_password(password),
                "secret": "iso-session-secret",
            },
            "settings": {
                **web_mod.read_config(coord)["settings"],
                "country": "AU",
                "service_priority": ["ATVP", "PMTP", "BINGE", "STAN"],
            },
        },
        writer=web_mod.write_atomic,
        serializer=web_mod._dump_config_preserving_comments,
    )
    monkeypatch.setattr(
        web_mod,
        "sonarr_series",
        lambda: [{"id": 10, "tvdbId": 349422, "title": "FBI", "year": 2018}],
    )

    app = web_mod.build_app(
        coordinator=coord,
        engine=fake,
        register_loops=False,
        serve_cfg={"api_secret": "iso-dl-secret"},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )

    async with TestClient(TestServer(app)) as client:
        assert (
            await client.post("/api/login", json={"password": password}, headers={"X-DownStream": "1"})
        ).status == 200
        resp = await client.get("/api/series/349422/availability")
        assert resp.status == 200
        body = await resp.json()
        assert body["cached"] is False
        assert body["winners"]["1"]["service"] == "STAN"

    assert (isolated_dir / "availability_cache.json").is_file()
    assert not (default_dir / "availability_cache.json").exists()


def test_match_search_results_excludes_conflicting_known_year_from_best_match():
    remake_only = [
        {"id": "orig-1998", "title": "Charmed", "url": "https://example/charmed-1998", "label": "1998"},
    ]
    match, candidates = availability.match_search_results(remake_only, "Charmed", 2018, title_key_fn=_simple_title_key)
    assert match is None
    assert [c["id"] for c in candidates] == ["orig-1998"]

    # +/-1 year remains eligible, and candidates without a known year remain eligible.
    near_and_unknown = [
        {"id": "old", "title": "Charmed", "url": "https://example/charmed-1998", "label": "1998"},
        {"id": "unknown", "title": "Charmed", "url": "https://example/charmed-nodate", "label": ""},
    ]
    match2, _ = availability.match_search_results(near_and_unknown, "Charmed", 2018, title_key_fn=_simple_title_key)
    assert match2 is not None and match2["id"] == "unknown"

    off_by_one = [{"id": "near", "title": "Charmed", "url": "https://example/charmed-2019", "label": "2019"}]
    match3, _ = availability.match_search_results(off_by_one, "Charmed", 2018, title_key_fn=_simple_title_key)
    assert match3 is not None and match3["id"] == "near"


def test_probe_service_availability_track_auth_error_marks_needs_auth_and_keeps_out_of_winners():
    track_calls: list[str] = []

    def list_tracks_auth_fail(probe_show: dict[str, Any], rep_key: str) -> list[dict[str, Any]]:
        track_calls.append(rep_key)
        raise EngineError(APIErrorCode.AUTH_FAILED, "Playback cookies expired for https://user:secret@stan.com.au")

    row = availability.probe_service_availability(
        {"tag": "STAN", "name": "Stan", "has_search": True},
        {"tvdbId": 349422, "title": "FBI", "year": 2018},
        ladder=FOUR_K_LADDER,
        search_fn=lambda tag, q: [{"id": "s1", "title": "FBI", "url": "https://stan/fbi", "label": "2018"}],
        list_titles_fn=lambda ps: _episode_list({1: 10, 2: 8, 3: 6}),
        list_tracks_fn=list_tracks_auth_fail,
        title_key_fn=_simple_title_key,
        eq_height_fn=eq_height,
        climb_fn=climb,
        track_label_fn=track_label,
    )
    assert row["status"] == "needs_auth"
    assert "Playback cookies expired" in row["error"]
    assert "secret" not in row["error"]
    # Discovered season counts are preserved, and track probing stops after first auth error.
    assert {k: v["episodes"] for k, v in row["seasons"].items()} == {"1": 10, "2": 8, "3": 6}
    assert all(v["quality"] is None for v in row["seasons"].values())
    assert len(track_calls) == 1

    # Excluded from winners while status == "needs_auth".
    winners = availability.compute_season_winners(
        [row],
        ladder=FOUR_K_LADDER,
        show=None,
        config=FBI_CONFIG,
        eq_height_fn=eq_height,
        climb_fn=climb,
    )
    assert winners == {}


async def test_availability_cache_invalidates_on_url_options_cookies_auth_and_rejects_stale_concurrent_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod = _reload_web(tmp_path, monkeypatch)
    fake = _seed_fbi_fake_engine(tmp_path)
    web_mod.sonarr_sync.set_engine(fake)

    password = secrets.token_hex(12)
    cfg = web_mod.read_config()
    cfg["auth"] = {"password": web_mod.hash_password(password), "secret": "avail-sig-secret"}
    cfg["settings"]["country"] = "AU"
    cfg["settings"]["quality_ladder"] = "4K-1080p"
    cfg["settings"]["service_priority"] = ["ATVP", "PMTP", "BINGE", "STAN"]
    cfg["quality_ladders"] = [FOUR_K_LADDER]
    cfg["series"] = {
        349422: {
            "service": "STAN",
            "title": "https://www.stan.com.au/watch/fbi",
            "options": {},
            "service_options": {},
        }
    }
    web_mod.write_config(cfg)

    monkeypatch.setattr(
        web_mod,
        "sonarr_series",
        lambda: [{"id": 10, "tvdbId": 349422, "title": "FBI", "year": 2018}],
    )

    app = web_mod.build_app(
        engine=fake,
        register_loops=False,
        serve_cfg={"api_secret": "avail-sig-dl"},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )

    async with TestClient(TestServer(app)) as client:
        assert (
            await client.post("/api/login", json={"password": password}, headers={"X-DownStream": "1"})
        ).status == 200

        # 1. Cold probe populates cache with probe_signature and probe_started.
        r1 = await client.get("/api/series/349422/availability")
        assert r1.status == 200 and (await r1.json())["cached"] is False
        cache_entry = json.loads(web_mod.AVAILABILITY_CACHE.read_text(encoding="utf-8"))["349422"]
        assert cache_entry.get("probe_signature")
        assert int(cache_entry.get("probe_started") or 0) > 0

        # 2. Unchanged inputs hit cache.
        r2 = await client.get("/api/series/349422/availability")
        assert r2.status == 200 and (await r2.json())["cached"] is True

        # 3. Changing configured title URL invalidates cache.
        fake._catalogue.titles[("STAN", "https://www.stan.com.au/watch/fbi-alt")] = _episode_list({1: 4})
        fake._catalogue.tracks[("STAN", "https://www.stan.com.au/watch/fbi-alt")] = _parts(
            [{"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 16000}]
        )
        cfg = web_mod.read_config()
        cfg["series"][349422]["title"] = "https://www.stan.com.au/watch/fbi-alt"
        web_mod.write_config(cfg)
        r3 = await client.get("/api/series/349422/availability")
        assert r3.status == 200 and (await r3.json())["cached"] is False

        # 4. Changing effective download options invalidates cache.
        cfg = web_mod.read_config()
        cfg["series"][349422]["options"] = {"--profile": "alt"}
        web_mod.write_config(cfg)
        r4 = await client.get("/api/series/349422/availability")
        assert r4.status == 200 and (await r4.json())["cached"] is False

        # 5. Updating a cookie file invalidates cache.
        cookie_path = tmp_path / "cookies" / "STAN.txt"
        cookie_path.write_text(
            "# Netscape HTTP Cookie File\n.stan.com.au\tTRUE\t/\tTRUE\t0\tsession\tnew_token\n"
            ".stan.com.au\tTRUE\t/\tTRUE\t0\tsecond\tvalue\n",
            encoding="utf-8",
        )
        r5 = await client.get("/api/series/349422/availability")
        assert r5.status == 200 and (await r5.json())["cached"] is False

        # 6. Older-started concurrent probe cannot overwrite a newer-started cached entry.
        newer_ts = int(json.loads(web_mod.AVAILABILITY_CACHE.read_text(encoding="utf-8"))["349422"]["probe_started"])
        stale_entry = {
            "checked": datetime.now(timezone.utc).isoformat(),
            "probe_started": newer_ts - 10_000,
            "probe_signature": "stale-sig",
            "configured_services": ["STAN"],
            "services": [],
        }
        wrote = web_mod._merge_json_cache(
            web_mod.AVAILABILITY_CACHE,
            web_mod.AVAILABILITY_CACHE_LOCK,
            {"349422": stale_entry},
            allow_overwrite=web_mod._allow_newer_availability_probe,
        )
        assert wrote is False
        after = json.loads(web_mod.AVAILABILITY_CACHE.read_text(encoding="utf-8"))["349422"]
        assert after["probe_started"] == newer_ts
        assert after["probe_signature"] != "stale-sig"


async def test_availability_endpoint_routes_list_titles_to_configured_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod = _reload_web(tmp_path, monkeypatch)
    local_engine = _seed_fbi_fake_engine(tmp_path)
    worker_engine = _seed_fbi_fake_engine(tmp_path)
    # Give worker engine distinct season counts so we observe worker results directly.
    worker_engine._catalogue.titles[("STAN", "https://www.stan.com.au/watch/fbi")] = _episode_list({1: 9, 2: 9})
    local_engine._catalogue.titles.pop(("STAN", "https://www.stan.com.au/watch/fbi"), None)
    web_mod.sonarr_sync.set_engine(local_engine)

    password = secrets.token_hex(12)
    cfg = web_mod.read_config()
    cfg["auth"] = {"password": web_mod.hash_password(password), "secret": "worker-route-secret"}
    cfg["settings"]["country"] = "AU"
    cfg["settings"]["quality_ladder"] = "4K-1080p"
    cfg["quality_ladders"] = [FOUR_K_LADDER]
    cfg["series"] = {
        349422: {
            "service": "STAN",
            "title": "https://www.stan.com.au/watch/fbi",
        }
    }
    web_mod.write_config(cfg)

    # Restrict to STAN only for clean verification of worker routing across search/list_titles/list_tracks.
    local_engine._catalogue.services = [s for s in local_engine._catalogue.services if s["tag"] == "STAN"]
    worker_engine._catalogue.services = list(local_engine._catalogue.services)

    monkeypatch.setattr(
        web_mod,
        "sonarr_series",
        lambda: [{"id": 10, "tvdbId": 349422, "title": "FBI", "year": 2018}],
    )
    monkeypatch.setattr(
        web_mod.sonarr_sync,
        "resolve_worker",
        lambda tag, config, coordinator=None, require_service=True: (
            ("nas-worker", worker_engine.sync()) if tag == "STAN" else ("", local_engine.sync())
        ),
    )

    app = web_mod.build_app(
        engine=local_engine,
        register_loops=False,
        serve_cfg={"api_secret": "worker-route-dl"},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )

    async with TestClient(TestServer(app)) as client:
        assert (
            await client.post("/api/login", json={"password": password}, headers={"X-DownStream": "1"})
        ).status == 200
        resp = await client.get("/api/series/349422/availability")
        assert resp.status == 200
        body = await resp.json()
        stan_row = next(r for r in body["services"] if r["service"] == "STAN")
        assert stan_row["status"] == "found"
        assert set(stan_row["seasons"]) == {"1", "2"}
        assert stan_row["seasons"]["1"]["episodes"] == 9

    worker_list_titles = [c for c in worker_engine.calls if c[0] == "catalogue.list_titles"]
    local_list_titles = [c for c in local_engine.calls if c[0] == "catalogue.list_titles"]
    assert len(worker_list_titles) == 1
    assert local_list_titles == []


def test_match_search_results_does_not_misparsed_numeric_show_title_as_release_year():
    # Finding 12: bare numeric show title like "1923" (released 2022) must NOT be parsed as year 1923.
    import re

    key_fn = lambda s: re.sub(r"[^a-z0-9]", "", s.casefold())
    numeric_results = [
        {"id": "p-1923", "title": "1923", "url": "https://www.paramountplus.com/shows/1923", "label": "Series"},
    ]
    best, _ = availability.match_search_results(numeric_results, "1923", 2022, title_key_fn=key_fn)
    assert best is not None
    assert best["url"] == "https://www.paramountplus.com/shows/1923"

    # Trailing parenthesized year in title IS respected as release year.
    paren_results = [
        {"id": "old", "title": "1923 (1999)", "url": "https://example.com/1923-old", "label": ""},
    ]
    best_old, _ = availability.match_search_results(paren_results, "1923", 2022, title_key_fn=key_fn)
    assert best_old is None

    # Conflicting year in label still rejects remakes (e.g., FBI 1965 vs FBI 2018).
    remake_results = [
        {"id": "fbi-1965", "title": "FBI", "url": "https://example.com/fbi-1965", "label": "1965"},
    ]
    best_remake, _ = availability.match_search_results(remake_results, "FBI", 2018, title_key_fn=key_fn)
    assert best_remake is None


def test_availability_signature_and_probe_select_same_first_attached_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Finding 10: duplicate same-service URLs select the FIRST attached URL in BOTH probe and cache signature.
    web_mod = _reload_web(tmp_path, monkeypatch)
    url_first = "https://www.stan.com.au/watch/show-first"
    url_second = "https://www.stan.com.au/watch/show-second"
    show = {
        "sources": [
            {"service": "STAN", "title": url_first},
            {"service": "STAN", "title": url_second},
        ]
    }
    probed_urls: list[str] = []

    def fake_list_titles(probe_show: dict) -> list[dict]:
        probed_urls.append(str(probe_show["title"]))
        return _episode_list({1: 2})

    res = availability.probe_series_availability(
        [{"tag": "STAN", "name": "Stan", "has_search": True}],
        {"tvdbId": 349422, "title": "FBI", "year": 2018},
        show=show,
        config={"settings": {}},
        ladder=FOUR_K_LADDER,
        search_fn=lambda tag, q: [],
        list_titles_fn=fake_list_titles,
        list_tracks_fn=lambda ps, ep: [
            {"video": [{"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 6000}]}
        ],
        title_key_fn=lambda s: s.casefold(),
        eq_height_fn=lambda t: int(t.get("height") or 0),
        climb_fn=lambda lad, parts, dv: (1, parts[0]["video"][0]),
        track_label_fn=lambda t: f"{t['height']}p",
    )
    assert probed_urls == [url_first]
    assert res["services"][0]["url"] == url_first

    sig_base = web_mod._availability_probe_signature(
        [{"tag": "STAN"}],
        {"title": "FBI", "year": 2018},
        show,
        {"settings": {}},
        {},
        {},
    )
    sig_second_changed = web_mod._availability_probe_signature(
        [{"tag": "STAN"}],
        {"title": "FBI", "year": 2018},
        {"sources": [{"service": "STAN", "title": url_first}, {"service": "STAN", "title": url_second + "-alt"}]},
        {"settings": {}},
        {},
        {},
    )
    sig_first_changed = web_mod._availability_probe_signature(
        [{"tag": "STAN"}],
        {"title": "FBI", "year": 2018},
        {"sources": [{"service": "STAN", "title": url_first + "-alt"}, {"service": "STAN", "title": url_second}]},
        {"settings": {}},
        {},
        {},
    )
    assert sig_base == sig_second_changed
    assert sig_base != sig_first_changed

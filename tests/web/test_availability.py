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
        {"tag": "EMPTY_COOKIE", "name": "Empty Cookie", "has_search": True, "auth_methods": ["cookies"]},
        {"tag": "SESSION_COOKIE", "name": "Session Cookie", "has_search": True, "auth_methods": ["cookies"]},
        {"tag": "CRED_PROFILE", "name": "Cred Profile", "has_search": True, "auth_methods": ["credentials"]},
        {"tag": "EMPTY_PROFILE", "name": "Empty Profile", "has_search": True, "auth_methods": ["credentials"]},
        {"tag": "GEOBLOCKED", "name": "Geo Blocked", "has_search": True, "auth_methods": [], "geoblock": ["AU"]},
    ]
    config = {
        "settings": {"service_priority": ["ATVP", "PMTP", "BINGE", "STAN"]},
        "service_defaults": {"DSNP": {"options": {"--workers": 2}}},
    }
    cookie_files = {
        "ATVP": [{"profile": "default", "expired": False, "unreadable": False, "expires": 2500000000, "session": 0}],
        "EXPIRED_ONLY": [{"profile": "default", "expired": True, "unreadable": False, "expires": 100, "session": 0}],
        "UNREADABLE_ONLY": [
            {"profile": "default", "expired": False, "unreadable": True, "expires": None, "session": 0}
        ],
        "EMPTY_COOKIE": [{"profile": "default", "expired": False, "unreadable": False, "expires": None, "session": 0}],
        "SESSION_COOKIE": [
            {"profile": "default", "expired": False, "unreadable": False, "expires": None, "session": 1}
        ],
        "NOSEARCH": [
            {"profile": "default", "expired": False, "unreadable": False, "expires": 2500000000, "session": 0}
        ],
        "STALE_UNATTACHED": [
            {"profile": "default", "expired": False, "unreadable": False, "expires": 2500000000, "session": 0}
        ],
    }
    auth_status = {
        "PMTP": {"state": "validated", "needs_user_action": False},
        "STALE_UNATTACHED": {"state": "needs_user_action", "needs_user_action": True},
        "STALE_ATTACHED": {"state": "needs_user_action", "needs_user_action": True},
    }
    auth_profiles = {
        "CRED_PROFILE": ["default"],
        "EMPTY_PROFILE": [],
    }

    selected = availability.configured_services(
        all_services,
        config=config,
        cookie_files=cookie_files,
        auth_profiles=auth_profiles,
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
        "CRED_PROFILE",
        "DSNP",
        "FREE",
        "SESSION_COOKIE",
        "STALE_ATTACHED",
    ]
    # Excluded: NF (no auth/cookies/defaults/use), BBC (geofence GB != AU), GEOBLOCKED (geoblock AU == AU),
    # NOSEARCH (has_search=False & unattached), STALE_UNATTACHED (needs_user_action & unattached),
    # EXPIRED_ONLY, UNREADABLE_ONLY, EMPTY_COOKIE (no usable login/session cookie), EMPTY_PROFILE (no profiles).
    for excluded in (
        "NF",
        "BBC",
        "GEOBLOCKED",
        "NOSEARCH",
        "STALE_UNATTACHED",
        "EXPIRED_ONLY",
        "UNREADABLE_ONLY",
        "EMPTY_COOKIE",
        "EMPTY_PROFILE",
    ):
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
    )
    hd_1080_quality = availability.extract_season_quality(
        _parts([{"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 8500}]),
        ladder=FOUR_K_LADDER,
        generate_dv=False,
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
        only_services=["STAN", "BINGE"],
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
        cache_entry = web_mod._read_availability_entry(web_mod.AVAILABILITY_CACHE, "349422")
        assert cache_entry is not None
        cache_entry["checked"] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        web_mod._write_availability_entry(web_mod.AVAILABILITY_CACHE, "349422", cache_entry)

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

    assert (isolated_dir / "state.db").is_file()
    assert web_mod._read_availability_entry(coord, "349422") is not None
    assert web_mod._read_availability_entry(default_dir / "availability_cache.json", "349422") is None
    assert not (isolated_dir / "availability_cache.json").exists()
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
        cache_entry = web_mod._read_availability_entry(web_mod.AVAILABILITY_CACHE, "349422")
        assert cache_entry is not None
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
        before = web_mod._read_availability_entry(web_mod.AVAILABILITY_CACHE, "349422")
        assert before is not None
        newer_ts = int(before["probe_started"])
        older_ts = min(newer_ts, int(before["membership_started"])) - 10_000
        web_mod._merge_availability_cache(
            web_mod.AVAILABILITY_CACHE,
            "349422",
            probed_rows=[{"service": "STAN", "status": "error", "error": "stale", "seasons": {}}],
            kept_rows={},
            current_tags=["STAN"],
            service_signatures={"STAN": "stale-sig"},
            full_probe_signature="stale-sig",
            probe_started=older_ts,
            checked=datetime.now(timezone.utc).isoformat(),
            membership_started=older_ts,
        )
        after = web_mod._read_availability_entry(web_mod.AVAILABILITY_CACHE, "349422")
        assert after is not None
        assert after["probe_started"] == newer_ts
        assert after["probe_signature"] == before["probe_signature"]
        assert after["configured_services"] == before["configured_services"]
        stan_after = next(row for row in after["services"] if row["service"] == "STAN")
        assert stan_after["status"] == "found"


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


def test_availability_signature_and_probe_include_every_attached_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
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
    )
    assert probed_urls == [url_first, url_second]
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
    assert sig_base != sig_second_changed
    assert sig_base != sig_first_changed


# ---- Issue #283: Per-service and per-season delta availability refresh ----


def _calls_for_service(fake: FakeEngine, tag: str) -> list[tuple[Any, ...]]:
    return [
        call
        for call in fake.calls
        if call[0] in ("catalogue.search", "catalogue.list_titles", "catalogue.list_tracks")
        and call[1]
        and call[1][0] == tag
    ]


def _setup_delta_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    show_cfg: dict[str, Any] | None = None,
) -> tuple[Any, FakeEngine, str, Any]:
    web_mod = _reload_web(tmp_path, monkeypatch)
    fake = _seed_fbi_fake_engine(tmp_path)
    web_mod.sonarr_sync.set_engine(fake)

    password = secrets.token_hex(12)
    cfg = web_mod.read_config()
    cfg["auth"] = {"password": web_mod.hash_password(password), "secret": "delta-avail-secret"}
    cfg["settings"]["country"] = "AU"
    cfg["settings"]["quality_ladder"] = "4K-1080p"
    cfg["settings"]["service_priority"] = ["ATVP", "PMTP", "BINGE", "STAN"]
    cfg["quality_ladders"] = [FOUR_K_LADDER, TEN_EIGHTY_LADDER]
    if show_cfg is not None:
        cfg["series"] = {349422: show_cfg}
    web_mod.write_config(cfg)

    monkeypatch.setattr(
        web_mod,
        "sonarr_series",
        lambda: [{"id": 10, "tvdbId": 349422, "title": "FBI", "year": 2018}],
    )
    app = web_mod.build_app(
        engine=fake,
        register_loops=False,
        serve_cfg={"api_secret": "delta-dl-secret"},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )
    return web_mod, fake, password, app


def test_probe_service_records_probed_at_and_source_url_for_all_statuses():
    fixed_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    serie = {"tvdbId": 349422, "title": "FBI", "year": 2018}
    common = dict(
        ladder=FOUR_K_LADDER,
        title_key_fn=_simple_title_key,
        now=fixed_now,
    )

    # 1. Pre-auth needs_auth (attached)
    row_preauth = availability.probe_service_availability(
        {"tag": "STAN", "name": "Stan", "_needs_auth": True},
        serie,
        existing_source={"service": "STAN", "title": "https://stan/fbi"},
        search_fn=lambda t, q: [],
        list_titles_fn=lambda ps: [],
        list_tracks_fn=lambda ps, ep: [],
        **common,
    )
    assert row_preauth["status"] == "needs_auth"
    assert row_preauth["probed_at"] == fixed_now.isoformat()
    assert row_preauth["source_url"] == "https://stan/fbi"

    # 2. not_found (unattached)
    row_not_found = availability.probe_service_availability(
        {"tag": "ATVP", "name": "Apple TV+"},
        serie,
        search_fn=lambda t, q: [],
        list_titles_fn=lambda ps: [],
        list_tracks_fn=lambda ps, ep: [],
        **common,
    )
    assert row_not_found["status"] == "not_found"
    assert row_not_found["probed_at"] == fixed_now.isoformat()
    assert row_not_found["source_url"] == ""

    # 3. error (attached)
    row_error = availability.probe_service_availability(
        {"tag": "PMTP", "name": "Paramount+"},
        serie,
        existing_source={"service": "PMTP", "title": "https://pmtp/fbi"},
        search_fn=lambda t, q: [],
        list_titles_fn=lambda ps: (_ for _ in ()).throw(RuntimeError("Upstream 503")),
        list_tracks_fn=lambda ps, ep: [],
        **common,
    )
    assert row_error["status"] == "error"
    assert row_error["probed_at"] == fixed_now.isoformat()
    assert row_error["source_url"] == "https://pmtp/fbi"

    # 4. empty (unattached)
    row_empty = availability.probe_service_availability(
        {"tag": "BINGE", "name": "Binge"},
        serie,
        search_fn=lambda t, q: [{"id": "b1", "title": "FBI", "url": "https://binge/fbi"}],
        list_titles_fn=lambda ps: [],
        list_tracks_fn=lambda ps, ep: [],
        **common,
    )
    assert row_empty["status"] == "empty"
    assert row_empty["probed_at"] == fixed_now.isoformat()
    assert row_empty["source_url"] == ""

    # 5. found (attached)
    row_found = availability.probe_service_availability(
        {"tag": "STAN", "name": "Stan"},
        serie,
        existing_source={"service": "STAN", "title": "https://stan/fbi"},
        search_fn=lambda t, q: [],
        list_titles_fn=lambda ps: _episode_list({1: 4}),
        list_tracks_fn=lambda ps, ep: _parts(
            [{"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 16000}]
        ),
        **common,
    )
    assert row_found["status"] == "found"
    assert row_found["probed_at"] == fixed_now.isoformat()
    assert row_found["source_url"] == "https://stan/fbi"
    assert row_found["seasons"]["1"]["quality_probed_at"] == fixed_now.isoformat()


def test_apple_catalogs_probe_separately_and_keep_both_rows_on_refresh():
    svc = {"tag": "ATVP", "name": "Apple TV+"}
    serie = {"title": "FBI", "year": 2018}
    calls = []
    hit = {"title": "FBI", "url": "umc.cmc.fbi"}
    owned = {**hit, "label": "2018 · Purchased"}
    offers = [owned, hit]
    params = dict(
        search_fn=lambda tag, query: calls.append((tag, query)) or offers,
        list_titles_fn=lambda show: calls.append((show["service"], show["title"])) or _episode_list({1: 2}),
        list_tracks_fn=lambda show, key: calls.append((show["title"], key)) or [],
        title_key_fn=_simple_title_key,
    )
    result = availability.probe_series_availability([svc], serie, **params)
    rows = result["services"]
    assert [(r["service"], r.get("display_service")) for r in rows] == [("ATVP", None), ("ATVP", "ITUNES")]
    assert result["winners"]["1"]["alternatives"][0]["display_service"] == "ITUNES"
    per_offer = [("ATVP", hit["url"]), (hit["url"], "S01E02")]
    assert calls == [("ATVP", "FBI"), *per_offer, *per_offer]

    calls.clear()
    saved = availability.probe_series_availability(
        [svc],
        serie,
        show={"service": "ATVP", "title": hit["url"]},
        cached_rows={"ATVP": rows},
        force_tracks=True,
        **params,
    )
    assert [r["name"] for r in saved["services"]] == ["Apple TV+", "iTunes"]
    assert calls == [("ATVP", "FBI"), *per_offer, *per_offer]

    offers[:] = [{**owned, "catalog": "subscription"}]
    stream = availability.probe_service_availability(svc, serie, **params)
    cached = availability.probe_service_availability(svc, serie, cached_row=stream, **params)
    assert "display_service" not in cached

    offers[:] = [{"title": "Other", "id": "other"}, {**hit, "catalog": " iTunes "}]
    purchase = availability.probe_service_availability(svc, serie, **params)
    assert (purchase["service"], purchase["display_service"], purchase["name"]) == ("ATVP", "ITUNES", "iTunes")
    offers[:] = []
    refreshed = availability.probe_service_availability(
        svc, serie, existing_source={"title": hit["url"]}, cached_row=rows[1], **params
    )
    assert (refreshed["display_service"], refreshed["name"], refreshed["label"]) == ("ITUNES", "iTunes", owned["label"])


@pytest.mark.parametrize("lapse", ["preflight", "cookies expired", "upstream 503"])
def test_managed_apple_series_recovers_its_catalog_after_a_failed_probe(lapse):
    svc = {"tag": "ATVP", "name": "Apple TV+"}
    url = "https://tv.apple.com/au/show/fbi/umc.cmc.fbi?l=en"
    searches = []

    def search(tag, query):
        searches.append((tag, query))
        return [{"title": "FBI", "id": "umc.cmc.another"}, {"id": "umc.cmc.fbi", "catalog": "itunes"}]

    def titles(show):
        assert show["title"] == url
        assert show["service_options"] == {"--lang": "en", "--catalog": "itunes"}
        return _episode_list({1: 2})

    def fail(show):
        raise RuntimeError(lapse)

    params = dict(
        existing_source={"title": url, "service_options": {"--lang": "en"}},
        search_fn=search,
        list_tracks_fn=lambda show, key: [],
        title_key_fn=_simple_title_key,
    )

    def probe(service, cached, listing):
        rows = availability.probe_service_availability_rows(
            service, {"title": "FBI"}, cached_row=cached, list_titles_fn=listing, force_tracks=True, **params
        )
        assert len(rows) == 1
        row = rows[0]
        assert (row["display_service"], row["name"], row["catalog"], row["url"]) == ("ITUNES", "iTunes", "itunes", url)
        return row

    managed = probe(svc, {"url": url, "status": "found"}, titles)
    assert managed["status"] == "found"
    failed = probe({**svc, "_needs_auth": lapse == "preflight"}, managed, fail)
    assert failed["status"] == ("error" if "503" in lapse else "needs_auth")
    assert probe(svc, failed, titles)["status"] == "found"
    expected_searches = 2 if lapse == "preflight" else 3
    assert searches == [("ATVP", "FBI")] * expected_searches


def test_managed_apple_series_classifies_both_offers_and_survives_search_outage():
    url = "umc.cmc.example"
    hit = {"title": "Example", "url": f"https://tv.apple.com/show/example/{url}"}

    def probe(search):
        return availability.probe_service_availability_rows(
            {"tag": "ATVP"},
            {"title": "Example"},
            existing_source={"title": url},
            search_fn=search,
            list_titles_fn=lambda show: _episode_list({1: 1}),
            list_tracks_fn=lambda show, key: [],
            title_key_fn=_simple_title_key,
        )

    rows = probe(lambda tag, query: [hit, {**hit, "catalog": "itunes"}])
    assert [(r["catalog"], r["url"]) for r in rows] == [("subscription", url), ("itunes", url)]

    def outage(tag, query):
        raise RuntimeError("503")

    (fallback,) = probe(outage)
    assert fallback["status"] == "found" and fallback["url"] == url and not fallback.get("catalog")


@pytest.mark.parametrize("managed", [False, True], ids=["unmanaged", "managed"])
def test_apple_expiry_discovers_new_catalog_and_reuses_only_matching_season_quality(managed):
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    svc = {"tag": "ATVP", "name": "Apple TV+"}
    offers = [{"title": "FBI", "id": "umc.cmc.fbi"}]
    show = {"service": "ATVP", "title": "umc.cmc.fbi"} if managed else None
    tracks = []

    def list_tracks(probe_show, key):
        catalog = probe_show["service_options"]["--catalog"]
        tracks.append((catalog, key))
        height = 2160 if catalog == "subscription" else 1080
        return _parts([{"height": height, "width": height * 16 // 9, "codec": "HEVC", "range": "SDR"}])

    params = dict(
        search_fn=lambda tag, query: offers,
        list_titles_fn=lambda probe_show: _episode_list(
            {1: 2, 2: 1} if probe_show["service_options"]["--catalog"] == "subscription" else {1: 2}
        ),
        list_tracks_fn=list_tracks,
        title_key_fn=_simple_title_key,
    )
    first = availability.probe_service_availability_rows(svc, {"title": "FBI"}, show=show, now=now, **params)
    assert tracks == [("subscription", "S01E02"), ("subscription", "S02E01")]
    offers.append({**offers[0], "catalog": "itunes"})
    cache = {"services": first, "service_signatures": {"ATVP": "same"}}
    expired = now + timedelta(hours=24)
    plan = availability.plan_availability_refresh([svc], {"ATVP": "same"}, cache, now=expired)
    tracks.clear()
    refreshed = availability.probe_series_availability(
        plan.to_probe,
        {"title": "FBI"},
        show=show,
        now=expired,
        cached_rows=plan.cached_rows_for_delta,
        force_tracks_by_service=plan.force_tracks_by_service,
        **params,
    )
    sub, owned = refreshed["services"]
    assert set(sub["seasons"]) == {"1", "2"} and set(owned["seasons"]) == {"1"}
    assert sub["seasons"]["1"]["quality"]["video"] == "2160p HEVC SDR"
    assert owned["seasons"]["1"]["quality"]["video"] == "1080p HEVC SDR"
    assert tracks == [("itunes", "S01E02")]

    # When the subscription lapses while the iTunes purchase remains, a forced refresh discovers iTunes.
    offers[:] = [offers[1]]
    forced_plan = availability.plan_availability_refresh(
        [svc], {"ATVP": "same"}, {"services": first, "service_signatures": {"ATVP": "same"}}, force_refresh=True
    )
    lapsed = availability.probe_series_availability(
        forced_plan.to_probe,
        {"title": "FBI"},
        show=show,
        now=expired,
        cached_rows=forced_plan.cached_rows_for_delta,
        force_tracks_by_service=forced_plan.force_tracks_by_service,
        **params,
    )
    assert [(r["status"], r.get("display_service"), r.get("catalog")) for r in lapsed["services"]] == [
        ("found", "ITUNES", "itunes")
    ]


@pytest.mark.parametrize("failed", ["subscription", "itunes"])
async def test_apple_partial_outage_keeps_the_failed_offer_and_updates_the_other(tmp_path, monkeypatch, failed):
    web, fake, password, app = _setup_delta_app(tmp_path, monkeypatch)
    offers = fake._catalogue.search_results[("ATVP", "FBI")]
    offers.append({**offers[0], "catalog": "subscription"})
    url = "/api/series/349422/availability?service=ATVP"
    async with TestClient(TestServer(app)) as client:
        await client.post("/api/login", json={"password": password}, headers={"X-DownStream": "1"})
        before = await (await client.get(url)).json()
        assert len(before["services"]) == 2
        original = fake._catalogue.list_titles

        def list_titles(service, title_id, **kwargs):
            if kwargs["options"]["service_params"]["catalog"] == failed:
                raise RuntimeError("Upstream 503 timeout")
            return original(service, title_id, **kwargs)

        monkeypatch.setattr(fake._catalogue, "list_titles", list_titles)
        fake._catalogue.titles[("ATVP", offers[0]["url"])] = _episode_list({1: 3})
        view = await (await client.get(url)).json()
        disk = web._read_availability_entry(web.AVAILABILITY_CACHE, "349422")
        assert disk is not None
        for rows in (view["services"], disk["services"]):
            assert {r["catalog"] for r in rows} == {"subscription", "itunes"}
            for row in rows:
                assert row["status"] == "found"
                assert row["seasons"]["1"]["episodes"] == (22 if row["catalog"] == failed else 3)
                assert ("503" in row["error"]) == (rows is view["services"] and row["catalog"] == failed)


def test_catalog_version_only_invalidates_apple_cache(tmp_path, monkeypatch):
    web = _reload_web(tmp_path, monkeypatch)
    args = ([{"tag": "ATVP"}, {"tag": "STAN"}], {"title": "FBI"}, {}, {}, {}, {})
    with monkeypatch.context() as before:
        before.setattr(web.sources, "display_services_for_adapter", lambda tag: ())
        _, old, legacy = web._availability_service_signatures(*args)
    _, current, compatible = web._availability_service_signatures(*args)
    assert old["STAN"] == current["STAN"]
    assert old["ATVP"] != current["ATVP"]
    assert compatible == legacy


def test_apple_cache_replaces_both_catalogs_together_and_rejects_stale_probes():
    now = datetime.now(timezone.utc)
    base = {"service": "ATVP", "status": "found", "probed_at": now.isoformat()}
    owned = {**base, "display_service": "ITUNES"}
    common = dict(
        current_tags=["ATVP"], service_signatures={"ATVP": "v1"}, full_probe_signature="v1", checked=now.isoformat()
    )
    for failure in ("needs_auth", "error", "not_found"):
        failed = {**base, "status": failure, "label": "Purchase", "name": "Apple TV+"}
        saved = availability.merge_availability_cache_entry(None, probed_rows=[failed], probe_started=1, **common)
        assert saved["services"] == [failed]

    entry = availability.merge_availability_cache_entry(None, probed_rows=[base, owned], probe_started=10, **common)
    plan = availability.plan_availability_refresh([{"tag": "ATVP"}], {"ATVP": "v1"}, entry, now=now)
    assert plan.kept_rows == {"ATVP": [base, owned]}
    forced = availability.plan_availability_refresh([{"tag": "ATVP"}], {"ATVP": "v2"}, entry, now=now)
    assert forced.force_tracks_by_service == {"ATVP": True}
    assert [r.get("display_service") for r in forced.cached_rows_for_delta["ATVP"]] == [None, "ITUNES"]
    assert all(r["seasons"] == {} for r in forced.cached_rows_for_delta["ATVP"])
    for stamp, expected in [(9, [base, owned]), (11, [owned])]:
        updated = availability.merge_availability_cache_entry(entry, probed_rows=[owned], probe_started=stamp, **common)
        assert updated["services"] == expected


def test_probe_service_per_season_track_delta_and_unattached_url_reuse():
    t0 = datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc)
    t_3d = t0 + timedelta(days=3)
    t_8d = t0 + timedelta(days=8)
    serie = {"tvdbId": 349422, "title": "FBI", "year": 2018}

    q_4k = availability.extract_season_quality(
        _parts([{"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 16000}]),
        ladder=FOUR_K_LADDER,
        generate_dv=False,
    )
    q_1080 = availability.extract_season_quality(
        _parts([{"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 8500}]),
        ladder=FOUR_K_LADDER,
        generate_dv=False,
    )
    # As the probe saves them, so that a missing sample is never why a season is probed again here.
    for saved in (q_4k, q_1080):
        saved["sample_parts"] = [{"video": saved["tracks"], "audio": [], "subtitles": []}]

    cached_row = {
        "service": "STAN",
        "name": "Stan",
        "status": "found",
        "configured": False,
        "url": "https://stan.com.au/show/fbi",
        "source_url": "",
        "probed_at": t0.isoformat(),
        "title": "FBI",
        "entitlement": "Episodes available",
        "label": "2018 · Purchase",
        "channel": "",
        "error": "",
        "candidates": [{"id": "stan-1", "title": "FBI", "url": "https://stan.com.au/show/fbi"}],
        "seasons": {
            # Unchanged -> should reuse quality & keep t0 quality_probed_at
            "1": {"episodes": 5, "sample_episode": "S01E05", "quality": q_4k, "quality_probed_at": t0.isoformat()},
            # Episode count changes (5 -> 6) -> must re-probe tracks
            "2": {"episodes": 5, "sample_episode": "S02E05", "quality": q_1080, "quality_probed_at": t0.isoformat()},
            # Same count (3) but representative episode changes (S03E03 -> S03E04) -> must re-probe tracks
            "3": {"episodes": 3, "sample_episode": "S03E03", "quality": q_1080, "quality_probed_at": t0.isoformat()},
            # Previously null quality -> must re-probe tracks
            "4": {"episodes": 2, "sample_episode": "S04E02", "quality": None},
            # Quality older than 7d (stamped 6 days before t0 -> 9d old at t_3d) -> must re-probe tracks
            "5": {
                "episodes": 2,
                "sample_episode": "S05E02",
                "quality": q_1080,
                "quality_probed_at": (t0 - timedelta(days=6)).isoformat(),
            },
            # Episode count changes (2 -> 3) while representative episode stays identical (S07E05) -> must re-probe tracks
            "7": {"episodes": 2, "sample_episode": "S07E05", "quality": q_1080, "quality_probed_at": t0.isoformat()},
        },
    }

    search_calls: list[tuple[str, str]] = []
    track_calls: list[str] = []

    def search_fn(tag: str, q: str) -> list[dict[str, Any]]:
        search_calls.append((tag, q))
        return [{"id": "stan-1", "title": "FBI", "url": "https://stan.com.au/show/fbi", "label": "2018 · Purchase"}]

    def list_titles_fn(ps: dict[str, Any]) -> list[dict[str, Any]]:
        assert ps["title"] == "https://stan.com.au/show/fbi"
        return [
            *_episode_list({1: 5, 2: 6, 4: 2, 5: 2, 6: 1}),  # S6 is brand new
            {"type": "episode", "season": 3, "number": 1},
            {"type": "episode", "season": 3, "number": 2},
            {"type": "episode", "season": 3, "number": 4},  # 3 episodes, max is E04
            {"type": "episode", "season": 7, "number": 1},
            {"type": "episode", "season": 7, "number": 2},
            {"type": "episode", "season": 7, "number": 5},  # 3 episodes, max still E05
        ]

    def list_tracks_fn(ps: dict[str, Any], rep_key: str) -> list[dict[str, Any]]:
        track_calls.append(rep_key)
        return _parts([{"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 9000}])

    # 1. Delta probe at t_3d skips search_fn and skips list_tracks for S1 only.
    row = availability.probe_service_availability(
        {"tag": "STAN", "name": "Stan"},
        serie,
        ladder=FOUR_K_LADDER,
        search_fn=search_fn,
        list_titles_fn=list_titles_fn,
        list_tracks_fn=list_tracks_fn,
        title_key_fn=_simple_title_key,
        cached_row=cached_row,
        cached_checked=t0.isoformat(),
        force_tracks=False,
        now=t_3d,
    )
    assert search_calls == []
    assert track_calls == ["S02E06", "S03E04", "S04E02", "S05E02", "S06E01", "S07E05"]
    assert row["label"] == "2018 · Purchase"
    assert row["entitlement"] == "Episodes available"
    assert row["seasons"]["1"]["episode_titles"] == [f"Ep {n}" for n in range(1, 6)]
    assert row["seasons"]["3"]["episode_titles"] == []
    assert row["seasons"]["1"]["quality"]["video"] == "2160p HEVC DV"
    assert row["seasons"]["1"]["quality_probed_at"] == t0.isoformat()
    assert row["seasons"]["6"]["quality_probed_at"] == t_3d.isoformat()

    # 2. At t_8d (>7d past t0), S1's quality TTL expires and list_tracks runs for S1 too.
    track_calls.clear()
    row_expired = availability.probe_service_availability(
        {"tag": "STAN", "name": "Stan"},
        serie,
        ladder=FOUR_K_LADDER,
        search_fn=search_fn,
        list_titles_fn=lambda ps: _episode_list({1: 5}),
        list_tracks_fn=list_tracks_fn,
        title_key_fn=_simple_title_key,
        cached_row=row,
        cached_checked=t_3d.isoformat(),
        force_tracks=False,
        now=t_8d,
    )
    assert track_calls == ["S01E05"]
    assert row_expired["seasons"]["1"]["quality_probed_at"] == t_8d.isoformat()

    # 3. Cached URL returning non-auth error or empty falls back to search_fn + list_titles_fn.
    fallback_searches: list[str] = []
    fallback_urls: list[str] = []

    def fallback_search(tag: str, q: str) -> list[dict[str, Any]]:
        fallback_searches.append(q)
        return [{"id": "stan-new", "title": "FBI", "url": "https://stan.com.au/show/fbi-new"}]

    def fallback_titles(ps: dict[str, Any]) -> list[dict[str, Any]]:
        fallback_urls.append(ps["title"])
        if ps["title"] == "https://stan.com.au/show/fbi":
            raise RuntimeError("404 moved")
        return _episode_list({1: 5})

    track_calls.clear()
    row_fb = availability.probe_service_availability(
        {"tag": "STAN", "name": "Stan"},
        serie,
        ladder=FOUR_K_LADDER,
        search_fn=fallback_search,
        list_titles_fn=fallback_titles,
        list_tracks_fn=list_tracks_fn,
        title_key_fn=_simple_title_key,
        cached_row=cached_row,
        cached_checked=t0.isoformat(),
        force_tracks=False,
        now=t_3d,
    )
    assert fallback_searches == ["FBI"]
    assert fallback_urls == ["https://stan.com.au/show/fbi", "https://stan.com.au/show/fbi-new"]
    assert row_fb["url"] == "https://stan.com.au/show/fbi-new"
    # URL changed, so cached S1 quality is NOT reused even though episode count matches.
    assert track_calls == ["S01E05"]

    # 4. Cached URL returning empty list also falls back to search_fn.
    fallback_searches.clear()
    fallback_urls.clear()
    row_empty_fb = availability.probe_service_availability(
        {"tag": "STAN", "name": "Stan"},
        serie,
        ladder=FOUR_K_LADDER,
        search_fn=fallback_search,
        list_titles_fn=lambda ps: (
            fallback_urls.append(ps["title"])
            or ([] if ps["title"] == "https://stan.com.au/show/fbi" else _episode_list({1: 5}))
        ),
        list_tracks_fn=list_tracks_fn,
        title_key_fn=_simple_title_key,
        cached_row=cached_row,
        cached_checked=t0.isoformat(),
        force_tracks=False,
        now=t_3d,
    )
    assert fallback_searches == ["FBI"]
    assert row_empty_fb["url"] == "https://stan.com.au/show/fbi-new"

    # 5. Cached URL raising an auth error immediately returns needs_auth without calling search_fn.
    fallback_searches.clear()
    row_auth_fail = availability.probe_service_availability(
        {"tag": "STAN", "name": "Stan"},
        serie,
        ladder=FOUR_K_LADDER,
        search_fn=fallback_search,
        list_titles_fn=lambda ps: (_ for _ in ()).throw(EngineError(APIErrorCode.AUTH_FAILED, "Cookies expired")),
        list_tracks_fn=list_tracks_fn,
        title_key_fn=_simple_title_key,
        cached_row=cached_row,
        cached_checked=t0.isoformat(),
        force_tracks=False,
        now=t_3d,
    )
    assert row_auth_fail["status"] == "needs_auth"
    assert fallback_searches == []

    # 6. Cached URL raising non-auth error + fallback search finding no match returns status="error" (not "not_found").
    row_transient_no_match = availability.probe_service_availability(
        {"tag": "STAN", "name": "Stan"},
        serie,
        ladder=FOUR_K_LADDER,
        search_fn=lambda tag, q: [],
        list_titles_fn=lambda ps: (_ for _ in ()).throw(RuntimeError("Upstream 503")),
        list_tracks_fn=list_tracks_fn,
        title_key_fn=_simple_title_key,
        cached_row=cached_row,
        cached_checked=t0.isoformat(),
        force_tracks=False,
        now=t_3d,
    )
    assert row_transient_no_match["status"] == "error"
    assert "Upstream 503" in row_transient_no_match["error"]

    # 7. Non-auth list_tracks error on a changed sample preserves prior quality for display but keeps it eligible for retry.
    row_track_err = availability.probe_service_availability(
        {"tag": "STAN", "name": "Stan"},
        serie,
        ladder=FOUR_K_LADDER,
        search_fn=search_fn,
        list_titles_fn=lambda ps: _episode_list({1: 6}),
        list_tracks_fn=lambda ps, ep: (_ for _ in ()).throw(RuntimeError("Manifest timeout")),
        title_key_fn=_simple_title_key,
        cached_row=row,
        cached_checked=t_3d.isoformat(),
        force_tracks=False,
        now=t_3d + timedelta(days=1),
    )
    assert row_track_err["status"] == "found"
    assert row_track_err["seasons"]["1"]["episodes"] == 6
    assert row_track_err["seasons"]["1"]["sample_episode"] == "S01E06"
    assert row_track_err["seasons"]["1"]["quality"]["video"] == "2160p HEVC DV"
    assert row_track_err["seasons"]["1"]["quality_stale"] is True

    # Next delta refresh (still within 7d TTL and same S01E06) MUST retry list_tracks and clear quality_stale.
    track_calls.clear()
    row_track_recovered = availability.probe_service_availability(
        {"tag": "STAN", "name": "Stan"},
        serie,
        ladder=FOUR_K_LADDER,
        search_fn=search_fn,
        list_titles_fn=lambda ps: _episode_list({1: 6}),
        list_tracks_fn=list_tracks_fn,
        title_key_fn=_simple_title_key,
        cached_row=row_track_err,
        cached_checked=(t_3d + timedelta(days=1)).isoformat(),
        force_tracks=False,
        now=t_3d + timedelta(days=2),
    )
    assert track_calls == ["S01E06"]
    assert row_track_recovered["seasons"]["1"]["quality"]["video"] == "1080p AVC SDR"
    assert "quality_stale" not in row_track_recovered["seasons"]["1"]


def test_merge_availability_cache_entry_concurrent_disjoint_and_stale_rejection():
    t1 = 1_000_000
    t2 = 2_000_000
    t3 = 3_000_000
    now_ns = 4_000_000
    c1 = "2026-06-01T10:00:00+00:00"
    c2 = "2026-06-01T11:00:00+00:00"
    c3 = "2026-06-01T12:00:00+00:00"

    base = availability.merge_availability_cache_entry(
        None,
        probed_rows=[
            {"service": "ATVP", "status": "found", "probed_at": c1, "seasons": {"1": {"episodes": 5}}},
            {"service": "STAN", "status": "found", "probed_at": c1, "seasons": {"1": {"episodes": 5}}},
        ],
        current_tags=["ATVP", "STAN"],
        service_signatures={"ATVP": "sigA1", "STAN": "sigS1"},
        full_probe_signature="full-1",
        probe_started=t1,
        checked=c1,
        now_ns=now_ns,
    )
    assert base["probe_signature"] == "full-1"
    assert base["service_probe_started"] == {"ATVP": t1, "STAN": t1}

    # Probe B (started t3) finishes first and updates ATVP.
    after_b = availability.merge_availability_cache_entry(
        base,
        probed_rows=[{"service": "ATVP", "status": "found", "probed_at": c3, "seasons": {"1": {"episodes": 8}}}],
        kept_rows={"STAN": base["services"][1]},
        current_tags=["ATVP", "STAN"],
        service_signatures={"ATVP": "sigA1", "STAN": "sigS1"},
        full_probe_signature="full-1",
        probe_started=t3,
        checked=c3,
        now_ns=now_ns,
    )

    # Probe A (started earlier at t2) finishes second for disjoint service STAN: must keep ATVP@t3 AND accept STAN@t2.
    after_a = availability.merge_availability_cache_entry(
        after_b,
        probed_rows=[{"service": "STAN", "status": "found", "probed_at": c2, "seasons": {"1": {"episodes": 9}}}],
        kept_rows={"ATVP": base["services"][0]},
        current_tags=["ATVP", "STAN"],
        service_signatures={"ATVP": "sigA1", "STAN": "sigS1"},
        full_probe_signature="full-1",
        probe_started=t2,
        checked=c2,
        now_ns=now_ns,
    )
    by_svc = {row["service"]: row for row in after_a["services"]}
    assert by_svc["ATVP"]["seasons"]["1"]["episodes"] == 8
    assert by_svc["STAN"]["seasons"]["1"]["episodes"] == 9
    assert after_a["service_probe_started"] == {"ATVP": t3, "STAN": t2}
    assert after_a["probe_signature"] == "full-1"

    # Older-started probe (t2) for ATVP cannot overwrite ATVP@t3.
    after_stale = availability.merge_availability_cache_entry(
        after_a,
        probed_rows=[{"service": "ATVP", "status": "found", "probed_at": c2, "seasons": {"1": {"episodes": 1}}}],
        kept_rows={},
        current_tags=["ATVP", "STAN"],
        service_signatures={"ATVP": "sigA1", "STAN": "sigS1"},
        full_probe_signature="full-1",
        probe_started=t2,
        checked=c2,
        now_ns=now_ns,
    )
    by_svc_after_stale = {row["service"]: row for row in after_stale["services"]}
    assert by_svc_after_stale["ATVP"]["seasons"]["1"]["episodes"] == 8
    assert after_stale["service_probe_started"]["ATVP"] == t3

    # Removing STAN drops STAN from services, service_signatures, and service_probe_started.
    pruned = availability.merge_availability_cache_entry(
        after_a,
        probed_rows=[],
        kept_rows={"ATVP": by_svc["ATVP"]},
        current_tags=["ATVP"],
        service_signatures={"ATVP": "sigA1"},
        full_probe_signature="full-atvp-only",
        probe_started=0,
        checked=c3,
        now_ns=now_ns,
    )
    assert pruned["configured_services"] == ["ATVP"]
    assert [row["service"] for row in pruned["services"]] == ["ATVP"]
    assert pruned["service_signatures"] == {"ATVP": "sigA1"}
    assert pruned["service_probe_started"] == {"ATVP": t3}
    assert pruned["probe_signature"] == "full-atvp-only"

    # Legacy entry without service_probe_started falls back to top-level probe_started when rejecting older probes.
    legacy_existing = {
        "checked": c3,
        "probe_started": t3,
        "probe_signature": "full-1",
        "configured_services": ["ATVP"],
        "services": [{"service": "ATVP", "status": "found", "seasons": {"1": {"episodes": 8}}}],
    }
    legacy_rejected = availability.merge_availability_cache_entry(
        legacy_existing,
        probed_rows=[{"service": "ATVP", "status": "found", "probed_at": c2, "seasons": {"1": {"episodes": 1}}}],
        kept_rows={},
        current_tags=["ATVP"],
        service_signatures={"ATVP": "sigA1"},
        full_probe_signature="full-1",
        probe_started=t2,
        checked=c2,
        now_ns=now_ns,
    )
    assert legacy_rejected["services"][0]["seasons"]["1"]["episodes"] == 8
    assert legacy_rejected["services"][0]["probed_at"] == c3

    # Older request (t2) cannot delete NF added by a newer request (t3), nor resurrect removed STAN.
    with_nf = availability.merge_availability_cache_entry(
        after_a,
        probed_rows=[{"service": "NF", "status": "found", "probed_at": c3, "seasons": {"1": {"episodes": 4}}}],
        kept_rows={"ATVP": by_svc["ATVP"], "STAN": by_svc["STAN"]},
        current_tags=["ATVP", "NF", "STAN"],
        service_signatures={"ATVP": "sigA1", "NF": "sigN1", "STAN": "sigS1"},
        full_probe_signature="full-with-nf",
        probe_started=t3,
        checked=c3,
        membership_started=t3,
        now_ns=now_ns,
    )
    older_without_nf = availability.merge_availability_cache_entry(
        with_nf,
        probed_rows=[{"service": "STAN", "status": "found", "probed_at": c2, "seasons": {"1": {"episodes": 12}}}],
        kept_rows={"ATVP": by_svc["ATVP"]},
        current_tags=["ATVP", "STAN"],
        service_signatures={"ATVP": "sigA1", "STAN": "sigS1"},
        full_probe_signature="full-1",
        probe_started=t2 + 100,
        checked=c2,
        membership_started=t2 + 100,
        now_ns=now_ns,
    )
    assert older_without_nf["configured_services"] == ["ATVP", "NF", "STAN"]
    older_by_svc = {row["service"]: row for row in older_without_nf["services"]}
    assert older_by_svc["NF"]["seasons"]["1"]["episodes"] == 4
    assert older_by_svc["STAN"]["seasons"]["1"]["episodes"] == 12

    pruned_newer = availability.merge_availability_cache_entry(
        with_nf,
        probed_rows=[],
        kept_rows={"ATVP": by_svc["ATVP"]},
        current_tags=["ATVP"],
        service_signatures={"ATVP": "sigA1"},
        full_probe_signature="full-atvp-only",
        probe_started=0,
        checked=c3,
        membership_started=t3 + 100,
        now_ns=now_ns,
    )
    older_trying_to_resurrect = availability.merge_availability_cache_entry(
        pruned_newer,
        probed_rows=[{"service": "STAN", "status": "found", "probed_at": c2, "seasons": {"1": {"episodes": 15}}}],
        kept_rows={"ATVP": by_svc["ATVP"]},
        current_tags=["ATVP", "STAN"],
        service_signatures={"ATVP": "sigA1", "STAN": "sigS1"},
        full_probe_signature="full-1",
        probe_started=t3,
        checked=c2,
        membership_started=t3,
        now_ns=now_ns,
    )
    assert older_trying_to_resurrect["configured_services"] == ["ATVP"]
    assert [row["service"] for row in older_trying_to_resurrect["services"]] == ["ATVP"]

    # Cold-cache concurrent targeted refreshes: ATVP finishes first (t3), earlier STAN (t2) finishes second -> both kept!
    cold_atvp = availability.merge_availability_cache_entry(
        None,
        probed_rows=[{"service": "ATVP", "status": "found", "probed_at": c3, "seasons": {"1": {"episodes": 6}}}],
        kept_rows={},
        current_tags=["ATVP", "STAN"],
        service_signatures={"ATVP": "sigA1", "STAN": "sigS1"},
        full_probe_signature="full-1",
        probe_started=t3,
        checked=c3,
        membership_started=t3,
        now_ns=now_ns,
    )
    assert cold_atvp["configured_services"] == ["ATVP", "STAN"]
    cold_both = availability.merge_availability_cache_entry(
        cold_atvp,
        probed_rows=[{"service": "STAN", "status": "found", "probed_at": c2, "seasons": {"1": {"episodes": 7}}}],
        kept_rows={},
        current_tags=["ATVP", "STAN"],
        service_signatures={"ATVP": "sigA1", "STAN": "sigS1"},
        full_probe_signature="full-1",
        probe_started=t2,
        checked=c2,
        membership_started=t2,
        now_ns=now_ns,
    )
    cold_by_svc = {row["service"]: row for row in cold_both["services"]}
    assert set(cold_by_svc) == {"ATVP", "STAN"}
    assert cold_by_svc["ATVP"]["seasons"]["1"]["episodes"] == 6
    assert cold_by_svc["STAN"]["seasons"]["1"]["episodes"] == 7

    # Newer observed_membership from a cache hit prevents an older probe from resurrecting a removed service.
    after_cache_hit_obs = availability.merge_availability_cache_entry(
        None,
        probed_rows=[{"service": "STAN", "status": "found", "probed_at": c2, "seasons": {"1": {"episodes": 5}}}],
        kept_rows={"ATVP": by_svc["ATVP"]},
        current_tags=["ATVP", "STAN"],
        service_signatures={"ATVP": "sigA1", "STAN": "sigS1"},
        full_probe_signature="full-1",
        probe_started=t2,
        checked=c2,
        membership_started=t2,
        observed_membership=(t3, ["ATVP"]),
        now_ns=now_ns,
    )
    assert after_cache_hit_obs["configured_services"] == ["ATVP"]
    assert [row["service"] for row in after_cache_hit_obs["services"]] == ["ATVP"]

    # Transient provider error on a previously found service with the same signature preserves cached found data.
    after_transient_err = availability.merge_availability_cache_entry(
        after_a,
        probed_rows=[{"service": "STAN", "status": "error", "error": "Upstream 503", "probed_at": c3, "seasons": {}}],
        kept_rows={"ATVP": by_svc["ATVP"]},
        current_tags=["ATVP", "STAN"],
        service_signatures={"ATVP": "sigA1", "STAN": "sigS1"},
        full_probe_signature="full-1",
        probe_started=t3 + 100,
        checked=c3,
        membership_started=t3 + 100,
        now_ns=now_ns,
    )
    err_by_svc = {row["service"]: row for row in after_transient_err["services"]}
    assert err_by_svc["STAN"]["status"] == "found"
    assert err_by_svc["STAN"]["seasons"]["1"]["episodes"] == 9

    # Backdated entry.checked: refreshing STAN preserves ATVP's older effective age before advancing checked.
    backdated_existing = {
        **after_a,
        "checked": "2026-05-30T10:00:00+00:00",
    }
    after_backdated_stan = availability.merge_availability_cache_entry(
        backdated_existing,
        probed_rows=[{"service": "STAN", "status": "found", "probed_at": c3, "seasons": {"1": {"episodes": 10}}}],
        kept_rows={"ATVP": by_svc["ATVP"]},
        current_tags=["ATVP", "STAN"],
        service_signatures={"ATVP": "sigA1", "STAN": "sigS1"},
        full_probe_signature="full-1",
        probe_started=t3 + 50,
        checked=c3,
        membership_started=t3 + 50,
        now_ns=now_ns,
    )
    backdated_by_svc = {row["service"]: row for row in after_backdated_stan["services"]}
    assert after_backdated_stan["checked"] == c3
    assert backdated_by_svc["STAN"]["probed_at"] == c3
    assert backdated_by_svc["ATVP"]["probed_at"] == "2026-05-30T10:00:00+00:00"


def test_plan_availability_refresh_handles_needs_auth_revalidation_and_timestamps():
    now = datetime(2026, 6, 2, 12, 0, 0, tzinfo=timezone.utc)
    # Z suffix and naive ISO timestamps are both parsed as UTC, and effective timestamp picks min.
    assert availability._parse_utc_timestamp("2026-06-02T10:00:00Z") == datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
    assert availability._parse_utc_timestamp("2026-06-02T10:00:00") == datetime(2026, 6, 2, 10, 0, tzinfo=timezone.utc)
    assert availability._effective_timestamp("2026-06-02T11:00:00Z", "2026-06-01T10:00:00+00:00") == datetime(
        2026, 6, 1, 10, 0, tzinfo=timezone.utc
    )

    cached_entry = {
        "checked": "2026-06-02T10:00:00Z",
        "service_signatures": {"ATVP": "sigA", "STAN": "sigS"},
        "services": [
            {"service": "ATVP", "status": "needs_auth", "probed_at": "2026-06-02T10:00:00Z"},
            {"service": "STAN", "status": "found", "probed_at": "2026-06-02T10:00:00Z"},
        ],
    }
    plan = availability.plan_availability_refresh(
        [{"tag": "ATVP"}, {"tag": "STAN"}],
        {"ATVP": "sigA", "STAN": "sigS"},
        cached_entry,
        auth_status={"ATVP": {"state": "validated", "validated_at": "2026-06-02T11:00:00Z"}},
        now=now,
    )
    assert [s["tag"] for s in plan.to_probe] == ["ATVP"]
    assert plan.force_tracks_by_service == {"ATVP": True}
    assert set(plan.kept_rows) == {"STAN"}
    assert plan.is_cache_hit is False

    # Legacy cache with a fresh checked timestamp but a non-matching probe_signature forces full re-probe of all services.
    stale_legacy_plan = availability.plan_availability_refresh(
        [{"tag": "ATVP"}, {"tag": "STAN"}],
        {"ATVP": "sigA", "STAN": "sigS"},
        {
            "checked": now.isoformat(),
            "probe_signature": "stale-legacy-sig",
            "services": [
                {"service": "ATVP", "status": "found"},
                {"service": "STAN", "status": "found"},
            ],
        },
        now=now,
        probe_signature="full-current",
        legacy_probe_signature="full-legacy",
    )
    assert [s["tag"] for s in stale_legacy_plan.to_probe] == ["ATVP", "STAN"]
    assert stale_legacy_plan.force_tracks_by_service == {"ATVP": True, "STAN": True}
    assert stale_legacy_plan.kept_rows == {}


async def test_availability_delta_merge_add_change_remove_and_targeted_service_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod, fake, password, app = _setup_delta_app(
        tmp_path,
        monkeypatch,
        show_cfg={
            "service": "STAN",
            "title": "https://www.stan.com.au/watch/fbi",
            "sources": [
                {"service": "STAN", "title": "https://www.stan.com.au/watch/fbi"},
                {"service": "ATVP", "title": "https://tv.apple.com/show/fbi"},
            ],
        },
    )

    async with TestClient(TestServer(app)) as client:
        assert (
            await client.post("/api/login", json={"password": password}, headers={"X-DownStream": "1"})
        ).status == 200

        passive = "/api/series/349422/availability?cached=1"
        cold = await client.get(passive)
        assert cold.status == 200 and (await cold.json())["services"] == []
        assert not any(_calls_for_service(fake, tag) for tag in ("ATVP", "BINGE", "PMTP", "STAN"))
        assert not web_mod.AVAILABILITY_CACHE.exists()
        assert (await client.get(passive + "&refresh=1")).status == 400

        # 1. Cold probe populates all 4 services with per-service signatures & timestamps.
        r1 = await client.get("/api/series/349422/availability")
        assert r1.status == 200 and (await r1.json())["cached"] is False
        cache_entry = web_mod._read_availability_entry(web_mod.AVAILABILITY_CACHE, "349422")
        assert cache_entry is not None
        assert set(cache_entry["service_signatures"]) == {"ATVP", "BINGE", "PMTP", "STAN"}
        assert set(cache_entry["service_probe_started"]) == {"ATVP", "BINGE", "PMTP", "STAN"}

        # 2. Adding newly configured service NF probes ONLY NF (0 calls to ATVP/PMTP/BINGE/STAN).
        fake.calls.clear()
        fake._catalogue.services.append(
            {"tag": "NF", "url": "https://www.netflix.com", "has_search": True, "auth_methods": ["cookies"]}
        )
        fake._catalogue.search_results[("NF", "FBI")] = [
            {"id": "nf-fbi", "title": "FBI", "url": "https://www.netflix.com/title/fbi"}
        ]
        fake._catalogue.titles[("NF", "https://www.netflix.com/title/fbi")] = _episode_list({1: 10})
        fake._catalogue.tracks[("NF", "https://www.netflix.com/title/fbi")] = {
            "episodes": _parts([{"height": 1080, "width": 1920, "codec": "AVC", "range": "SDR", "bitrate": 7500}])
        }
        (tmp_path / "cookies" / "NF.txt").write_text(
            "# Netscape HTTP Cookie File\n.netflix.com\tTRUE\t/\tTRUE\t0\tsession\tok\n",
            encoding="utf-8",
        )
        r_add = await client.get("/api/series/349422/availability")
        assert r_add.status == 200
        d_add = await r_add.json()
        assert d_add["cached"] is False
        assert "NF" in d_add["configured_services"]
        nf_row = next(row for row in d_add["services"] if row["service"] == "NF")
        assert nf_row["seasons"]["1"]["quality"]["video"] == "1080p AVC SDR"
        assert len(_calls_for_service(fake, "NF")) > 0
        for unchanged in ("ATVP", "PMTP", "BINGE", "STAN"):
            assert _calls_for_service(fake, unchanged) == []

        # 3. Changing STAN's attached URL probes ONLY STAN (0 calls to ATVP/PMTP/BINGE/NF).
        fake.calls.clear()
        fake._catalogue.titles[("STAN", "https://www.stan.com.au/watch/fbi-v2")] = _episode_list({1: 22})
        fake._catalogue.tracks[("STAN", "https://www.stan.com.au/watch/fbi-v2")] = {
            "episodes": _parts([{"height": 2160, "width": 3840, "codec": "HEVC", "range": "DV", "bitrate": 16000}])
        }
        cfg = web_mod.read_config()
        cfg["series"][349422]["title"] = "https://www.stan.com.au/watch/fbi-v2"
        cfg["series"][349422]["sources"][0]["title"] = "https://www.stan.com.au/watch/fbi-v2"
        web_mod.write_config(cfg)
        cached = await client.get(passive)
        assert {row["service"] for row in (await cached.json())["services"]} == {"ATVP", "BINGE", "PMTP", "NF"}
        assert not any(_calls_for_service(fake, tag) for tag in ("ATVP", "BINGE", "PMTP", "STAN", "NF"))
        r_url = await client.get("/api/series/349422/availability")
        assert r_url.status == 200
        d_url = await r_url.json()
        assert d_url["cached"] is False
        stan_url_row = next(row for row in d_url["services"] if row["service"] == "STAN")
        assert stan_url_row["seasons"]["1"]["quality"]["video"] == "2160p HEVC DV"
        assert len(_calls_for_service(fake, "STAN")) > 0
        for unchanged in ("ATVP", "PMTP", "BINGE", "NF"):
            assert _calls_for_service(fake, unchanged) == []

        # 4. Changing STAN's options probes ONLY STAN.
        fake.calls.clear()
        cfg = web_mod.read_config()
        cfg["series"][349422]["sources"][0]["service_options"] = {"--quality": "uhd"}
        web_mod.write_config(cfg)
        r_opts = await client.get("/api/series/349422/availability")
        assert r_opts.status == 200 and (await r_opts.json())["cached"] is False
        assert len(_calls_for_service(fake, "STAN")) > 0
        for unchanged in ("ATVP", "PMTP", "BINGE", "NF"):
            assert _calls_for_service(fake, unchanged) == []

        # 5. Updating PMTP's cookies probes ONLY PMTP.
        fake.calls.clear()
        (tmp_path / "cookies" / "PMTP.txt").write_text(
            "# Netscape HTTP Cookie File\n.paramountplus.com\tTRUE\t/\tTRUE\t0\tsession\tv2\n"
            ".paramountplus.com\tTRUE\t/\tTRUE\t0\textra\t1\n",
            encoding="utf-8",
        )
        r_ck = await client.get("/api/series/349422/availability")
        assert r_ck.status == 200 and (await r_ck.json())["cached"] is False
        assert len(_calls_for_service(fake, "PMTP")) > 0
        for unchanged in ("ATVP", "BINGE", "STAN", "NF"):
            assert _calls_for_service(fake, unchanged) == []

        # 6. Removing NF prunes cache with 0 network calls and cached=True.
        fake.calls.clear()
        (tmp_path / "cookies" / "NF.txt").unlink()
        r_rm = await client.get("/api/series/349422/availability")
        assert r_rm.status == 200
        d_rm = await r_rm.json()
        assert d_rm["cached"] is True
        assert "NF" not in d_rm["configured_services"]
        assert all(row["service"] != "NF" for row in d_rm["services"])
        assert _probe_call_count(fake) == 0
        pruned_cache = web_mod._read_availability_entry(web_mod.AVAILABILITY_CACHE, "349422")
        assert pruned_cache is not None
        assert "NF" not in pruned_cache["configured_services"]
        assert "NF" not in pruned_cache["service_signatures"]

        # 7. Targeted ?service=stan (case-insensitive) probes ONLY STAN in delta mode (reuses tracks, skips list_tracks).
        fake.calls.clear()
        r_one = await client.get("/api/series/349422/availability?service=stan")
        assert r_one.status == 200
        d_one = await r_one.json()
        assert d_one["cached"] is False
        stan_calls = _calls_for_service(fake, "STAN")
        assert [c[0] for c in stan_calls] == ["catalogue.list_titles"]
        for untouched in ("ATVP", "PMTP", "BINGE"):
            assert _calls_for_service(fake, untouched) == []

        # 8. Targeted ?service=STAN&refresh=1 forces list_tracks on STAN ONLY.
        fake.calls.clear()
        r_one_force = await client.get("/api/series/349422/availability?service=STAN&refresh=1")
        assert r_one_force.status == 200 and (await r_one_force.json())["cached"] is False
        stan_force_calls = _calls_for_service(fake, "STAN")
        assert "catalogue.list_titles" in [c[0] for c in stan_force_calls]
        assert "catalogue.list_tracks" in [c[0] for c in stan_force_calls]
        for untouched in ("ATVP", "PMTP", "BINGE"):
            assert _calls_for_service(fake, untouched) == []

        # 9. ?refresh=1 forces full re-probe (titles + tracks) of ALL services.
        fake.calls.clear()
        r_all_force = await client.get("/api/series/349422/availability?refresh=1")
        assert r_all_force.status == 200 and (await r_all_force.json())["cached"] is False
        for tag in ("ATVP", "PMTP", "BINGE", "STAN"):
            kinds = [c[0] for c in _calls_for_service(fake, tag)]
            assert "catalogue.list_titles" in kinds
            assert "catalogue.list_tracks" in kinds

        # 10. Invalid or unconfigured ?service= and malformed ?refresh= return 400.
        assert (await client.get("/api/series/349422/availability?service=")).status == 400
        assert (await client.get("/api/series/349422/availability?service=BAD%20TAG!")).status == 400
        assert (await client.get("/api/series/349422/availability?service=UNKNOWN")).status == 400
        assert (await client.get("/api/series/349422/availability?refresh=maybe")).status == 400
        assert (await client.get("/api/series/349422/availability?refresh=   ")).status == 400

        # 11. Routine download advancing validated_at on an already-validated service does NOT bust cache.
        fake.calls.clear()
        orig_auth = web_mod.authentication_status
        monkeypatch.setattr(
            web_mod,
            "authentication_status",
            lambda cards, svcs, main_svcs=None: {
                **orig_auth(cards, svcs, main_svcs),
                "STAN": {
                    "state": "validated",
                    "validated_at": datetime.now(timezone.utc).isoformat(),
                    "observed_at": datetime.now(timezone.utc).isoformat(),
                    "needs_user_action": False,
                },
            },
        )
        # First call establishes validated state in cache signature; second call with newer validated_at hits cache.
        assert (await client.get("/api/series/349422/availability")).status == 200
        fake.calls.clear()
        monkeypatch.setattr(
            web_mod,
            "authentication_status",
            lambda cards, svcs, main_svcs=None: {
                **orig_auth(cards, svcs, main_svcs),
                "STAN": {
                    "state": "validated",
                    "validated_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                    "observed_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                    "needs_user_action": False,
                },
            },
        )
        r_after_dl = await client.get("/api/series/349422/availability")
        assert r_after_dl.status == 200
        assert (await r_after_dl.json())["cached"] is True
        assert _probe_call_count(fake) == 0


async def test_availability_partial_cache_convergence_and_legacy_cache_compatibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod, fake, password, app = _setup_delta_app(tmp_path, monkeypatch)

    async with TestClient(TestServer(app)) as client:
        assert (
            await client.post("/api/login", json={"password": password}, headers={"X-DownStream": "1"})
        ).status == 200

        # 1. Cold cache + ?service=STAN probes ONLY STAN and writes a partial cache (probe_signature == "").
        r_partial = await client.get("/api/series/349422/availability?service=STAN")
        assert r_partial.status == 200
        d_partial = await r_partial.json()
        assert d_partial["cached"] is False
        assert [row["service"] for row in d_partial["services"]] == ["STAN"]
        assert len(_calls_for_service(fake, "STAN")) > 0
        for other in ("ATVP", "PMTP", "BINGE"):
            assert _calls_for_service(fake, other) == []
        partial_disk = web_mod._read_availability_entry(web_mod.AVAILABILITY_CACHE, "349422")
        assert partial_disk is not None
        assert partial_disk["configured_services"] == ["ATVP", "BINGE", "PMTP", "STAN"]
        assert [row["service"] for row in partial_disk["services"]] == ["STAN"]
        assert partial_disk["probe_signature"] == ""

        # 2. Subsequent full GET keeps STAN (0 calls to STAN) and probes only ATVP/PMTP/BINGE, converging to full cache.
        fake.calls.clear()
        r_full = await client.get("/api/series/349422/availability")
        assert r_full.status == 200
        d_full = await r_full.json()
        assert d_full["cached"] is False
        assert _calls_for_service(fake, "STAN") == []
        for missing in ("ATVP", "PMTP", "BINGE"):
            assert len(_calls_for_service(fake, missing)) > 0
        converged = web_mod._read_availability_entry(web_mod.AVAILABILITY_CACHE, "349422")
        assert converged is not None
        assert converged["configured_services"] == ["ATVP", "BINGE", "PMTP", "STAN"]
        assert converged["probe_signature"] != ""

        # 3. Legacy cache entry using pre-#283 hash algorithm (which included auth_validated_at="") and lacking per-service fields.
        live_auth = web_mod.authentication_status([], fake._catalogue.services, fake._catalogue.services)
        live_cookies = web_mod.cookies.list_all(tmp_path / "cookies")
        live_cfg = web_mod.read_config()
        _, _, pre_283_legacy_sig = web_mod._availability_service_signatures(
            availability.configured_services(
                fake._catalogue.services,
                config=live_cfg,
                cookie_files=live_cookies,
                auth_status=live_auth,
                used_services=[],
                country="AU",
                extra_services=[],
                service_name_fn=web_mod.sonarr_sync.service_name,
            ),
            {"id": 10, "tvdbId": 349422, "title": "FBI", "year": 2018},
            {},
            live_cfg,
            live_cookies,
            live_auth,
        )
        assert pre_283_legacy_sig != converged["probe_signature"]
        legacy_services = []
        for row in converged["services"]:
            stripped = {k: v for k, v in row.items() if k not in ("probed_at", "source_url")}
            stripped["seasons"] = {
                sk: {k: v for k, v in sv.items() if k != "quality_probed_at"} for sk, sv in row["seasons"].items()
            }
            if row["service"] == "ATVP":
                stripped.pop("display_service", None)
                stripped.pop("catalog", None)
                stripped.update(name="Apple TV+", label="2018 · Purchase")
            legacy_services.append(stripped)
        legacy_entry = {
            "checked": datetime.now(timezone.utc).isoformat(),
            "probe_started": converged["probe_started"],
            "probe_signature": pre_283_legacy_sig,
            "configured_services": list(converged["configured_services"]),
            "services": legacy_services,
        }
        web_mod._write_availability_entry(web_mod.AVAILABILITY_CACHE, "349422", legacy_entry)

        # Only Apple needs a new probe when migrating a fresh pre-split cache.
        fake.calls.clear()
        r_leg_hit = await client.get("/api/series/349422/availability")
        assert r_leg_hit.status == 200
        legacy_view = await r_leg_hit.json()
        assert legacy_view["cached"] is False
        apple = next(row for row in legacy_view["services"] if row["service"] == "ATVP")
        assert (apple["name"], apple["display_service"], apple["catalog"]) == ("iTunes", "ITUNES", "itunes")
        assert _calls_for_service(fake, "ATVP")
        for other in ("STAN", "BINGE", "PMTP"):
            assert _calls_for_service(fake, other) == []

        # A targeted probe must keep the migrated signatures for the other services.
        fake.calls.clear()
        r_leg_one = await client.get("/api/series/349422/availability?service=STAN")
        assert r_leg_one.status == 200 and (await r_leg_one.json())["cached"] is False
        assert len(_calls_for_service(fake, "STAN")) > 0
        for other in ("ATVP", "PMTP", "BINGE"):
            assert _calls_for_service(fake, other) == []
        fake.calls.clear()
        r_leg_after_one = await client.get("/api/series/349422/availability")
        assert r_leg_after_one.status == 200
        assert (await r_leg_after_one.json())["cached"] is True
        assert _probe_call_count(fake) == 0

        # 4. Transient provider error during ?service=STAN preserves cached found seasons on disk and reports error in response.
        orig_list_titles = fake._catalogue.list_titles

        def failing_stan_titles(service: str, title_id: str, **kwargs: Any):
            if service == "STAN":
                raise RuntimeError("Upstream 503 timeout")
            return orig_list_titles(service, title_id, **kwargs)

        monkeypatch.setattr(fake._catalogue, "list_titles", failing_stan_titles)
        r_err = await client.get("/api/series/349422/availability?service=STAN")
        assert r_err.status == 200
        d_err = await r_err.json()
        stan_err = next(row for row in d_err["services"] if row["service"] == "STAN")
        assert stan_err["status"] == "found"
        assert "Upstream 503 timeout" in stan_err["error"]
        assert "1" in stan_err["seasons"]
        assert d_err["winners"]["1"]["service"] == "STAN"
        disk_after_err = web_mod._read_availability_entry(web_mod.AVAILABILITY_CACHE, "349422")
        assert disk_after_err is not None
        stan_disk = next(row for row in disk_after_err["services"] if row["service"] == "STAN")
        assert stan_disk["status"] == "found"
        assert stan_disk["error"] == ""
        assert "1" in stan_disk["seasons"]
        monkeypatch.setattr(fake._catalogue, "list_titles", orig_list_titles)

        # 5. Cache read miss (FileNotFoundError) must NOT clear in-memory membership observations.
        missing_cache = tmp_path / "missing_avail_cache.json"
        web_mod._record_availability_membership(missing_cache, "349422", 3_000_000, ["ATVP"])
        assert web_mod.read_json_cached(missing_cache, {}) == {}
        older_merge = web_mod._merge_availability_cache(
            missing_cache,
            "349422",
            probed_rows=[{"service": "STAN", "status": "found", "probed_at": datetime.now(timezone.utc).isoformat()}],
            kept_rows={},
            current_tags=["ATVP", "STAN"],
            service_signatures={"ATVP": "sigA", "STAN": "sigS"},
            full_probe_signature="full-old",
            probe_started=2_000_000,
            checked=datetime.now(timezone.utc).isoformat(),
            membership_started=2_000_000,
        )
        assert older_merge["configured_services"] == ["ATVP"]
        assert all(row["service"] != "STAN" for row in older_merge["services"])

        # 6. Malformed availability_cache.json is left intact instead of overwriting other series with an empty dict.
        corrupt_cache = tmp_path / "corrupt_avail_cache.json"
        corrupt_text = '{"999": {"checked": "2026-06-01T00:00:00Z"'
        corrupt_cache.write_text(corrupt_text, encoding="utf-8")
        web_mod._merge_availability_cache(
            corrupt_cache,
            "349422",
            probed_rows=[{"service": "STAN", "status": "found", "probed_at": datetime.now(timezone.utc).isoformat()}],
            kept_rows={},
            current_tags=["STAN"],
            service_signatures={"STAN": "sigS"},
            full_probe_signature="full-s",
            probe_started=5_000_000,
            checked=datetime.now(timezone.utc).isoformat(),
            membership_started=5_000_000,
        )
        assert corrupt_cache.read_text(encoding="utf-8") == corrupt_text

        # A stale cache with a current signature rediscovers Apple's offers without repeating track calls.
        legacy_entry["probe_signature"] = converged["probe_signature"]
        legacy_entry["checked"] = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        web_mod._write_availability_entry(web_mod.AVAILABILITY_CACHE, "349422", legacy_entry)

        fake.calls.clear()
        r_leg_delta = await client.get("/api/series/349422/availability")
        assert r_leg_delta.status == 200
        assert (await r_leg_delta.json())["cached"] is False
        call_kinds = [c[0] for c in fake.calls]
        assert "catalogue.list_titles" in call_kinds
        assert "catalogue.list_tracks" not in call_kinds
        assert [args[0] for args, _ in fake.recorded("catalogue.search")] == ["ATVP"]
        migrated = web_mod._read_availability_entry(web_mod.AVAILABILITY_CACHE, "349422")
        assert migrated is not None
        assert set(migrated["service_signatures"]) == {"ATVP", "BINGE", "PMTP", "STAN"}
        assert all(row.get("probed_at") for row in migrated["services"])


async def test_availability_endpoint_honors_geoblock_auth_profiles_and_cookie_validity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod = _reload_web(tmp_path, monkeypatch)
    password = secrets.token_hex(12)
    web_mod.write_config(
        {
            **web_mod.read_config(),
            "auth": {
                "password": web_mod.hash_password(password),
                "secret": "avail-elig-secret",
            },
            "settings": {
                **web_mod.read_config()["settings"],
                "country": "AU",
            },
            "series": {},
        }
    )

    cookies_dir = tmp_path / "cookies"
    cookies_dir.mkdir(parents=True, exist_ok=True)
    # Tracking-only cookie has no real login/session cookie and must not qualify NOISE.
    (cookies_dir / "NOISE.txt").write_text(
        "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tTRUE\t2500000000\t_ga\tGA1.2.1\n",
        encoding="utf-8",
    )
    # Valid session cookie (expires=0) qualifies SESS.
    (cookies_dir / "SESS.txt").write_text(
        "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tTRUE\t0\tsession_id\tabc\n",
        encoding="utf-8",
    )

    fake = FakeEngine(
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
            {"tag": "CRED", "url": "https://cred.example", "has_search": True, "auth_methods": ["credentials"]},
            {"tag": "SESS", "url": "https://sess.example", "has_search": True, "auth_methods": ["cookies"]},
            {"tag": "NOISE", "url": "https://noise.example", "has_search": True, "auth_methods": ["cookies"]},
            {
                "tag": "BLOCKED",
                "url": "https://blocked.example",
                "has_search": True,
                "auth_methods": [],
                "geoblock": ["AU"],
            },
            {
                "tag": "OPEN",
                "url": "https://open.example",
                "has_search": True,
                "auth_methods": [],
                "geofence": ["AU"],
            },
        ],
    )
    fake.auth.profiles = {"CRED": ["default"]}
    monkeypatch.setattr(
        web_mod,
        "sonarr_series",
        lambda: [{"id": 10, "tvdbId": 349422, "title": "FBI", "year": 2018}],
    )

    app = web_mod.build_app(
        engine=fake,
        serve_cfg={"api_secret": "dl-secret-elig"},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )

    async with TestClient(TestServer(app)) as client:
        r_login = await client.post("/api/login", json={"password": password}, headers={"X-DownStream": "1"})
        assert r_login.status == 200
        resp = await client.get("/api/series/349422/availability")
        assert resp.status == 200
        data = await resp.json()
        assert data["configured_services"] == ["CRED", "OPEN", "SESS"]


def test_recompute_evaluates_each_season_once(monkeypatch):
    calls = []
    evaluate = availability.quality.evaluate_season_quality

    def counted(evidence, **kwargs):
        calls.append(evidence)
        return evaluate(evidence, **kwargs)

    monkeypatch.setattr(availability.quality, "evaluate_season_quality", counted)
    rows = [
        {"service": tag, "status": "found", "seasons": {"1": {"quality": {"video": tag}}}} for tag in ("NF", "ATVP")
    ]
    view = availability.recompute_availability_view(rows, ladder=None, show={"service": "NF", "title": "1"}, config={})
    assert len(calls) == 2
    assert view["configured_winners"]["1"]["service"] == "NF"
    assert len(view["winners"]["1"]["alternatives"]) == 1


def test_recomputed_winner_uses_refreshed_cached_match() -> None:
    evidence = {"step": 1, "matched_video": "old", "matched_track": {"height": 2160, "codec": "HEVC", "range": "DV"}}
    rows = [{"service": "NF", "status": "found", "seasons": {"1": {"quality": evidence}}}]
    view = availability.recompute_availability_view(rows, ladder=FOUR_K_LADDER, show=None, config={})
    assert view["winners"]["1"]["video"] == "2160p HEVC DV"
    assert evidence["matched_video"] == "old"


async def test_availability_startup_migrates_legacy_json_and_serves_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod, fake, password, app = _setup_delta_app(tmp_path, monkeypatch)
    # Seed a fresh entry, export it back as legacy availability_cache.json, wipe state.db, and restart.
    async with TestClient(TestServer(app)) as client:
        assert (
            await client.post("/api/login", json={"password": password}, headers={"X-DownStream": "1"})
        ).status == 200
        assert (await client.get("/api/series/349422/availability")).status == 200
    saved = web_mod._read_availability_entry(web_mod.AVAILABILITY_CACHE, "349422")
    assert saved is not None
    web_mod.COORDINATOR.close_state_db()
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{tmp_path / 'state.db'}{suffix}")
        if p.exists():
            p.unlink()
    legacy_path = tmp_path / "availability_cache.json"
    legacy_path.write_text(json.dumps({"349422": saved, "99999": {"checked": "2026-01-01T00:00:00Z", "services": []}}))

    fake.calls.clear()
    app2 = web_mod.build_app(
        engine=fake,
        register_loops=False,
        serve_cfg={"api_secret": "dl-secret-delta"},
        enable_docs=False,
        enable_dashboard=False,
        serve_widevine=False,
        serve_playready=False,
    )
    async with TestClient(TestServer(app2)) as client:
        assert (
            await client.post("/api/login", json={"password": password}, headers={"X-DownStream": "1"})
        ).status == 200
        assert not legacy_path.exists()
        assert (tmp_path / "availability_cache.json.migrated").is_file()
        resp = await client.get("/api/series/349422/availability")
        assert resp.status == 200
        body = await resp.json()
        assert body["cached"] is True
        assert _probe_call_count(fake) == 0
        assert web_mod._read_availability_entry(web_mod.AVAILABILITY_CACHE, "99999") is not None


async def test_availability_malformed_legacy_json_does_not_block_startup_and_stays_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    bad_bytes = b'\xff\xfe{"349422": {"checked": "broken"'
    (tmp_path / "availability_cache.json").write_bytes(bad_bytes)
    web_mod, fake, password, app = _setup_delta_app(tmp_path, monkeypatch)

    async with TestClient(TestServer(app)) as client:
        assert (
            await client.post("/api/login", json={"password": password}, headers={"X-DownStream": "1"})
        ).status == 200
        # App starts cleanly; endpoint probes live and leaves malformed file intact without marking migrated.
        resp = await client.get("/api/series/349422/availability")
        assert resp.status == 200
        assert (await resp.json())["cached"] is False
    assert (tmp_path / "availability_cache.json").read_bytes() == bad_bytes
    assert not (tmp_path / "availability_cache.json.migrated").exists()
    assert not web_mod.COORDINATOR.state_db().is_migrated(web_mod.AVAILABILITY_STORE)


async def test_availability_endpoint_rejects_overflow_and_zero_series_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web_mod, _fake, password, app = _setup_delta_app(tmp_path, monkeypatch)
    with pytest.raises(web_mod.web.HTTPBadRequest):
        web_mod._parse_positive_int_id("²", "series ID")
    with pytest.raises(web_mod.web.HTTPBadRequest):
        web_mod._parse_positive_int_id("١٢٣", "series ID")
    async with TestClient(TestServer(app)) as client:
        assert (
            await client.post("/api/login", json={"password": password}, headers={"X-DownStream": "1"})
        ).status == 200
        assert (await client.get("/api/series/0/availability")).status == 400
        assert (await client.get("/api/series/999999999999999999999999999999/availability")).status == 400
        assert (await client.get(f"/api/series/{(1 << 63)}/availability")).status == 400


def test_availability_single_row_update_preserves_other_rows_and_handles_concurrent_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import concurrent.futures

    web_mod = _reload_web(tmp_path, monkeypatch)
    coord = JobCoordinator(data_dir=tmp_path)
    db = coord.state_db()
    try:
        untouched_ts = "2026-01-01T00:00:00+00:00"
        web_mod._write_availability_entry(
            coord,
            "100",
            {"checked": untouched_ts, "probe_signature": "keep-me", "services": []},
        )
        now_iso = datetime.now(timezone.utc).isoformat()

        def worker(idx: int) -> dict[str, object]:
            tag = f"SVC{idx}"
            return web_mod._merge_availability_cache(
                coord,
                "349422",
                probed_rows=[{"service": tag, "status": "found", "probed_at": now_iso, "seasons": {"1": {}}}],
                kept_rows={},
                current_tags=[f"SVC{i}" for i in range(6)],
                service_signatures={f"SVC{i}": f"sig-{i}" for i in range(6)},
                full_probe_signature="full-sig",
                probe_started=1_000_000 + idx,
                checked=now_iso,
                membership_started=1_000_000,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(worker, range(6)))

        with db.read() as conn:
            row_100 = conn.execute(
                "SELECT updated_at, payload_json FROM cache_entries WHERE store = ? AND key = ?",
                (web_mod.AVAILABILITY_STORE, "100"),
            ).fetchone()
        assert row_100 is not None
        assert row_100[0] == untouched_ts
        assert json.loads(row_100[1])["probe_signature"] == "keep-me"

        merged = web_mod._read_availability_entry(coord, "349422")
        assert merged is not None
        assert {row["service"] for row in merged["services"]} == {f"SVC{i}" for i in range(6)}
        assert merged["probe_signature"] == "full-sig"

        # Membership observations share StateDB._write_lock with writes, so a newer cache hit
        # cannot interleave inside an active write and is strictly ordered before/after it.
        entered = threading.Event()
        release = threading.Event()
        obs_done = threading.Event()

        def hold_write() -> None:
            with db.write():
                entered.set()
                release.wait(timeout=10.0)

        def record_membership() -> None:
            web_mod._record_availability_membership(coord, "349422", 2_000_000, ["SVC0"])
            obs_done.set()

        t_hold = threading.Thread(target=hold_write)
        t_obs = threading.Thread(target=record_membership)
        t_hold.start()
        assert entered.wait(timeout=10.0)
        t_obs.start()
        assert not obs_done.wait(timeout=0.08)
        release.set()
        t_hold.join(timeout=10.0)
        t_obs.join(timeout=10.0)
        assert obs_done.is_set()
        assert db.get_availability_membership(web_mod.AVAILABILITY_STORE, "349422") == (2_000_000, ["SVC0"])
    finally:
        coord.close_state_db()

"""Tests for unified provider eligibility shared by series availability and movie search."""

from __future__ import annotations

from downstream.web import eligibility


def test_has_usable_cookie_checks_expiry_unreadable_and_session():
    assert eligibility.has_usable_cookie(None) is False
    assert eligibility.has_usable_cookie([]) is False
    assert (
        eligibility.has_usable_cookie([{"expired": False, "unreadable": False, "expires": None, "session": 0}]) is False
    )
    assert (
        eligibility.has_usable_cookie([{"expired": True, "unreadable": False, "expires": 2500000000, "session": 0}])
        is False
    )
    assert (
        eligibility.has_usable_cookie([{"expired": False, "unreadable": True, "expires": 2500000000, "session": 0}])
        is False
    )
    assert (
        eligibility.has_usable_cookie([{"expired": False, "unreadable": False, "expires": 2500000000, "session": 0}])
        is True
    )
    assert (
        eligibility.has_usable_cookie([{"expired": False, "unreadable": False, "expires": None, "session": 2}]) is True
    )


def test_is_anonymous_service_respects_geofence_and_geoblock():
    assert eligibility.is_anonymous_service({"auth_methods": [], "geofence": ["au"]}, "AU") is True
    assert eligibility.is_anonymous_service({"auth_methods": [], "geofence": ["GB"]}, "AU") is False
    assert eligibility.is_anonymous_service({"auth_methods": [], "geoblock": ["au"]}, "AU") is False
    assert eligibility.is_anonymous_service({"auth_methods": [], "geoblock": ["AU"]}, "DE") is True
    assert (
        eligibility.is_anonymous_service({"needs_auth": False, "geofence": ["AU"], "geoblock": ["AU"]}, "AU") is False
    )
    assert eligibility.is_anonymous_service({"needs_auth": True, "auth_methods": ["cookies"]}, "AU") is False
    assert eligibility.is_anonymous_service({"tag": "UNKNOWN"}, "AU") is False
    assert eligibility.is_anonymous_service({"auth_methods": [], "geofence": ["AU"]}, "") is False


def test_series_used_services_uses_sources_and_legacy_fallbacks():
    config = {
        "series": {
            1: {
                "sources": [
                    {
                        "service": "STAN",
                        "title": "https://stan/show",
                        "season_pages": {1: {"service": "PMTP", "url": "https://pmtp/s1"}},
                    },
                    {"service": "ATVP", "title": "https://tv.apple.com/show"},
                    {"service": "INVALID_NO_TITLE"},
                ]
            },
            2: {
                "service": "BINGE",
                "title": "https://binge/show",
                "fallback": {"service": "NF", "title": "https://nf/show"},
                "season_pages": {2: {"service": "DSNP", "url": "https://dsnp/s2"}},
            },
            3: {
                "service": "LEGACY_NO_TITLE",
                "fallback": {"service": "FALLBACK_NO_TITLE"},
                "season_pages": {1: {"service": "PAGE_NO_TITLE"}},
            },
            4: {
                "service": "MIXED_PRIMARY_UNTITLED",
                "fallback": {"service": "MIXED_FALLBACK_TITLED", "title": "https://fb/4"},
            },
            5: {
                "service": "MIXED_PRIMARY_TITLED",
                "title": "https://prim/5",
                "fallback": {"service": "UNTITLED_FALLBACK_IGNORED"},
            },
        }
    }
    assert eligibility.series_used_services(config) == [
        "ATVP",
        "BINGE",
        "DSNP",
        "FALLBACK_NO_TITLE",
        "LEGACY_NO_TITLE",
        "MIXED_FALLBACK_TITLED",
        "MIXED_PRIMARY_TITLED",
        "MIXED_PRIMARY_UNTITLED",
        "NF",
        "PAGE_NO_TITLE",
        "PMTP",
        "STAN",
    ]


def test_series_and_movie_eligibility_share_rules_with_explicit_parameter_differences():
    catalogue = [
        {"tag": "CRED", "name": "Cred", "has_search": True, "auth_methods": ["credentials"]},
        {"tag": "SESS", "name": "Session", "has_search": True, "auth_methods": ["cookies"]},
        {"tag": "NOISE", "name": "Noise", "has_search": True, "auth_methods": ["cookies"]},
        {"tag": "BLOCKED", "name": "Blocked", "has_search": True, "auth_methods": [], "geoblock": ["AU"]},
        {"tag": "OPEN", "name": "Open", "has_search": True, "auth_methods": [], "geofence": ["AU"]},
        {"tag": "SRC_SVC", "name": "Source", "has_search": True, "auth_methods": ["cookies"]},
        {"tag": "PLAIN_DEF", "name": "Plain", "has_search": True, "auth_methods": ["cookies"]},
        {"tag": "OBS", "name": "Observed", "has_search": True, "auth_methods": ["cookies"]},
        {"tag": "NOSEARCH_WORKER", "name": "Worker", "has_search": False, "auth_methods": ["cookies"]},
    ]
    config = {
        "series": {
            10: {"sources": [{"service": "SRC_SVC", "title": "https://src/10"}]},
        },
        "service_defaults": {
            "PLAIN_DEF": {"options": {"--workers": 2}},
            "NOSEARCH_WORKER": {"backend": "nas"},
            "OFFLINE_WORKER": {"worker": "remote-box"},
        },
    }
    cookie_files = {
        "SESS": [{"profile": "", "expired": False, "unreadable": False, "expires": None, "session": 1}],
        "NOISE": [{"profile": "", "expired": False, "unreadable": False, "expires": None, "session": 0}],
    }
    auth_profiles = {"CRED": ["default"]}
    auth_status = {"OBS": {"state": "validated", "needs_user_action": False}}
    validated = eligibility.validated_observed_services(
        {"": {"OBS": {"state": "validated", "observed_at": "2026-01-02T00:00:00+00:00"}}},
        {"": {}},
    )

    series_tags = [
        s["tag"]
        for s in eligibility.eligible_services(
            catalogue,
            config=config,
            cookie_files=cookie_files,
            auth_profiles=auth_profiles,
            auth_status=auth_status,
            country="AU",
            include_service_defaults=True,
            order="tag",
        )
    ]
    movie_tags = [
        s["tag"]
        for s in eligibility.eligible_services(
            catalogue,
            config=config,
            cookie_files=cookie_files,
            auth_profiles=auth_profiles,
            validated_services=validated,
            country="AU",
            include_worker_routed=True,
            order="tag",
        )
    ]

    # Shared core rules: CRED (auth profile), SESS (session cookie), OPEN (geofence AU),
    # SRC_SVC (multi-source show["sources"]), OBS (validated observation) — and NOISE / BLOCKED excluded in both.
    shared_expected = {"CRED", "OBS", "OPEN", "SESS", "SRC_SVC"}
    assert shared_expected <= set(series_tags)
    assert shared_expected <= set(movie_tags)
    assert "NOISE" not in series_tags and "NOISE" not in movie_tags
    assert "BLOCKED" not in series_tags and "BLOCKED" not in movie_tags
    # Explicit differences: service_defaults without worker for series, deferred worker-routed for movies.
    assert "PLAIN_DEF" in series_tags and "PLAIN_DEF" not in movie_tags
    assert {"NOSEARCH_WORKER", "OFFLINE_WORKER"} <= set(movie_tags)
    assert "OFFLINE_WORKER" not in series_tags

    # require_explicit_search excludes services whose has_search is missing/falsey, while default keeps omitted.
    unknown_search = [{"tag": "BARE", "auth_methods": []}]
    assert [s["tag"] for s in eligibility.eligible_services(unknown_search, country="AU")] == ["BARE"]
    assert eligibility.eligible_services(unknown_search, country="AU", require_explicit_search=True) == []

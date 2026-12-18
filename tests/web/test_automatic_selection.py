"""Episode-level acceptance checks for ADR 0001. All catalogues and tracks are local fixtures."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from downstream.web import availability, sources

SERIE = {"tvdbId": 911, "title": "9-1-1", "year": 2018}


def episode(season, number=1, **access):
    return {"type": "episode", "season": season, "number": number, "availability": access}


def discover(show, listings):
    def search(tag, name):
        return [{"title": name, "url": url, "year": 2018} for service, url in listings if service == tag]

    return availability.probe_series_availability(
        [{"tag": tag} for tag in sorted({key[0] for key in listings})],
        SERIE,
        show=show,
        search_fn=search,
        list_titles_fn=lambda page: listings[page["service"], page["title"]],
        list_tracks_fn=lambda page, code: [{"video": [{"height": 1080}]}],
        title_key_fn=str.casefold,
    )["services"]


def test_911_saved_listing_does_not_own_newer_season():
    saved = {"service": "DSNP", "title": "original", "season_map": {1: 2}, "audio_accept": "en"}
    previous = deepcopy(saved)
    rows = discover(
        saved,
        {
            ("DSNP", "original"): [episode(s, access="granted") for s in range(1, 10)],
            ("OTHER", "new"): [episode(10, access="granted"), episode(10, 3, paid=True)],
        },
    )
    old, new = sorted(rows, key=lambda r: r["service"])
    assert "10" not in old["seasons"]
    assert new["seasons"]["10"]["access"] == {"S10E01": "eligible", "S10E03": "payment_required"}
    joined = sources.series_sources(sources.selection_show(saved, rows))
    assert [(s["service"], s.get("season_map"), s["audio_accept"]) for s in joined] == [
        ("DSNP", {1: 2}, "en"),
        ("OTHER", None, "en"),
    ]
    assert saved == previous


@pytest.mark.parametrize(
    ("evidence", "expected"),
    [
        ({"access": "granted", "paid": True}, "eligible"),
        ({"access": "granted"}, "eligible"),
        ({"paid": False}, "eligible"),
        ({"access": "unknown", "paid": False}, "needs_confirmation"),
        ({}, "needs_confirmation"),
        ({"paid": True}, "payment_required"),
        ({"access": "denied"}, "denied"),
    ],
)
def test_episode_eligibility(evidence, expected):
    assert sources.episode_access([{"availability": evidence}]) == expected


def test_ambiguous_editions_require_correction_and_exclusions_apply_to_saved_links():
    show = {"managed": True}
    listings = {("TV", url): [episode(1, access="granted")] for url in ["original", "alternate"]}
    rows = discover(show, listings)
    assert rows and all(row["match"] == "needs_confirmation" for row in rows)
    assert not sources.selection_show(show, rows)["sources"]
    show["sources"] = [{"service": "TV", "title": "alternate"}]
    assert [s["title"] for s in sources.selection_show(show, rows)["sources"]] == ["alternate"]
    assert not sources.selection_show({**show, "excluded_services": ["TV"]}, rows)["sources"]


def test_apple_catalogs_share_url_but_not_numbering_or_identity():
    entries = [
        {"service": "ATVP", "title": "show", "service_options": {"--catalog": catalog}, "episode_offset": offset}
        for catalog, offset in [("itunes", 1), ("subscription", 2)]
    ]
    actual = sources.series_sources({"sources": entries})
    assert [s["episode_offset"] for s in actual] == [1, 2]
    assert len({sources.listing_id(s) for s in actual}) == 2


def test_managed_without_service_roundtrips_and_rejects_invalid_settings(tmp_path, monkeypatch):
    from downstream.web import web
    from aiohttp.web import HTTPBadRequest

    previous = web.read_config()
    show = {"managed": True, "excluded_services": ["DSNP"], "service_priority": ["ABC"]}

    def checked(data):
        return web.checked_config({"series": {911: data}}, previous, {})["series"][911]

    saved = checked(show)
    assert sources.managed(saved) and not saved["service"]
    assert checked(saved) == saved
    for invalid in ({"managed": "yes"}, {"managed": True, "excluded_services": ["###"]}):
        with pytest.raises(HTTPBadRequest):
            checked(invalid)


def test_911_sync_rechecks_exact_episode_and_uses_alternative(tmp_path, monkeypatch):
    from test_multi_service_sync import _episode, _reload, _stub_sync_runtime, _track_part
    from types import SimpleNamespace
    from pathlib import Path

    sync, web = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    show = {
        "service": "DSNP",
        "title": "original",
        "season_map": {1: 2},
        "audio_accept": "en",
        "service_priority": ["DSNP", "UNKNOWN", "PAID", "LOW", "FRENCH", "FIRST", "OTHER"],
        "ladder": "HD",
    }
    config = {"series": {911: show}, "settings": {}, "quality_ladders": [{"name": "HD", "steps": [{"min": 1080}]}]}
    listings = {(tag, tag.lower()): [episode(10, 2, access="granted")] for tag in show["service_priority"][1:]}
    listings["DSNP", "original"] = [episode(9, access="granted")]
    rows = discover(show, listings)
    web._write_availability_entry(sync.current_coordinator(), "911", {"services": rows})
    for tag in show["service_priority"][1:]:
        listings[tag, tag.lower()] = [episode(10, access="granted")]
    listings["PAID", "paid"] = [episode(10, paid=True)]
    listings["UNKNOWN", "unknown"] = [episode(10, access="unknown")]
    attempts = []
    checked = []

    def titles(tag, url, **kwargs):
        return SimpleNamespace(titles=listings[tag, url])

    def tracks(page, cfg, req, ladder=None, engine=None):
        tag = page["service"]
        checked.append((tag, req["wanted"][0]))
        return [
            _track_part(
                height=720 if tag == "LOW" else 1080,
                width=1280 if tag == "LOW" else 1920,
                season=10,
                number=1,
                audio_langs=["fr"] if tag == "FRENCH" else ["en"],
            )
        ]

    def download(req, run, backend=""):
        attempts.append(req["service"])
        if req["service"] == "FIRST":
            raise sync.JobFailed("temporary outage", "failed")
        out = Path(req["output_dir"])
        out.mkdir(parents=True, exist_ok=True)
        (out / "911.S10E01.mkv").write_bytes(b"fixture")

    monkeypatch.setattr(sync.current_coordinator().engine.catalogue, "list_titles", titles)
    monkeypatch.setattr(sync, "list_tracks", tracks)
    monkeypatch.setattr(sync, "run_job_retrying", download)
    ep = {**_episode(101, 10, 1), "series": {**SERIE, "id": 42}}
    now = datetime.now(timezone.utc)
    show["since"] = (now - timedelta(days=1)).isoformat()
    ep["airDateUtc"] = (now - timedelta(hours=1)).isoformat()
    assert sync.sync(config, {}, [ep], manual=False, replace=False, kind="auto") == 0
    assert attempts == ["FIRST", "OTHER"]
    assert ("DSNP", "S10E01") not in checked
    assert all(code == "S10E01" for _, code in checked)
    assert "sources" not in show
    cache = web._read_availability_entry(sync.current_coordinator(), "911")
    other = next(row for row in cache["services"] if row["service"] == "OTHER")
    assert "1080p" in other["seasons"]["10"]["verified"]["S10E01"]
    assert "10" not in next(row for row in cache["services"] if row["service"] == "DSNP")["seasons"]
    monkeypatch.setattr(sync, "chosen_episodes", lambda *a, **k: [ep])
    report = web._check_episode(sync.current_coordinator(), 911, 101, config, rows, None)
    assert report["state"] == "Available"
    assert [o["service"] for o in report["offers"]] == ["FIRST", "OTHER"]
    reasons = {item["service"]: item["reason"] for item in report["failures"]}
    assert reasons["LOW"] == "720p · Below minimum"
    assert reasons["FRENCH"] == "Required audio unavailable"
    assert reasons["PAID"] == "Payment required"
    assert "Needs Confirmation" in reasons["UNKNOWN"]
    ep["episodeNumber"] = 5
    missing = web._check_episode(sync.current_coordinator(), 911, 101, config, rows, None)
    assert missing == {"state": "Unavailable", "offers": [], "failures": []}


@pytest.mark.parametrize(
    ("height", "dynamic", "priority", "enabled", "expected"),
    [
        (2160, "SDR", [], False, "quality"),
        (1080, "DV", [], False, "quality"),
        (1080, "SDR", ["NEW"], True, "service"),
        (1080, "SDR", ["NEW"], False, None),
        (1080, "SDR", [], True, None),
        (720, "DV", ["NEW"], True, None),
    ],
)
def test_no_ladder_upgrade_requires_evidence_beyond_bitrate(
    tmp_path, monkeypatch, height, dynamic, priority, enabled, expected
):
    from test_multi_service_sync import _episode, _reload

    sync, web = _reload(tmp_path, monkeypatch)
    show = sources.selection_show(
        {
            "sources": [{"service": tag, "title": tag.lower()} for tag in ("ORIGINAL", "NEW")],
            "upgrade_by_service_priority": enabled,
            "service_priority": priority,
        },
        [],
    )
    candidate = {
        "service": "NEW",
        "show": show["sources"][1],
        "track": {"height": height, "range": dynamic, "bitrate": 10000},
    }
    monkeypatch.setattr(sync, "_probe_and_rank_episode_sources", lambda *a, **kw: ([candidate], [], [], True))
    ep = _episode(1, 10, 1, file_info={"id": 501, "sceneName": "911.S10E01.1080p.ORIGINAL.WEB-DL.mkv"})
    item, complete = web._selection_upgrade(
        SERIE, show, {}, ep, {"height": 1080, "range": "SDR", "bitrate": 10}, None, {}
    )
    assert complete
    assert (item["upgrade_reason"] if item else None) == expected
    if item:
        assert item["listing_id"] == sources.listing_id(candidate["show"])
        assert item["episodeFileId"] == 501


async def test_managed_daily_refresh_and_due_discovery_use_separate_clocks(tmp_path, monkeypatch):
    from downstream.web import sonarr
    from downstream.web.coordinator import JobCoordinator
    from tests.web.test_availability import _reload_web, _seed_fbi_fake_engine

    ui = _reload_web(tmp_path, monkeypatch)
    engine = _seed_fbi_fake_engine(tmp_path)
    serie = {"id": 1, "tvdbId": 349422, "title": "FBI", "year": 2018, "monitored": True}
    other = {**serie, "id": 2, "tvdbId": 202, "title": "Other Show"}
    library = sonarr.FakeSonarr(series={"": [serie, other]})
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    coord = JobCoordinator(data_dir=tmp_path, sonarr=library, engine=engine, clock=lambda: now)
    show = {"managed": True}
    ui.write_config(
        {
            **ui.read_config(coord),
            "series": {349422: show, 202: {"managed": False}},
            "settings": {
                "sonarr_url": "http://main",
                "sonarr_api_key": "test",
                "country": "AU",
                "cookies_dir": str(tmp_path / "cookies"),
            },
        },
        coord,
    )
    await ui._refresh_managed(coord)
    entries = ui._read_availability_entries(coord)
    assert set(entries) == {"349422"}
    cache = entries["349422"]
    assert any(row["service"] == "STAN" and row["status"] == "found" for row in cache["services"])
    checked = cache["checked"]
    now += timedelta(hours=23)
    await ui._refresh_managed(coord)
    assert ui._read_availability_entry(coord, "349422")["checked"] == checked
    for row in cache["services"]:
        if row["service"] == "STAN":
            row.update(status="not_found", seasons={}, url="")
    ui._write_availability_entry(coord, "349422", cache)
    await ui._discover_due(coord, serie, show)
    latest = ui._read_availability_entry(coord, "349422")
    assert any(row["service"] == "STAN" and row["status"] == "found" for row in latest["services"])
    now += timedelta(days=1)
    await ui._refresh_managed(coord)
    assert ui._read_availability_entry(coord, "349422")["checked"] == now.isoformat()


def test_priority_ties_use_alphabetical_service_and_then_verified_match():
    config = {"settings": {"service_priority": ["ZZZ"]}}
    show = {"service_priority": []}
    candidates = [
        {"service": tag, "show": {"title": url, "_saved": saved}, "track": {"height": 1080, "bitrate": 6000}}
        for tag, url, saved in [("ZZZ", "z", True), ("ABC", "auto", False), ("ABC", "saved", True)]
    ]
    ranked = sources.rank_candidates(candidates, show=show, config=config, ladder=None)
    assert [item["show"]["title"] for item in ranked] == ["saved", "auto", "z"]


def test_pinned_catalog_uses_its_own_map_and_cannot_fall_back_to_sibling(tmp_path, monkeypatch):
    from test_multi_service_sync import _episode, _reload, _stub_sync_runtime, _track_part

    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    entries = [
        {"service": "ATVP", "title": "show", "service_options": {"--catalog": catalog}, "episode_offset": offset}
        for catalog, offset in [("itunes", 1), ("subscription", 2)]
    ]
    show = sources.selection_show({"sources": entries}, [])
    ep = _episode(101, 1, 1)
    calls = []

    def check(page, code, config, engine):
        calls.append((page["service_options"]["--catalog"], code))
        return [episode(1, 2, paid=True)] if code == "S01E02" else [episode(1, 3, access="granted")]

    monkeypatch.setattr(sync, "_listed_episode", check)
    monkeypatch.setattr(sync, "list_tracks", lambda *a: [_track_part(season=1, number=3)])
    chosen = {**show, "_listing_id": sources.listing_id(entries[0])}
    ranked, errors, _, _ = sync._probe_and_rank_episode_sources(
        chosen, ep, {}, tmp_path, target_service="ATVP", strict_target=True
    )
    assert not ranked and str(errors[0][2]) == "Payment required"
    assert calls == [("itunes", "S01E02")]
    ranked, _, _, _ = sync._probe_and_rank_episode_sources(show, ep, {}, tmp_path)
    assert [item["service_sxxeyy"] for item in ranked] == ["S01E03"]


def test_episode_without_evidence_does_not_download_even_on_a_legacy_link(tmp_path, monkeypatch):
    from test_multi_service_sync import _episode, _reload, _stub_sync_runtime, _track_part

    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    legacy = {"service": "DSNP", "title": "original"}
    show = sync.selection_for_series(legacy, 911, sync.current_coordinator(), automatic=True)
    monkeypatch.setattr(sync, "_listed_episode", lambda *a: [episode(1)])
    monkeypatch.setattr(sync, "list_tracks", lambda *a: [_track_part()])
    ranked, errors, _, _ = sync._probe_and_rank_episode_sources(show, _episode(101, 1, 1), {}, tmp_path)
    assert not ranked and "Needs Confirmation" in str(errors[0][2])


def test_refresh_keeps_verified_quality_only_for_still_eligible_episodes_of_that_listing():
    now = datetime.now(timezone.utc).isoformat()
    common = dict(current_tags=["TV"], service_signatures={"TV": "v1"}, full_probe_signature="v1", checked=now)
    base = {"service": "TV", "status": "found", "url": "saved", "probed_at": now}
    old = {**base, "seasons": {"1": {"verified": {"S01E01": "720p", "S01E02": "1080p", "S01E03": "2160p"}}}}
    current = {**base, "seasons": {"1": {"access": {"S01E01": "eligible", "S01E02": "denied"}}}}
    cache = availability.merge_availability_cache_entry(None, probed_rows=[old], probe_started=1, **common)
    updated = availability.merge_availability_cache_entry(
        cache, probed_rows=[current, {**current, "url": "other"}], probe_started=2, **common
    )
    saved, other = updated["services"]
    assert saved["seasons"]["1"]["verified"] == {"S01E01": "720p"}
    assert "verified" not in other["seasons"]["1"]


def test_programme_with_no_series_url_must_also_verify_access(tmp_path, monkeypatch):
    from test_multi_service_sync import _episode, _reload, _stub_sync_runtime, _track_part

    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    show = sync.selection_for_series(
        {"service": "iP", "programmes": True}, 911, sync.current_coordinator(), automatic=True
    )
    monkeypatch.setattr(sync, "programme_for", lambda *a: {"title": "documentary", "code": "S01E01"})
    monkeypatch.setattr(sync, "list_tracks", lambda *a: [_track_part()])
    ranked, errors, _, _ = sync._probe_and_rank_episode_sources(show, _episode(101, 1, 1), {}, tmp_path)
    assert not ranked and "Needs Confirmation" in str(errors[0][2])


@pytest.mark.parametrize(
    ("evidence", "expected"),
    [
        ([{"access": "unknown"}, {"access": "granted"}], "eligible"),
        ([{"access": "granted"}, {"access": "unknown"}, {"access": "denied"}], "denied"),
        ([{"access": "unknown"}, {"paid": True}], "payment_required"),
        ([{"paid": True}, {"access": "denied"}], "denied"),
        ([{"paid": True}, {"access": "granted"}], "payment_required"),
    ],
)
def test_episode_access_decisions_are_order_independent(evidence, expected):
    rows = [{"availability": item} for item in evidence]
    assert sources.episode_access(rows) == sources.episode_access(reversed(rows)) == expected


def test_unknown_listing_rechecks_the_corrected_episode_and_requires_its_own_grant(tmp_path, monkeypatch):
    from test_multi_service_sync import _episode, _reload, _stub_sync_runtime, _track_part

    sync, _ = _reload(tmp_path, monkeypatch)
    _stub_sync_runtime(sync, tmp_path, monkeypatch)
    saved = {"service": "DSNP", "title": "original", "episode_offset": 1}
    show = sources.selection_show(saved, [])
    listed = {**episode(1, 2, access="unknown"), "id": "episode-2"}
    monkeypatch.setattr(sync, "_listed_episode", lambda *a: [listed])
    part = _track_part(season=1, number=2)
    part["title"].update(id="episode-2", availability={"access": "granted"})
    monkeypatch.setattr(sync, "list_tracks", lambda *a: [part])

    def probe():
        return sync._probe_and_rank_episode_sources(show, _episode(101, 1, 1), {}, tmp_path)[:2]

    ranked, errors = probe()
    assert not errors and [row["service_sxxeyy"] for row in ranked] == ["S01E02"]
    part["title"]["id"] = "other"
    assert not probe()[0]
    part["title"]["id"] = "episode-2"
    part["availability"] = {"access": "denied"}
    ranked, errors = probe()
    assert not ranked and str(errors[0][2]) == "Access denied"
    assert saved == {"service": "DSNP", "title": "original", "episode_offset": 1}


def test_no_entitlement_can_be_shared_across_parts():
    from downstream.web import sync

    first = {**episode(1), "id": "first", "part": 1}
    last = {**episode(1), "id": "last", "part": 2}
    parts = [{"title": dict(first, availability={"access": "granted"})}, {"title": last}]
    page = {"_selection": True}
    assert "Needs Confirmation" in sync._episode_rejection(page, {}, {}, "S01E01", [first, last], parts)
    assert "Needs Confirmation" in sync._episode_rejection(page, {}, {}, "S01E01", [first, last], parts[:1])


def test_discovery_records_authorization_only_for_the_sampled_episode():
    episodes = [{**episode(1, n, access="unknown"), "id": f"ep-{n}"} for n in (1, 2)]

    def discover_sample(identifier):
        [service] = availability.probe_series_availability(
            [{"tag": "DSNP"}],
            SERIE,
            show={"service": "DSNP", "title": "original"},
            search_fn=lambda *args: [],
            list_titles_fn=lambda page: episodes,
            list_tracks_fn=lambda page, code: [
                {"title": {**episode(1, 2, access="granted"), "id": identifier}, "video": [{"height": 1080}]}
            ],
            title_key_fn=str.casefold,
        )["services"]
        return service["seasons"]["1"]["access"]

    assert discover_sample("ep-2") == {"S01E01": "needs_confirmation", "S01E02": "eligible"}
    assert discover_sample("other") == {"S01E01": "needs_confirmation", "S01E02": "needs_confirmation"}


def test_legacy_apple_link_only_probes_its_subscription_catalog():
    saved = {"service": "ATVP", "title": "show", "service_options": {"--other": "keep"}}
    [page] = sources.series_sources(sources.selection_show(saved, []))
    assert page["service_options"] == {"--other": "keep", "--catalog": "subscription"}
    assert saved["service_options"] == {"--other": "keep"}


@pytest.mark.parametrize("access", [{"access": "granted"}, {"paid": False}])
def test_a_positive_probe_must_name_the_listed_episode(access):
    listed = [episode(1, access="unknown")]
    assert sources.checked_episode_access([], [{"availability": access}]) == "needs_confirmation"
    assert sources.checked_episode_access(listed, [{"availability": access}]) == "needs_confirmation"
    assert sources.checked_episode_access(listed, [{"title": episode(1, **access)}]) == "eligible"
    assert sources.checked_episode_access(listed, [{"title": episode(1, 2, **access)}]) == "needs_confirmation"


def test_newer_service_discovery_wins_over_inflight_episode_check(tmp_path, monkeypatch):
    from test_multi_service_sync import _reload

    sync, web = _reload(tmp_path, monkeypatch)
    coord = sync.current_coordinator()
    row = {"service": "STAN", "url": "show", "status": "empty", "seasons": {}}
    entry = {"services": [row], "service_probe_started": {"STAN": 200}}
    web._write_availability_entry(coord, "911", entry)
    candidate = {"show": {"service": "STAN", "title": "show"}, "service_sxxeyy": "S01E01", "track": {}}
    sync._keep_verified(coord, {"series": SERIE}, [candidate], 100)
    assert web._read_availability_entry(coord, "911")["services"] == [row]

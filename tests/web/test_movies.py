"""Radarr's missing movies (#131, #273): the services searched, title and year matching, the matches ranked, the
download asked for by hand, Radarr's import."""

from __future__ import annotations

import importlib
import json
import threading
import time
from pathlib import Path

import pytest
import requests
import responses
import yaml

from downstream.downloader.core.engine import EngineConfig, EngineError, FakeEngine, JobStarted, TrackList
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.web import jobs

URL = "http://radarr:7878"
KEY = "radarr-key-for-the-unit-tests-0001"
SERVICES = [{"tag": "RTLP", "cli_params": []}]
MATRIX = {"id": 1, "tmdbId": 603, "imdbId": "tt0133093", "title": "The Matrix", "year": 1999, "monitored": True}
THING = {"id": 2, "tmdbId": 1091, "title": "The Thing", "year": 1982, "monitored": True}


@pytest.fixture
def env(tmp_path, monkeypatch):
    downloads = tmp_path / "dl"
    downloads.mkdir()
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "defaults": {},
                "series": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TZ", "Australia/Melbourne")
    monkeypatch.setenv("SONARR_URL", "http://sonarr:8989")
    monkeypatch.setenv("SONARR_API_KEY", "k")
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    monkeypatch.setenv("DOWNLOADS", str(downloads))
    import downstream.web.movies as movies
    import downstream.web.sync as sync

    sync = importlib.reload(sync)
    movies = importlib.reload(movies)
    monkeypatch.setitem(sync.SETTINGS, "radarr_url", URL)
    monkeypatch.setitem(sync.SETTINGS, "radarr_api_key", KEY)
    monkeypatch.setitem(sync.SETTINGS, "radarr_downloads", "/radarr-dl")
    monkeypatch.setattr(sync, "IMPORT_POLL", 0)
    monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
    told: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        sync, "notify", lambda settings, level, title, message, **kw: told.append((level, title, message))
    )
    fake = FakeEngine(
        services=SERVICES,
        config=EngineConfig(dl={}, cdm={"default": "local_wvd"}),
        profiles={"RTLP": ["default"]},
        search_results={("RTLP", "The Matrix"): [{"title": "The Matrix", "id": "https://rtl/matrix"}]},
        titles={("RTLP", "https://rtl/matrix"): [{"type": "movie", "name": "The Matrix", "id": "m1", "year": 1999}]},
        tracks={("RTLP", "https://rtl/matrix"): {"video": [{"height": 1080, "codec": "AVC", "range": "SDR"}]}},
    )
    sync.set_engine(fake.sync())
    return sync, movies, downloads, fake, told


def set_config(sync, **changes) -> dict:
    config = sync.read_file()
    config.update(changes)
    sync.CONFIG_FILE.write_text(yaml.safe_dump(config), encoding="utf-8")
    return config


def find(movies, sync, fake, entry, movie):
    return movies.find_film(entry, movie, fake.sync(), {})


# ---- Matching ----


def test_a_search_takes_the_film_of_radarrs_year_over_a_remake_of_the_same_title(env):
    sync, movies, _, fake, _ = env
    fake.catalogue.search_results[("RTLP", "The Thing")] = [
        {"title": "The Thing", "id": "thing-2011"},
        {"title": "The Thing", "id": "thing-1982"},
        {"title": "Things", "id": "other"},
    ]
    fake.catalogue.titles[("RTLP", "thing-2011")] = [{"type": "movie", "name": "The Thing", "year": 2011}]
    fake.catalogue.titles[("RTLP", "thing-1982")] = [{"type": "movie", "name": "The Thing", "year": 1982}]
    found = find(movies, sync, fake, {"service": "RTLP"}, THING)
    assert found == {"title": "thing-1982", "name": "The Thing", "year": 1982, "how": "title and year"}
    del fake.catalogue.titles[("RTLP", "thing-1982")]
    with pytest.raises(sync.Unmatched, match="from 2011, not 1982"):
        find(movies, sync, fake, {"service": "RTLP"}, THING)


def test_without_its_id_a_film_a_year_off_or_undated_is_never_taken_on_its_own(env):
    sync, movies, _, fake, _ = env
    fake.catalogue.search_results[("RTLP", "The Thing")] = [{"title": "The Thing", "id": "thing"}]
    for year, shown in ((1983, "1983"), (None, "an unknown year")):
        fake.catalogue.titles[("RTLP", "thing")] = [{"type": "movie", "name": "The Thing", "year": year}]
        with pytest.raises(sync.Unmatched, match=f"from {shown}, not 1982"):
            find(movies, sync, fake, {"service": "RTLP"}, THING)
    # its id on the listing: taken, whatever the year
    fake.catalogue.titles[("RTLP", "thing")][0]["tmdb_id"] = "1091"
    assert find(movies, sync, fake, {"service": "RTLP"}, THING)["how"] == "id"
    # a title picked stays the override: a year off is still it
    fake.catalogue.titles[("RTLP", "https://rtl/thing")] = [{"type": "movie", "name": "The Thing", "year": 1983}]
    assert find(movies, sync, fake, {"service": "RTLP", "title": "https://rtl/thing"}, THING)["how"] == "picked"


def test_the_films_ids_from_the_service_tell_it_apart_through_the_search(env):
    sync, movies, _, fake, _ = env
    fake.catalogue.search_results[("RTLP", "The Matrix")] = [
        {"title": "The Matrix", "id": "a", "tmdb_id": "999"},  # the ids a SearchResult sends: strings
        {"title": "The Matrix", "id": "b", "tmdb_id": "603"},
    ]
    fake.catalogue.titles[("RTLP", "a")] = [{"type": "movie", "name": "The Matrix", "year": 1999}]
    fake.catalogue.titles[("RTLP", "b")] = [{"type": "movie", "name": "The Matrix"}]  # undated, yet its id says
    assert find(movies, sync, fake, {"service": "RTLP"}, MATRIX) == {
        "title": "b",
        "name": "The Matrix",
        "year": None,
        "how": "id",
    }


def test_one_of_its_ids_agreeing_is_enough_another_tmdb_id_alone_is_not(env):
    _, movies, _, _, _ = env
    assert movies.same_ids({"tmdb_id": "1", "imdb_id": "TT0133093"}, MATRIX) is True
    assert movies.same_ids({"tmdb_id": "1", "imdb_id": "tt1"}, MATRIX) is False
    assert movies.same_ids({"tmdb_id": "1"}, MATRIX) is False
    assert movies.same_ids({"name": "The Matrix"}, MATRIX) is None


def test_two_films_of_the_same_title_and_year_are_told_apart_by_their_ids_or_not_taken(env):
    sync, movies, _, fake, _ = env
    fake.catalogue.search_results[("RTLP", "The Matrix")] = [
        {"title": "The Matrix", "id": "a"},
        {"title": "The Matrix", "id": "b"},
    ]
    fake.catalogue.titles[("RTLP", "a")] = [{"type": "movie", "name": "The Matrix", "year": 1999}]
    fake.catalogue.titles[("RTLP", "b")] = [{"type": "movie", "name": "The Matrix", "year": 1999}]
    with pytest.raises(sync.Unmatched, match="2 films on RTLP are The Matrix \\(1999\\)"):
        find(movies, sync, fake, {"service": "RTLP"}, MATRIX)
    fake.catalogue.titles[("RTLP", "b")][0]["imdb_id"] = "tt0133093"
    assert find(movies, sync, fake, {"service": "RTLP"}, MATRIX) == {
        "title": "b",
        "name": "The Matrix",
        "year": 1999,
        "how": "id",
    }
    # another film's id: never this one, whatever its title and year
    fake.catalogue.titles[("RTLP", "b")][0]["imdb_id"] = "tt9999999"
    assert find(movies, sync, fake, {"service": "RTLP"}, MATRIX)["title"] == "a"


def test_a_series_or_collection_in_the_results_is_not_taken_for_the_film(env):
    sync, movies, _, fake, _ = env
    fake.catalogue.search_results[("RTLP", "The Matrix")] = [{"title": "The Matrix", "id": "collection"}]
    fake.catalogue.titles[("RTLP", "collection")] = [
        {"type": "movie", "name": "The Matrix", "year": 1999},
        {"type": "movie", "name": "The Matrix Reloaded", "year": 2003},
    ]
    with pytest.raises(sync.Unmatched, match="No film on RTLP is The Matrix \\(1999\\) yet"):
        find(movies, sync, fake, {"service": "RTLP"}, MATRIX)


def test_a_title_picked_is_taken_only_when_it_is_one_film_of_radarrs_year(env):
    sync, movies, _, fake, _ = env
    entry = {"service": "RTLP", "title": "https://rtl/matrix"}
    assert find(movies, sync, fake, entry, MATRIX) == {
        "title": "https://rtl/matrix",
        "name": "The Matrix",
        "year": 1999,
        "how": "picked",
    }
    fake.catalogue.titles[("RTLP", "https://rtl/matrix")][0]["year"] = 2021
    with pytest.raises(sync.Unmatched, match="another film of that title"):
        find(movies, sync, fake, entry, MATRIX)
    fake.catalogue.titles[("RTLP", "https://rtl/matrix")].append({"type": "movie", "name": "Two", "year": 1999})
    with pytest.raises(sync.Unmatched, match="lists 2 films"):
        find(movies, sync, fake, entry, MATRIX)


@pytest.mark.parametrize(
    "error, raised",
    [
        (EngineError(APIErrorCode.NETWORK_ERROR, "Connection reset", retryable=True), EngineError),
        (EngineError(APIErrorCode.AUTH_FAILED, "Sign in again"), EngineError),
        (EngineError(APIErrorCode.NOT_FOUND, "No such title"), None),
    ],
)
def test_a_listing_that_fails_for_the_service_is_a_failure_one_it_refuses_is_a_miss(env, error, raised):
    sync, movies, _, fake, _ = env
    fake.fail_next("catalogue.list_titles", error)
    with pytest.raises(raised or sync.Unmatched):
        find(movies, sync, fake, {"service": "RTLP"}, MATRIX)
    assert find(movies, sync, fake, {"service": "RTLP"}, MATRIX)["title"] == "https://rtl/matrix"  # back: found at once


# ---- The services searched ----


def service(tag: str, **told) -> dict:
    return {"tag": tag, "cli_params": [], "needs_auth": True, "auth_methods": ["cookies"], "has_search": True, **told}


def cookie_file(folder: Path, name: str, expires: int) -> None:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tTRUE\t{expires}\tsid\tx\n", encoding="utf-8")


def test_the_services_searched_are_those_connected_and_those_open_to_anyone_here(env, monkeypatch, tmp_path):
    sync, movies, _, fake, _ = env
    folder = tmp_path / "cookies"
    monkeypatch.setitem(sync.SETTINGS, "cookies_dir", str(folder))
    monkeypatch.setitem(sync.SETTINGS, "country", "AU")
    soon, gone = int(time.time()) + 86400, int(time.time()) - 86400
    cookie_file(folder, "COOK.txt", soon)
    cookie_file(folder, "PROF/kids.txt", soon)  # a profile's own file
    cookie_file(folder, "STALE.txt", gone)
    cookie_file(folder, "LOCKED.txt", soon)
    listed = sync.Path.read_text
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda self, *a, **kw: (
            (_ for _ in ()).throw(PermissionError()) if self.stem == "LOCKED" else listed(self, *a, **kw)
        ),
    )
    for tag in ("SEEN", "CLEARED", "ALLGONE"):
        sync.record_authentication_observations([(tag, "", "validated", "2026-01-02T00:00:00+00:00")])
    sync.record_authentication_observations([("REFUSED", "", "needs_user_action", "2026-01-02T00:00:00+00:00")])
    sync.record_authentication_clear("CLEARED")
    fake.auth.profiles = {"CRED": ["default"], "EMPTY": [], "NOSEARCH": ["default"]}
    config = {
        "series": {
            1: {"service": "SHOW", "season_pages": {2: {"service": "SEASON"}}, "fallback": {"service": "SPARE"}},
        },
        "service_defaults": {"WORK": {"worker": "nas"}, "BACK": {"backend": "vpn"}, "PLAIN": {"options": {}}},
    }
    connected = ("CRED", "COOK", "PROF", "SEEN", "SHOW", "SEASON", "SPARE", "WORK", "BACK")
    left_out = ("EMPTY", "STALE", "LOCKED", "CLEARED", "REFUSED", "PLAIN", "NOTHING")
    anyone = {"needs_auth": False, "auth_methods": []}
    fake.catalogue.services = [
        # a connected service is searched wherever it plays: a VPN or a worker may take it there
        *(service(tag, geofence=["US"]) for tag in connected),
        *(service(tag) for tag in left_out),
        service("NOSEARCH", has_search=False),
        service("OPEN", **anyone),
        service("TEN", geofence=["au"], **anyone),  # lowercase, as the service itself has it
        service("RTL", geofence=["DE", "AT"], **anyone),
        service("BLOCKED", geoblock=["au"], **anyone),
        {"tag": "BARE", "auth_methods": []},  # no needs_auth told
        {"tag": "UNKNOWN"},  # nothing told: not taken for an open one
    ]
    assert movies.configured_services(config, sync.COORDINATOR) == sorted((*connected, "OPEN", "TEN", "BARE"))

    monkeypatch.setitem(sync.SETTINGS, "country", "de")
    assert set(movies.configured_services({}, sync.COORDINATOR)) & {"TEN", "RTL", "BLOCKED"} == {"RTL", "BLOCKED"}


def test_every_sign_in_cleared_at_once_leaves_none_confirmed(env, monkeypatch, tmp_path):
    sync, movies, _, fake, _ = env
    monkeypatch.setitem(sync.SETTINGS, "cookies_dir", str(tmp_path / "none"))
    fake.catalogue.services, fake.auth.profiles = [service("SEEN")], {}
    sync.record_authentication_observations([("SEEN", "", "validated", "2026-01-02T00:00:00+00:00")])
    assert movies.configured_services({}, sync.COORDINATOR) == ["SEEN"]
    sync.record_authentication_clear()
    assert movies.configured_services({}, sync.COORDINATOR) == []


def test_credentials_the_downloader_cant_list_leave_the_other_services_searched(env, monkeypatch, tmp_path):
    sync, movies, _, fake, _ = env
    monkeypatch.setitem(sync.SETTINGS, "cookies_dir", str(tmp_path / "cookies"))
    cookie_file(tmp_path / "cookies", "RTLP.txt", int(time.time()) + 86400)
    fake.fail_next("auth.list_profiles", EngineError(APIErrorCode.SERVICE_ERROR, "down"))
    assert movies.configured_services({}, sync.COORDINATOR) == ["RTLP"]


# ---- The search ----

LADDER = {
    "name": "4K first",
    "steps": [
        {"codec": "", "range": "DV", "min": 2160, "max": 0},
        {"codec": "", "range": "SDR", "min": 1080, "max": 1080},
    ],
}


def video(height: int, range_: str = "SDR", bitrate: int = 0, codec: str = "HEVC") -> dict:
    return {"height": height, "width": height * 16 // 9, "codec": codec, "range": range_, "bitrate": bitrate}


def on_services(fake, offers: dict[str, list[dict]]) -> None:
    """The Matrix on each service, with the video it offers there."""
    fake.catalogue.services = [service(tag) for tag in offers]
    fake.auth.profiles = {tag: ["default"] for tag in offers}
    for tag, videos in offers.items():
        fake.catalogue.search_results[(tag, "The Matrix")] = [{"title": "The Matrix", "id": f"{tag}-603"}]
        fake.catalogue.titles[(tag, f"{tag}-603")] = [{"type": "movie", "name": "The Matrix", "year": 1999}]
        fake.catalogue.tracks[(tag, f"{tag}-603")] = {"video": videos, "audio": [], "subtitles": []}


@pytest.mark.parametrize("catalogs", [("itunes",), ("subscription",), ("subscription", "itunes")])
def test_apple_catalogs_probe_their_own_movie_and_quality(env, catalogs):
    sync, movies, _, fake, _ = env
    on_services(fake, {"ATVP": []})
    results = fake.catalogue.search_results[("ATVP", "The Matrix")]
    results[:] = [{**results[0], "catalog": c if c == "itunes" else None} for c in reversed(catalogs)]

    def tracks(tag, title, *, options, **kwargs):
        return TrackList(
            raw={"video": [video(2160 if options["service_params"]["catalog"] == "subscription" else 1080)]}
        )

    fake.on_call("catalogue.list_tracks", tracks)
    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    assert report.searched == ("ATVP",)
    assert len(fake.recorded("catalogue.search")) == 1
    for method in ("list_titles", "list_tracks"):
        assert [kw["options"]["service_params"]["catalog"] for _, kw in fake.recorded(f"catalogue.{method}")] == list(
            catalogs
        )
    matches = report.to_public()["matches"]
    assert [(m["service"], m["title"], m["catalog"], m.get("display_service"), m["height"]) for m in matches] == [
        ("ATVP", "ATVP-603", c, "ITUNES" if c == "itunes" else None, 1080 if c == "itunes" else 2160) for c in catalogs
    ]
    for candidate in report.matches:
        assert candidate.rank_for({"ITUNES": 0, "ATVP": 1}, has_ladder=False) == candidate.rank_for(
            {"BB": 0, "ATVP": 1}, has_ladder=False
        )


def test_second_apple_catalog_timeout_preserves_first_judged_match(env):
    sync, movies, _, fake, _ = env
    on_services(fake, {"ATVP": []})
    results = fake.catalogue.search_results[("ATVP", "The Matrix")]
    results[:] = [results[0], {**results[0], "catalog": "itunes"}]

    def tracks(tag, title, *, options, **kwargs):
        if options["service_params"]["catalog"] == "itunes":
            raise TimeoutError("No answer within 10 s")
        return TrackList(raw={"video": [video(2160)]})

    fake.on_call("catalogue.list_tracks", tracks)
    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    assert report.failures == ()
    assert [(m.catalog, m.display_service, m.height, m.track_error) for m in report.matches] == [
        ("subscription", "", 2160, ""),
        ("itunes", "ITUNES", 0, "No answer within 10 s"),
    ]


def test_old_movie_matches_without_an_apple_catalog_need_a_fresh_search(env):
    sync, movies, _, fake, _ = env
    on_services(fake, {"ATVP": [video(1080)]})
    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX).to_public()
    assert movies.last_search({"search": report}, {}, {}, MATRIX)
    del report["matches"][0]["catalog"]
    assert movies.last_search({"search": report}, {}, {}, MATRIX) is None


@responses.activate
@pytest.mark.parametrize("picked", [None, "subscription", "itunes"])
def test_movie_download_pins_the_selected_or_best_catalog(env, monkeypatch, picked):
    sync, movies, _, fake, _ = env
    on_services(fake, {"ATVP": [video(1080)]})
    results = fake.catalogue.search_results[("ATVP", "The Matrix")]
    results.append({**results[0], "catalog": "itunes"})
    set_config(sync, movies={603: {"service_options": {"--catalog": "itunes", "--client": "web"}}})
    radarr_list([{**MATRIX, "hasFile": False}])
    sent = sent_by(movies, monkeypatch)
    selection = {"service": "ATVP", "title": "ATVP-603", "catalog": picked} if picked else {}
    movies.download_now(603, sync.COORDINATOR, **selection)
    expected = picked or "subscription"
    assert sent[0].runtime_options()["service_options"] == {"--catalog": expected, "--client": "web"}
    assert fake.recorded("catalogue.list_tracks")[-1][1]["options"]["service_params"]["catalog"] == expected


def test_the_matches_are_ranked_by_the_ladders_steps_before_their_picture(env):
    sync, movies, _, fake, _ = env
    set_config(sync, quality_ladders=[LADDER], settings={"quality_ladder": "4K first"})
    on_services(
        fake,
        {
            "AA": [video(2160, "HDR10", 30000)],  # the best picture but the DV one, on no step
            "BB": [video(1080, "SDR", 4000)],
            "CC": [video(1080, "SDR", 9000), video(2160, "DV", 24500)],
            "DD": [video(1080, "SDR", 8000, "AVC")],
        },
    )
    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX).to_public()
    assert [(m["service"], m["ladder_step"], m["ladder_fit"], m["quality"]) for m in report["matches"]] == [
        ("CC", 1, True, "2160p HEVC DV · 24.5 Mbps"),
        ("DD", 2, True, "1080p AVC SDR · 8.0 Mbps"),
        ("BB", 2, True, "1080p HEVC SDR · 4.0 Mbps"),
        ("AA", None, False, "2160p HEVC HDR10 · 30.0 Mbps"),
    ]
    assert report["matches"][3]["track_error"] == "Outside quality ladder 4K first"
    assert report["matches"][0]["step_label"] == "2160p and up any codec DV"
    assert (report["searched"], report["failures"]) == (["AA", "BB", "CC", "DD"], [])
    assert report["ladder_name"] == "4K first"


def test_global_service_priority_breaks_same_ladder_step_ties_without_outranking_higher_step(env):
    sync, movies, _, fake, _ = env
    set_config(
        sync,
        quality_ladders=[LADDER],
        settings={"quality_ladder": "4K first", "service_priority": ["BB", "DD"]},
    )
    on_services(
        fake,
        {
            "AA": [video(2160, "DV", 24000)],  # step 1 beats prioritized services at step 2
            "BB": [video(1080, "SDR", 4000)],  # step 2, priority 0 beats DD at step 2 despite lower bitrate
            "DD": [video(1080, "SDR", 9000)],  # step 2, priority 1
            "CC": [video(1080, "SDR", 12000)],  # step 2, unlisted priority comes after BB and DD
        },
    )
    matches = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX).matches
    assert [m.service for m in matches] == ["AA", "BB", "DD", "CC"]

    # Without a ladder, better picture (including higher bitrate) wins first and service_priority breaks equal-picture ties.
    set_config(sync, quality_ladders=[LADDER], settings={"service_priority": ["BB", "AA"]})
    on_services(fake, {"AA": [video(1080, "SDR", 8000)], "BB": [video(1080, "SDR", 8000)]})
    assert [m.service for m in movies.search_movie(603, sync.COORDINATOR, movie=MATRIX).matches] == ["BB", "AA"]
    on_services(fake, {"AA": [video(1080, "SDR", 12000)], "BB": [video(1080, "SDR", 2500)]})
    assert [m.service for m in movies.search_movie(603, sync.COORDINATOR, movie=MATRIX).matches] == ["AA", "BB"]


def test_without_a_ladder_the_better_picture_comes_first_resolution_then_range_then_bitrate(env):
    sync, movies, _, fake, _ = env
    on_services(
        fake,
        {
            "AA": [video(1080, "DV", 20000)],
            "BB": [video(2160, "SDR", 30000)],
            "CC": [video(2160, "HDR10", 12000)],
            "DD": [video(2160, "HDR10", 15000), video(2160, "SDR", 40000)],
            "EE": [video(2160, "HDR10P", 900)],
            "FF": [video(2160, "DV")],
            "GG": [],
        },
    )
    matches = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX).matches
    assert [m.service for m in matches] == ["FF", "EE", "DD", "CC", "BB", "AA", "GG"]
    assert all(m.ladder_fit and m.ladder_step is None for m in matches)
    assert [m.quality_label for m in matches[:2]] == ["2160p HEVC DV", "2160p HEVC HDR10P · 900 kbps"]
    assert (matches[-1].quality_label, matches[-1].track_error) == ("", "The service listed no video")
    asked = fake.recorded("catalogue.list_tracks")[0][1]
    assert asked["wanted"] is None and {"DV", "HDR10", "SDR"} <= set(asked["options"]["range_"])  # HDR shown too


def test_a_movies_own_ladder_beats_the_settings_one_a_services_never_counts(env):
    sync, movies, _, fake, _ = env
    hd = {"name": "HD", "steps": [{"codec": "", "range": "SDR", "min": 1080, "max": 1080}]}
    set_config(
        sync,
        quality_ladders=[LADDER, hd],
        settings={"quality_ladder": "4K first"},
        service_defaults={"AA": {"ladder": "off"}},
    )
    on_services(fake, {"AA": [video(1080)]})

    def judged_by(**preferences):
        set_config(sync, movies={603: preferences})
        report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
        return report.ladder_name, report.matches[0].ladder_step

    assert judged_by() == ("4K first", 2)
    assert judged_by(ladder="HD") == ("HD", 1)
    assert judged_by(ladder="off") == ("", None)


def test_a_hybrid_step_and_a_codec_tried_unlisted_are_told_as_the_download_takes_them(env):
    sync, movies, _, fake, _ = env
    hybrid = {"name": "Hybrid", "steps": [{"codec": "", "range": "HYBRID", "min": 2160, "max": 0}]}
    blind = {
        "name": "Blind",
        "blind": True,
        "steps": [{"codec": "AV1", "range": "", "min": 1080, "max": 1080}, {"codec": "AVC", "min": 1080, "max": 1080}],
    }
    set_config(sync, quality_ladders=[hybrid, blind], movies={603: {"ladder": "Hybrid"}})
    on_services(fake, {"AA": [video(2160, "DV", 9000), video(2160, "HDR10", 9500)], "BB": [video(2160, "DV", 20000)]})
    first, second = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX).matches
    assert (first.service, first.video_range, first.ladder_step) == ("AA", "HYBRID", 1)
    assert (second.service, second.ladder_fit, second.video_range) == ("BB", False, "DV")  # no HDR10 to merge it onto

    set_config(sync, movies={603: {"ladder": "Blind"}})
    on_services(fake, {"AA": [video(1080, "SDR", 5000, "AVC")]})
    (tried,) = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX).matches
    assert (tried.ladder_step, tried.ladder_fit, tried.codec) == (1, True, "AVC")
    assert tried.step_label == "1080p AV1 any range, not listed but tried"


def test_the_languages_shown_are_each_told_once_forced_subtitles_aside(env):
    sync, movies, _, fake, _ = env
    on_services(fake, {"AA": [video(1080)]})
    fake.catalogue.tracks[("AA", "AA-603")].update(
        audio=[{"language": "en"}, {"language": "fr"}, {"language": "en"}],
        subtitles=[{"language": "de", "forced": True}, {"language": "fr"}, {"language": "fr"}, {"language": None}],
    )
    (match,) = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX).to_public()["matches"]
    assert (match["audio"], match["subtitles"]) == (("en", "fr"), ("fr",))


def test_a_remake_on_one_service_is_a_miss_there_not_a_match_nor_a_failure(env):
    sync, movies, _, fake, _ = env
    on_services(fake, {"AA": [video(2160)], "BB": [video(1080)], "CC": [video(1080)]})
    fake.catalogue.titles[("AA", "AA-603")][0]["year"] = 2021
    fake.catalogue.titles[("CC", "CC-603")][0].update(year=2021, tmdb_id="603")  # its own id says so, whatever the year
    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    assert [(m.service, m.how) for m in report.matches] == [("BB", "title and year"), ("CC", "id")]
    assert report.searched == ("AA", "BB", "CC") and report.failures == ()


def test_a_service_that_fails_or_never_answers_takes_nothing_from_the_others(env, monkeypatch):
    sync, movies, _, fake, _ = env
    on_services(fake, {tag: [video(1080)] for tag in ("AA", "BB", "CC", "DD", "EE")})
    monkeypatch.setattr(movies, "SEARCH_TIMEOUT", 0.5)
    set_config(sync, service_defaults={"DD": {"worker": "gone"}})
    answer, gave_up = threading.Event(), []
    known = dict(fake.catalogue.search_results)

    def search(tag, query, **kw):
        if tag == "AA":
            raise EngineError(APIErrorCode.AUTH_FAILED, "Login refused at https://u:hunter2@aa/login?token=s3cret")
        if tag == "BB":
            gave_up.append(not answer.wait(10))
        if tag == "EE":
            raise KeyError("items")  # the service's own code broke
        return type("R", (), {"results": known[(tag, query)]})()

    fake.on_call("catalogue.search", search)
    try:
        report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
        assert not gave_up  # told while the silent one still hangs
    finally:
        answer.set()
    assert [m.service for m in report.matches] == ["CC"]
    why = {f.service: f.reason for f in report.failures}
    assert set(why) == {"AA", "BB", "DD", "EE"}
    assert "Login refused" in why["AA"] and why["BB"] == "No answer within 0.5 s" and "gone" in why["DD"]
    assert not [secret for secret in ("hunter2", "s3cret") if secret in json.dumps(report.to_public())]


def test_the_services_are_searched_at_the_same_time_each_on_the_searchs_own_coordinator(env, tmp_path):
    sync, movies, _, fake, _ = env
    on_services(fake, {tag: [video(1080)] for tag in ("AA", "BB", "CC")})
    other = sync.JobCoordinator(data_dir=tmp_path / "other")
    other.set_engine(fake.sync())
    together, seen = threading.Barrier(3, timeout=5), []
    known = dict(fake.catalogue.search_results)

    def search(tag, query, **kw):
        together.wait()  # passes only once all three are asked
        seen.append(sync.current_coordinator())
        return type("R", (), {"results": known[(tag, query)]})()

    fake.on_call("catalogue.search", search)
    report = movies.search_movie(603, other, movie=MATRIX)
    assert [m.service for m in report.matches] == ["AA", "BB", "CC"] and report.failures == ()
    assert seen == [other] * 3
    assert movies.read_state(other)["603"]["search"]["searched"] == ["AA", "BB", "CC"]
    assert movies.read_state(sync.COORDINATOR) == {}  # the process's own state is left as it was


def test_more_services_than_searched_at_once_are_all_searched(env):
    sync, movies, _, fake, _ = env
    tags = [f"S{i:02}" for i in range(19)]
    on_services(fake, {tag: [video(1080)] for tag in tags})
    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    assert [m.service for m in report.matches] == tags and report.failures == ()


@pytest.mark.parametrize("ladder, fit", [("off", True), ("4K first", False)])
def test_a_match_whose_tracks_cant_be_read_is_kept_with_why(env, ladder, fit):
    sync, movies, _, fake, _ = env
    set_config(sync, quality_ladders=[LADDER], movies={603: {"ladder": ladder}})
    on_services(fake, {"AA": [], "BB": [video(1080)]})
    known = dict(fake.catalogue.tracks)

    def list_tracks(tag, title, **kw):
        if tag == "AA":
            raise EngineError(APIErrorCode.SERVICE_ERROR, "Refused by http://user:hunter2@proxy:3128")
        return TrackList(raw=known[(tag, title)])

    fake.on_call("catalogue.list_tracks", list_tracks)
    best, unread = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX).matches
    assert (best.service, unread.service, unread.ladder_fit, unread.height) == ("BB", "AA", fit, 0)
    assert "Refused by" in unread.track_error and "hunter2" not in unread.track_error


@responses.activate
def test_the_last_search_is_kept_for_the_page_until_the_movies_ladder_changes(env):
    sync, movies, _, fake, _ = env
    coord = sync.COORDINATOR
    set_config(sync, quality_ladders=[LADDER], movies={603: {"options": {"--proxy": "http://user:hunter2@proxy:1"}}})
    on_services(fake, {"AA": [video(1080)]})
    radarr_list([{**MATRIX, "hasFile": False}])
    movies.change_state(coord, 603, failed={"why": "Licence refused", "at": 1})
    before = time.time()
    movies.search_movie(603, coord)  # the movie read from Radarr
    (listed,) = movies.listing(URL, KEY, coord)
    assert listed["why"] == "Licence refused"  # what the state held already is kept
    assert listed["search"]["searched_at"] >= before
    assert [(m["service"], m["title"]) for m in listed["search"]["matches"]] == [("AA", "AA-603")]
    assert "hunter2" not in json.dumps(movies.read_state(coord))
    set_config(sync, movies={603: {"ladder": "4K first"}})  # what fitted then says nothing of this ladder
    assert movies.listing(URL, KEY, coord)[0]["search"] is None


# ---- The sync and the download ----


def radarr_list(movies_listed: list[dict]) -> None:
    responses.get(f"{URL}/api/v3/movie", json=movies_listed)


@responses.activate
def test_the_sync_never_downloads_a_missing_movie(env):
    sync, movies, _, fake, _ = env
    set_config(sync, movies={603: {"service": "RTLP", "title": "https://rtl/matrix"}})  # as an older DownStream had it
    radarr_list([{**MATRIX, "hasFile": False}, {**THING, "hasFile": False}])
    assert movies.sync_movies() == 0
    assert sync.job_store().load() == () and fake.recorded("jobs.start") == []
    assert fake.recorded("catalogue.search") == []  # nor is any service asked
    assert movies.read_state(sync.COORDINATOR) == {}


@responses.activate
def test_a_movie_asked_for_downloads_without_wanted_and_radarr_imports_it_checked(env):
    sync, movies, downloads, fake, told = env
    started = []

    def start(service, title_id, *, options=None, **kw):
        started.append({**options, "title": title_id})
        (Path(options["output_dir"]) / "The.Matrix.1999.1080p.WEB-DL.mkv").write_bytes(b"film")
        return JobStarted(job_id="job-1", status="queued", created_time="")

    fake.on_call("jobs.start", start)
    fake.on_call(
        "jobs.get", lambda *a, **kw: {"status": "completed", "output_files": ["The.Matrix.1999.1080p.WEB-DL.mkv"]}
    )
    radarr_list([{**MATRIX, "hasFile": False}])
    imported = {"done": False}
    responses.add_callback(
        responses.GET,
        f"{URL}/api/v3/movie/1",
        callback=lambda _: (
            200,
            {},
            json.dumps({**MATRIX, "hasFile": imported["done"], "movieFile": {"id": 77} if imported["done"] else None}),
        ),
    )

    def scan(request):
        for f in (downloads / "radarr-603").rglob("*.mkv"):
            f.unlink()  # Radarr moves the file into its library
        imported["done"] = True
        return 201, {}, json.dumps({"id": 9, "status": "queued"})

    responses.add_callback(responses.POST, f"{URL}/api/v3/command", callback=scan)
    responses.get(f"{URL}/api/v3/command/9", json={"id": 9, "status": "completed", "message": "Completed"})

    movies.download_now(603, sync.COORDINATOR)  # no movies: in config.yaml at all
    join_downloads(sync)

    assert len(started) == 1 and "wanted" not in started[0]
    assert started[0]["title"] == "https://rtl/matrix"
    posted = json.loads(next(c.request.body for c in responses.calls if c.request.method == "POST"))
    assert posted == {
        "name": "DownloadedMoviesScan",
        "path": "/radarr-dl/radarr-603/The Matrix (1999)",  # the folder as Radarr sees it
        "importMode": "Move",
    }
    assert not (downloads / "radarr-603").exists()
    assert movies.read_state(sync.COORDINATOR)["603"]["imported"]["file"] == 77
    assert told == [("success", "The Matrix (1999) imported", "Radarr has its new file.")]
    job = sync.job_store().load()[0]
    assert job.state == "completed" and job.request.effective_options["radarr_tmdb"] == 603


@responses.activate
@pytest.mark.parametrize("monitored", [True, False])
def test_the_sync_imports_a_file_that_waits_though_config_yaml_has_no_such_movie(env, monitored):
    sync, movies, downloads, fake, told = env
    folder = waiting_file(downloads)
    radarr_list([{**MATRIX, "monitored": monitored, "hasFile": False}])
    radarr_takes(folder)
    assert "movies" not in yaml.safe_load(sync.CONFIG_FILE.read_text())
    assert movies.sync_movies() == 0
    assert told == [("success", "The Matrix (1999) imported", "Radarr has its new file.")]
    assert movies.read_state(sync.COORDINATOR)["603"]["imported"]["file"] == 77
    assert not (downloads / "radarr-603").exists() and fake.recorded("jobs.start") == []


@responses.activate
def test_the_sync_leaves_a_file_its_job_still_works_on(env, monkeypatch):
    sync, movies, downloads, _, _ = env
    waiting_file(downloads)
    radarr_list([{**MATRIX, "hasFile": False}])
    monkeypatch.setattr(movies, "active_movies", lambda coord: {603})
    assert movies.sync_movies() == 0
    assert all(c.request.method == "GET" for c in responses.calls) and movies.waiting(603, downloads)


def test_the_same_film_queued_twice_is_one_job(env):
    sync, movies, downloads, fake, _ = env
    config = sync.read_file()
    request = movies.movie_request({}, MATRIX, "RTLP", "https://rtl/matrix", config, downloads, fake.sync())
    store = sync.job_store()
    assert isinstance(store.admit(request), jobs.Added)
    assert movies.dispatch(request, sync.COORDINATOR) is None
    assert len(store.load()) == 1
    assert movies.active_movies(sync.COORDINATOR) == {603}


def test_movie_languages_apply_to_every_title_alongside_its_own_options_and_ladder(env, monkeypatch):
    sync, movies, downloads, fake, _ = env
    config = set_config(
        sync,
        settings={"movie_audio": "fr, en, fr", "movie_subtitles": "en -es"},
        defaults={"--quality": "720"},
        quality_ladders=[{"name": "1080p", "steps": [{"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080}]}],
    )
    request = movies.movie_request({}, THING, "RTLP", "https://rtl/thing", config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert (dl["--quality"], dl["--a-lang"], dl["--s-lang"]) == ([720], ["fr", "en"], ["en", "-es"])

    asked = []

    def tracks(show, config, request, ladder, engine):
        asked.append(request["wanted"])
        return [{"video": [{"height": 1080, "codec": "AVC", "range": "SDR"}], "subtitles": [{"language": "en"}]}]

    monkeypatch.setattr(sync, "list_tracks", tracks)
    entry = {"ladder": "1080p", "audio": ["de"], "subtitles": "de", "options": {"--proxy": "http://own:3128"}}
    request = movies.movie_request(entry, MATRIX, "RTLP", "https://rtl/matrix", config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert asked == [None]  # the film's own tracks: no episode asked for
    assert (dl["--quality"], dl["--vcodec"], dl["--range"]) == ([1080], ["AVC"], ["SDR"])
    assert (dl["--proxy"], dl["--a-lang"], dl["--s-lang"]) == ("http://own:3128", ["fr", "en"], ["en", "-es"])
    assert "--wanted" not in dl and "--service" not in dl and "--title-id" not in dl


@pytest.mark.parametrize(
    ("setting", "sent"),
    [
        ("all", ["all"]),
        ("best", ["best"]),
        ("Best", ["Best"]),
        ("ALL", ["ALL"]),
        ("best, -es", ["best", "-es"]),
        ("BEST, fr", ["BEST"]),
        ("fr", None),
    ],
)
def test_a_movie_that_asks_for_best_subtitles_downloads_with_them(env, monkeypatch, setting, sent):
    sync, movies, downloads, fake, _ = env
    config = set_config(
        sync,
        settings={"movie_subtitles": setting},
        quality_ladders=[{"name": "1080p", "steps": [{"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080}]}],
    )
    listed = {
        "video": [{"height": 1080, "codec": "AVC", "range": "SDR"}],
        "subtitles": [{"language": "en"}, {"language": "es-419"}],
    }
    monkeypatch.setattr(sync, "list_tracks", lambda *a: [listed])
    entry = {"ladder": "1080p"}
    request = movies.movie_request(entry, MATRIX, "RTLP", "https://rtl/matrix", config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert (dl.get("--s-lang"), dl.get("--no-subs")) == (sent, None if sent else True)


def test_movie_audio_languages_still_refuse_best_in_capitals(env):
    _, movies, _, _, _ = env
    assert movies.movie_languages({"movie_audio": "best"}, "audio") == ["best"]
    with pytest.raises(ValueError, match="Movie audio languages"):
        movies.movie_languages({"movie_audio": "BEST"}, "audio")


def test_a_movie_download_inherits_downstream_yamls_dl_defaults_under_its_own(env):
    sync, movies, downloads, fake, _ = env
    fake.system.config_data = EngineConfig(
        dl={
            "proxy": "http://yaml:3128",
            "quality": [1080],
            "a_lang": ["de"],
            "skip_existing": True,  # as for an episode: the archive would skip a film Radarr has lost since
            "RTLP": {"s_lang": ["de"]},
        },
        cdm={},
    )
    config = set_config(sync, settings={"movie_audio": "fr", "movie_subtitles": ""}, defaults={"--quality": "720"})
    entry = {"audio": ["it"], "subtitles": "it"}
    request = movies.movie_request(entry, MATRIX, "RTLP", "https://rtl/matrix", config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert (dl["--proxy"], dl["--quality"], dl["--a-lang"], dl["--s-lang"]) == (
        "http://yaml:3128",
        [720],
        ["fr"],
        ["de"],
    )
    assert "--skip-existing" not in dl
    config["settings"].update(movie_audio="", movie_subtitles="all, -es")
    request = movies.movie_request(entry, MATRIX, "RTLP", "https://rtl/matrix", config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert (dl["--a-lang"], dl["--s-lang"]) == (["de"], ["all", "-es"])


@pytest.mark.parametrize("blank", ["", None])
def test_blank_movie_languages_keep_download_options_and_ignore_legacy_fields(env, blank):
    _, movies, downloads, fake, _ = env
    config = {"settings": {"movie_audio": blank, "movie_subtitles": blank}, "defaults": {"--s-lang": "en"}}
    entry = {"audio": ["fr"], "subtitles": "fr", "options": {"--a-lang": "de"}}
    request = movies.movie_request(entry, MATRIX, "RTLP", "https://rtl/matrix", config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert (dl["--a-lang"], dl["--s-lang"]) == (["de"], ["en"])


def test_a_movie_download_sends_no_proxy_whose_login_the_engines_config_masked(env):
    sync, movies, downloads, fake, _ = env
    fake.system.config_data = EngineConfig(
        dl={"proxy": "http://***@yaml:3128", "proxy_download": "http://***@media:3128", "quality": [1080]}, cdm={}
    )
    config = sync.read_file()
    entry: dict = {}
    request = movies.movie_request(entry, MATRIX, "RTLP", "https://rtl/matrix", config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert "--proxy" not in dl and "--proxy-download" not in dl and dl["--quality"] == [1080]
    # the movie's own proxies still go
    entry["options"] = {"--proxy": "http://own:3128", "--proxy-download": "http://ownmedia:3128"}
    request = movies.movie_request(entry, MATRIX, "RTLP", "https://rtl/matrix", config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert (dl["--proxy"], dl["--proxy-download"]) == ("http://own:3128", "http://ownmedia:3128")


def test_a_movies_own_false_flag_beats_downstream_yamls_true(env):
    sync, movies, downloads, fake, _ = env
    fake.system.config_data = EngineConfig(dl={"no_audio": True, "no_subs": True}, cdm={})
    config = sync.read_file()
    entry = {"options": {"--no-audio": False}}
    request = movies.movie_request(entry, MATRIX, "RTLP", "https://rtl/matrix", config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert "--no-audio" not in dl and dl["--no-subs"] is True


# ---- Radarr's import, checked ----


def waiting_file(downloads: Path) -> Path:
    folder = downloads / "radarr-603" / "The Matrix (1999)"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "film.mkv").write_bytes(b"film")
    return folder


def radarr_takes(folder: Path) -> None:
    """Radarr's scan moves the file to its library: movie 1 has it from then on."""
    taken: dict = {"hasFile": False}
    responses.add_callback(
        responses.GET,
        f"{URL}/api/v3/movie/1",
        callback=lambda _: (200, {}, json.dumps({**MATRIX, **taken})),
    )

    def scan(request):
        for f in folder.rglob("*.mkv"):
            f.unlink()
        taken.update(hasFile=True, movieFile={"id": 77})
        return 201, {}, json.dumps({"id": 9, "status": "queued"})

    responses.add_callback(responses.POST, f"{URL}/api/v3/command", callback=scan)
    responses.get(f"{URL}/api/v3/command/9", json={"id": 9, "status": "completed"})


@responses.activate
def test_a_failed_import_keeps_the_file_and_is_told_once_per_cause(env):
    sync, movies, downloads, _, told = env
    waiting_file(downloads)
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})
    responses.post(f"{URL}/api/v3/command", json={"id": 9}, status=201)
    responses.get(f"{URL}/api/v3/command/9", json={"id": 9, "status": "failed", "message": "Permission denied"})
    for _ in range(2):
        assert movies.import_and_tell(MATRIX, downloads, URL, KEY, sync.COORDINATOR) is True
    assert told == [("error", "The Matrix (1999) not imported", "Radarr's import failed: Permission denied")]
    assert movies.waiting(603, downloads)  # tried again at the next sync, never downloaded again
    assert movies.read_state(sync.COORDINATOR)["603"]["failed"]["why"] == "Radarr's import failed: Permission denied"


@responses.activate
def test_an_import_radarr_ended_without_the_file_is_told_and_left_to_the_person(env):
    sync, movies, downloads, fake, told = env
    folder = waiting_file(downloads)
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})

    def scan(request):
        (folder / "film.mkv").unlink()  # taken, but not to this movie
        return 201, {}, json.dumps({"id": 9})

    responses.add_callback(responses.POST, f"{URL}/api/v3/command", callback=scan)
    responses.get(f"{URL}/api/v3/command/9", json={"id": 9, "status": "completed", "message": "Unknown movie"})
    assert movies.import_and_tell(MATRIX, downloads, URL, KEY, sync.COORDINATOR) is True
    why = "Radarr finished the import but The Matrix (1999) has no new file: Unknown movie"
    assert told[0][2] == why
    radarr_list([{**MATRIX, "hasFile": False}])
    assert movies.sync_movies() == 0 and fake.recorded("jobs.start") == []  # not downloaded again and again
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, sync.COORDINATOR)] == [("missing", why)]


@responses.activate
def test_a_movie_radarr_got_elsewhere_is_not_imported_over(env):
    sync, movies, downloads, _, _ = env
    waiting_file(downloads)
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": True, "movieFile": {"id": 5}})
    assert movies.import_movie(MATRIX, downloads, URL, KEY, sync.COORDINATOR) is None
    assert [c.request.method for c in responses.calls] == ["GET"]
    assert movies.waiting(603, downloads)  # kept for a look by hand


@responses.activate
def test_radarrs_words_never_carry_its_api_key_to_the_state_the_log_or_a_notification(env, capsys):
    sync, movies, downloads, _, told = env
    folder = waiting_file(downloads)
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})
    responses.post(f"{URL}/api/v3/command", json={"id": 9}, status=201)
    responses.get(f"{URL}/api/v3/command/9", json={"id": 9, "status": "failed", "exception": f"Key {KEY.upper()} bad"})
    assert movies.import_and_tell(MATRIX, downloads, URL, KEY, sync.COORDINATOR) is True
    assert told[-1][2] == "Radarr's import failed: Key ••• bad"

    responses.reset()  # Radarr takes the file, yet not to this movie: its cause kept
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})

    def scan(request):
        (folder / "film.mkv").unlink()
        return 201, {}, json.dumps({"id": 10})

    responses.add_callback(responses.POST, f"{URL}/api/v3/command", callback=scan)
    responses.get(f"{URL}/api/v3/command/10", json={"id": 10, "status": "completed", "message": f"{KEY} refused"})
    assert movies.import_and_tell(MATRIX, downloads, URL, KEY, sync.COORDINATOR) is True
    state = movies.read_state(sync.COORDINATOR)["603"]
    assert state["failed"]["why"].endswith("has no new file: ••• refused")
    shown = json.dumps(state) + json.dumps(told) + capsys.readouterr().out
    assert KEY.lower() not in shown.lower()


@responses.activate
def test_a_scan_whose_check_failed_is_checked_again_by_the_sync(env):
    sync, movies, downloads, _, told = env
    folder = waiting_file(downloads)
    looks = {"n": 0}

    def movie_now(request):
        looks["n"] += 1
        if looks["n"] == 2:  # the check after the scan: Radarr out of reach just then
            raise requests.ConnectionError("refused")
        return 200, {}, json.dumps({**MATRIX, "hasFile": False})

    responses.add_callback(responses.GET, f"{URL}/api/v3/movie/1", callback=movie_now)

    def scan(request):
        (folder / "film.mkv").unlink()  # Radarr took the file
        return 201, {}, json.dumps({"id": 9})

    responses.add_callback(responses.POST, f"{URL}/api/v3/command", callback=scan)
    responses.get(f"{URL}/api/v3/command/9", json={"id": 9, "status": "completed"})
    assert movies.import_and_tell(MATRIX, downloads, URL, KEY, sync.COORDINATOR) is True
    assert movies.read_state(sync.COORDINATOR)["603"]["pending"]["old"] is None

    radarr_list([{**MATRIX, "hasFile": False}])
    assert movies.sync_movies() == 0  # Radarr may still be importing it: waited for
    assert "pending" in movies.read_state(sync.COORDINATOR)["603"]

    # Radarr has it now: recorded as imported, the check done
    responses.replace(responses.GET, f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": True, "movieFile": {"id": 77}})
    assert movies.sync_movies() == 0
    state = movies.read_state(sync.COORDINATOR)["603"]
    assert "pending" not in state and state["imported"]["file"] == 77


@responses.activate
def test_a_scan_left_unchecked_past_the_import_wait_without_a_file_is_a_failure_told_once(env):
    sync, movies, _, _, told = env
    movies.change_state(sync.COORDINATOR, 603, pending={"old": None, "at": 1, "url": URL})
    radarr_list([{**MATRIX, "hasFile": False}])
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})
    assert movies.sync_movies() == 1
    state = movies.read_state(sync.COORDINATOR)["603"]
    assert "pending" not in state and "has no new file" in state["failed"]["why"]
    assert movies.sync_movies() == 0 and len(told) == 1


@responses.activate
def test_a_scan_cut_short_while_its_file_waits_is_never_sent_twice(env):
    sync, movies, downloads, _, _ = env
    waiting_file(downloads)
    movies.change_state(sync.COORDINATOR, 603, pending={"old": None, "at": time.time(), "url": URL})
    radarr_list([{**MATRIX, "hasFile": False}])
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})
    assert movies.sync_movies() == 0
    assert all(c.request.method == "GET" for c in responses.calls)
    assert "pending" in movies.read_state(sync.COORDINATOR)["603"]


@responses.activate
def test_a_scan_left_unchecked_on_a_radarr_since_replaced_is_dropped_untold(env):
    sync, movies, _, _, told = env
    movies.change_state(sync.COORDINATOR, 603, pending={"old": None, "at": time.time(), "url": "http://old:7878"})
    # the Radarr set up now has a file for it, never this scan's
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": True, "movieFile": {"id": 5}})
    assert movies.import_and_tell(MATRIX, Path("/nowhere"), URL, KEY, sync.COORDINATOR) is False
    state = movies.read_state(sync.COORDINATOR)["603"]
    assert told == [] and "pending" not in state and "imported" not in state


@responses.activate
def test_a_scan_left_unchecked_for_a_movie_radarr_no_longer_misses_is_dropped(env):
    sync, movies, _, _, _ = env
    movies.change_state(sync.COORDINATOR, 603, pending={"old": None, "at": 1})
    radarr_list([{**MATRIX, "hasFile": True}])
    assert movies.sync_movies() == 0
    assert "pending" not in movies.read_state(sync.COORDINATOR)["603"]


@responses.activate
def test_the_import_is_checked_on_the_radarr_set_up_now_by_the_movies_tmdb_id(env):
    sync, movies, downloads, _, _ = env
    folder = waiting_file(downloads)
    # the Radarr set up since the download: its movie 1 is another film, The Matrix is its 42
    responses.get(f"{URL}/api/v3/movie/1", json={**THING, "id": 1, "hasFile": True, "movieFile": {"id": 5}})
    imported = {"done": False}
    responses.add_callback(
        responses.GET,
        f"{URL}/api/v3/movie/42",
        callback=lambda _: (
            200,
            {},
            json.dumps({**MATRIX, "id": 42, "hasFile": imported["done"], "movieFile": {"id": 78}}),
        ),
    )
    responses.get(f"{URL}/api/v3/movie", json=[{**MATRIX, "id": 42, "hasFile": False}])

    def scan(request):
        (folder / "film.mkv").unlink()
        imported["done"] = True
        return 201, {}, json.dumps({"id": 9})

    responses.add_callback(responses.POST, f"{URL}/api/v3/command", callback=scan)
    responses.get(f"{URL}/api/v3/command/9", json={"id": 9, "status": "completed"})
    assert movies.import_movie(MATRIX, downloads, URL, KEY, sync.COORDINATOR) == 78
    assert any(c.request.url.endswith("/api/v3/movie?tmdbId=603") for c in responses.calls)


@responses.activate
def test_a_radarr_without_the_movie_is_never_sent_its_file(env):
    sync, movies, downloads, _, _ = env
    waiting_file(downloads)
    responses.get(f"{URL}/api/v3/movie/1", json={**THING, "id": 1, "hasFile": False})
    responses.get(f"{URL}/api/v3/movie", json=[{**THING, "id": 1}])
    with pytest.raises(RuntimeError, match="no movie with TMDB id 603"):
        movies.import_movie(MATRIX, downloads, URL, KEY, sync.COORDINATOR)
    assert all(c.request.method == "GET" for c in responses.calls) and movies.waiting(603, downloads)


def test_one_import_of_a_movie_at_a_time(env, monkeypatch):
    sync, movies, downloads, _, _ = env
    ran = []
    monkeypatch.setattr(movies, "import_movie", lambda *a: ran.append(1))
    movies.importing.add(603)  # the download's follower hands it over now
    try:
        assert movies.import_and_tell(MATRIX, downloads, URL, KEY, sync.COORDINATOR) is False
    finally:
        movies.importing.discard(603)
    assert ran == []
    assert movies.import_and_tell(MATRIX, downloads, URL, KEY, sync.COORDINATOR) is False
    assert ran == [1] and movies.importing == set()


def test_each_import_that_ends_told_or_failed_is_counted_for_the_movies_screens_one_skipped_is_not(env, monkeypatch):
    sync, movies, downloads, _, _ = env
    outcomes: list = [7, OSError("Permission denied")]

    def import_movie(*a):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(movies, "import_movie", import_movie)
    monkeypatch.setattr(movies, "imports_ended", 0)
    args = (MATRIX, downloads, URL, KEY, sync.COORDINATOR)
    assert movies.import_and_tell(*args) is False  # Radarr has the file: On Disk
    assert movies.imports_ended == 1
    assert movies.import_and_tell(*args) is True  # failed: Failed, with a Retry
    assert movies.imports_ended == 2
    movies.importing.add(603)  # handed over already: this one ends nothing
    try:
        assert movies.import_and_tell(*args) is False
    finally:
        movies.importing.discard(603)
    assert movies.imports_ended == 2


def test_a_restart_never_takes_up_the_count_of_the_one_before_whatever_the_clock_says(env, monkeypatch):
    _, movies, _, _, _ = env
    monkeypatch.setattr(time, "time", lambda: 0.0)  # a clock that reads the same, or went back, at each start
    monkeypatch.setattr(time, "time_ns", lambda: 0)
    starts = [importlib.reload(movies).imports_ended for _ in range(5)]
    assert len(set(starts)) == 5
    # a page reads it with Number(): whole, and exact with every import still to come
    assert all(type(start) is int and 0 <= start <= 2**52 for start in starts)


def test_a_coordinators_own_radarr_is_the_one_asked(env):
    _, movies, _, _, _ = env
    other = type(
        "Coord",
        (),
        {
            "settings_snapshot": lambda self: type(
                "S",
                (),
                {
                    "values": {
                        "radarr_url": "http://other:7878/",
                        "radarr_api_key": "other-key",
                    }
                },
            )()
        },
    )()
    assert movies.radarr_setup(other) == ("http://other:7878", "other-key")
    assert movies.radarr_setup() == (URL, KEY)


# ---- Radarr down, or none set up ----


@responses.activate
def test_radarr_down_stops_the_movie_sync_told_once_without_the_key(env):
    sync, movies, _, _, told = env
    responses.get(f"{URL}/api/v3/movie", body=requests.ConnectionError("refused"))
    assert movies.sync_movies() == 1
    assert movies.sync_movies() == 1
    assert len(told) == 1 and told[0][1] == "DownStream movie sync stopped"
    assert "Can't reach Radarr" in told[0][2] and KEY not in told[0][2]


@responses.activate
def test_without_radarr_nothing_is_asked_and_the_movies_survive_a_save_of_the_page(env, monkeypatch, tmp_path):
    sync, movies, _, fake, _ = env
    monkeypatch.setitem(sync.SETTINGS, "radarr_url", "")
    assert movies.sync_movies() == 0
    assert len(responses.calls) == 0 and movies.read_state(sync.COORDINATOR) == {}
    assert fake.recorded("catalogue.search") == [] and sync.job_store().load() == ()
    set_config(sync, movies={603: {"service": "RTLP", "title": "https://rtl/matrix"}})
    config = sync.CONFIG_STORE.read_normalized()
    assert config["movies"] == {603: {"service": "RTLP", "title": "https://rtl/matrix"}}
    sync.CONFIG_STORE.write(config)
    assert yaml.safe_load(sync.CONFIG_FILE.read_text())["movies"][603]["title"] == "https://rtl/matrix"


# ---- The page (#132): the list, a movie's preferences, a search and a download asked for by hand ----

PROXY = "http://user:hunter2@proxy:3128"


@responses.activate
def test_listing_shows_only_the_current_radarr_files_display_details(env):
    sync, movies, *_ = env
    file = {
        "id": 5,
        "path": "/private/movies/film.mkv",
        "relativePath": "film.mkv",
        "size": 12_500_000_000,
        "releaseGroup": "NTb",
        "mediaInfo": {
            "resolution": "3840x1600",
            "videoCodec": "HEVC",
            "videoDynamicRangeType": "DV HDR10",
            "videoBitrate": 18_500_000,
            "audioCodec": "EAC3",
            "audioChannels": 5.1,
            "audioLanguages": "eng/fre/eng/und",
            "subtitles": "eng/spa",
            "other": "private",
        },
    }
    radarr_list([{**MATRIX, "hasFile": True, "movieFile": file}, {**THING, "hasFile": False, "movieFile": file}])
    matrix, thing = movies.listing(URL, KEY, sync.COORDINATOR)
    assert len(responses.calls) == 1
    assert "private" not in json.dumps(matrix) and "film.mkv" not in json.dumps(matrix)
    assert thing.get("file") is None
    details = matrix["file"]
    assert details["height"] == 2160 and details["track"]["range"] == "DV"
    assert details["videoBitrate"] == 18_500_000
    assert details["audioLanguages"] == ["en", "fr"] and details["subtitles"] == ["en", "es"]
    assert (details["size"], details["releaseGroup"]) == (12_500_000_000, "NTb")


@responses.activate
def test_listing_uses_dimensions_and_average_bitrate_and_skips_unknown_details(env):
    sync, movies, *_ = env
    info = {"width": 1920, "height": 800, "videoBitrate": 0, "runTime": "2:00:00"}
    radarr_list(
        [
            {**MATRIX, "hasFile": True, "movieFile": {"size": 9_000_000_000, "mediaInfo": info}},
            {**THING, "hasFile": True, "movieFile": {"id": 3, "mediaInfo": None}},
        ]
    )
    matrix, thing = movies.listing(URL, KEY, sync.COORDINATOR)
    assert matrix["file"]["height"] == 1080
    assert matrix["file"]["averageBitrate"] == 10_000_000
    assert thing["status"] == "imported" and thing.get("file") is None


@responses.activate
def test_movie_release_dates_keep_radarrs_calendar_day_or_are_unknown(env):
    sync, movies, *_ = env
    radarr_list(
        [
            {
                **MATRIX,
                "inCinemas": "2024-02-29",
                "digitalRelease": "2024-03-01T00:00:00+11:00",
                "physicalRelease": "2024-12-31T23:59:59.999Z",
            },
            {**THING, "inCinemas": "2023-02-29", "digitalRelease": "2024-01-08Tbad", "physicalRelease": 20240101},
            {"tmdbId": 604, "title": "Undated", "digitalRelease": None},
        ]
    )
    assert {
        m["tmdbId"]: (m["inCinemas"], m["digitalRelease"], m["physicalRelease"])
        for m in movies.listing(URL, KEY, sync.COORDINATOR)
    } == {603: ("2024-02-29", "2024-03-01", "2024-12-31"), 1091: (None, None, None), 604: (None, None, None)}


@responses.activate
def test_the_page_lists_each_movie_where_it_stands_without_its_options(env, monkeypatch):
    sync, movies, downloads, _, _ = env
    set_config(
        sync,
        movies={
            603: {"service": "RTLP", "options": {"--proxy": PROXY}, "service_options": {"p": "x"}, "audio": ["en"]},
            604: {"service": "RTLP", "hold": True},  # an older DownStream's hold: no more than a missing movie
        },
    )
    poster = {"coverType": "poster", "remoteUrl": "https://image/603.jpg"}
    radarr_list(
        [
            {**MATRIX, "hasFile": True, "images": [poster]},
            *({"id": i, "tmdbId": i, "title": f"M{i}", "monitored": True, "hasFile": False} for i in (604, 605, 606)),
            {"id": 607, "tmdbId": 607, "title": "Not set up", "year": 2001, "monitored": False, "hasFile": False},
        ]
    )
    movies.change_state(sync.COORDINATOR, 606, failed={"why": f"Radarr said {KEY}", "at": 1})
    monkeypatch.setattr(movies, "active_movies", lambda coord: {605})
    listed = {m["tmdbId"]: m for m in movies.listing(URL, KEY, sync.COORDINATOR)}
    assert {t: (m["status"], m["why"]) for t, m in listed.items()} == {
        603: ("imported", ""),
        604: ("missing", ""),
        605: ("downloading", ""),
        606: ("missing", "Radarr said •••"),  # Radarr's words, never its key
        607: ("missing", ""),
    }
    assert listed[603]["setup"] == {}
    assert listed[603]["poster"] == "https://image/603.jpg"
    assert (listed[607]["setup"], listed[607]["search"], listed[607]["waiting"]) == ({}, None, False)
    assert PROXY not in json.dumps(listed)
    assert all({"options", "service_options"}.isdisjoint({**m, **m["setup"]}) for m in listed.values())


@responses.activate
def test_a_failed_import_whose_file_waits_offers_a_retry(env):
    sync, movies, downloads, _, _ = env
    coord = sync.COORDINATOR
    set_config(sync, movies={603: {"ladder": "off", "audio": "en", "subtitles": "fr"}})
    radarr_list([{**MATRIX, "hasFile": False}])
    waiting_file(downloads)
    assert [(m["status"], m["why"], m["setup"]) for m in movies.listing(URL, KEY, coord)] == [
        ("downloading", "", {"ladder": "off"})  # waits for Radarr's import
    ]
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})
    responses.post(f"{URL}/api/v3/command", json={"id": 9}, status=201)
    responses.get(f"{URL}/api/v3/command/9", json={"id": 9, "status": "failed", "message": "Permission denied"})
    assert movies.import_and_tell(MATRIX, downloads, URL, KEY, coord) is True
    assert movies.waiting(603, downloads)
    why = "Radarr's import failed: Permission denied"
    assert [(m["status"], m["why"], m["waiting"]) for m in movies.listing(URL, KEY, coord)] == [
        ("missing", why, True)  # a Retry of the import
    ]
    movies.importing.add(603)  # the next sync hands it to Radarr again: downloading, not failed, meanwhile
    try:
        assert [m["status"] for m in movies.listing(URL, KEY, coord)] == ["downloading"]
    finally:
        movies.importing.discard(603)


def failed_job(sync, movies, downloads, fake, cause: str = "") -> jobs.DownstreamJob:
    """The Matrix's job, admitted and failed before any video; its run's card tells `cause`."""
    from dataclasses import replace

    config = sync.read_file()
    request = movies.movie_request({}, MATRIX, "RTLP", "m1", config, downloads, fake.sync())
    store = sync.job_store()
    added = store.admit(request)
    assert isinstance(added, jobs.Added)
    job = next(j for j in store.load() if j.id == added.job_id)
    job = replace(job, state="failed", children=tuple(replace(c, state="failed") for c in job.children))
    store.save([job])
    if cause:
        sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        card = {"id": "20990101-000000-000000-direct-x", "batch": job.id, "outcome": "failed", "cause": cause}
        (sync.RUNS_DIR / f"{card['id']}.json").write_text(json.dumps(card), encoding="utf-8")
    return job


@responses.activate
def test_a_download_that_failed_before_any_video_shows_failed_with_its_cause_and_a_retry(env):
    sync, movies, downloads, fake, _ = env
    coord = sync.COORDINATOR
    radarr_list([{**MATRIX, "hasFile": False}])
    movies.change_state(coord, 603, failed={"why": "Radarr's import failed: Permission denied", "at": 1})  # older
    failed_job(sync, movies, downloads, fake, cause=f"Licence refused by {KEY}")
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, coord)] == [
        ("missing", "Licence refused by •••")  # the newer failure, Radarr's key never shown: a Retry
    ]
    movies.change_state(coord, 603, failed={"why": "Radarr's import failed: later", "at": time.time() + 60})
    assert [m["why"] for m in movies.listing(URL, KEY, coord)] == ["Radarr's import failed: later"]  # told since


@responses.activate
def test_an_import_radarr_may_still_be_doing_outranks_an_older_failed_download(env):
    sync, movies, downloads, fake, _ = env
    coord = sync.COORDINATOR
    radarr_list([{**MATRIX, "hasFile": False}])
    failed_job(sync, movies, downloads, fake, cause="Licence refused")
    movies.change_state(coord, 603, pending={"old": None, "at": time.time(), "url": URL})
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, coord)] == [("downloading", "")]
    movies.change_state(coord, 603, pending=None)  # Radarr refused the scan: the failure shows, with its Retry
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, coord)] == [("missing", "Licence refused")]


@responses.activate
def test_a_run_card_whose_batch_is_no_id_is_passed_over(env):
    sync, movies, downloads, fake, _ = env
    coord = sync.COORDINATOR
    radarr_list([{**MATRIX, "hasFile": False}])
    failed_job(sync, movies, downloads, fake)
    sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    card = {"id": "20990102-000000-000000-direct-y", "batch": {"id": "x"}, "outcome": "failed", "cause": "odd"}
    (sync.RUNS_DIR / f"{card['id']}.json").write_text(json.dumps(card), encoding="utf-8")
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, coord)] == [("missing", "The download failed")]


@responses.activate
def test_a_failed_download_without_its_cause_still_shows_failed_until_imported_or_downloading_again(env):
    sync, movies, downloads, fake, _ = env
    coord = sync.COORDINATOR
    job = failed_job(sync, movies, downloads, fake)
    radarr_list([{**MATRIX, "hasFile": False}])
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, coord)] == [("missing", "The download failed")]
    responses.replace(responses.GET, f"{URL}/api/v3/movie", json=[{**MATRIX, "hasFile": True}])
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, coord)] == [("imported", "")]
    responses.replace(responses.GET, f"{URL}/api/v3/movie", json=[{**MATRIX, "hasFile": False}])
    waiting_file(downloads)  # a video it left after all: handed to Radarr, not a failed download
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, coord)] == [("downloading", "")]
    for f in downloads.rglob("*.mkv"):
        f.unlink()
    assert isinstance(sync.job_store().admit(job.request), jobs.Added)  # a newer download of it runs
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, coord)] == [("downloading", "")]


@responses.activate
def test_an_import_whose_poll_lost_radarr_after_it_started_shows_downloading_until_it_settles(env):
    sync, movies, downloads, _, _ = env
    coord = sync.COORDINATOR
    radarr_list([{**MATRIX, "hasFile": False}])
    waiting_file(downloads)
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})
    responses.post(f"{URL}/api/v3/command", json={"id": 9}, status=201)
    polls = {"n": 0}

    def command(request):  # Radarr starts the import, then is out of reach for the next poll
        polls["n"] += 1
        if polls["n"] == 1:
            return 200, {}, json.dumps({"id": 9, "status": "started"})
        raise requests.ConnectionError("refused")

    responses.add_callback(responses.GET, f"{URL}/api/v3/command/9", callback=command)
    assert movies.import_and_tell(MATRIX, downloads, URL, KEY, coord) is True
    state = movies.read_state(coord)["603"]
    assert state["pending"] and state["failed"]["why"]
    # Radarr may still be importing it: downloading, not a failure to Retry
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, coord)] == [("downloading", "")]

    # past the import wait without a file: the failure stands, with its Retry
    movies.change_state(coord, 603, pending={**state["pending"], "at": 1})
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, coord)] == [("missing", state["failed"]["why"])]


@responses.activate
def test_a_scan_radarr_refused_or_may_have_queued_shows_failed_or_downloading(env):
    sync, movies, downloads, _, _ = env
    coord = sync.COORDINATOR
    radarr_list([{**MATRIX, "hasFile": False}])
    waiting_file(downloads)
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})
    refused = responses.post(f"{URL}/api/v3/command", json={"message": "Path is invalid"}, status=400)
    assert movies.import_and_tell(MATRIX, downloads, URL, KEY, coord) is True
    state = movies.read_state(coord)["603"]
    # Radarr queued nothing: no scan to check, the failure shown with its Retry
    assert not state.get("pending")
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, coord)] == [("missing", state["failed"]["why"])]

    responses.remove(refused)
    responses.post(f"{URL}/api/v3/command", body=requests.Timeout("read timed out"))
    assert movies.import_and_tell(MATRIX, downloads, URL, KEY, coord) is True
    # Radarr may have queued the scan before the reply was lost: checked, never sent twice
    assert movies.read_state(coord)["603"]["pending"]
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, coord)] == [("downloading", "")]


@responses.activate
def test_a_retry_that_cant_start_keeps_the_last_failure(env, monkeypatch):
    sync, movies, _, _, _ = env
    coord = sync.COORDINATOR
    radarr_list([{**MATRIX, "hasFile": False}])
    failed = {"why": "Radarr's import failed: Permission denied", "at": 1}
    movies.change_state(coord, 603, failed=failed)
    monkeypatch.setattr(movies, "dispatch", lambda request, c: None)
    with pytest.raises(movies.NotNow, match="queued already"):
        movies.download_now(603, coord)
    assert movies.read_state(coord)["603"]["failed"] == failed


def test_a_state_file_that_cant_be_read_now_is_never_written_over(env, monkeypatch):
    sync, movies, _, _, _ = env
    coord = sync.COORDINATOR
    # 1. Unreadable legacy movies.json aborts migration and leaves the file intact.
    legacy = movies.state_path(coord).resolve(strict=False)
    legacy.write_text(json.dumps({"603": {"failed": {"why": "Radarr's import failed", "at": 1}}}), encoding="utf-8")
    before_bytes = legacy.read_bytes()
    real_read_text = Path.read_text

    def unreadable(self, *args, **kwargs):
        if self.resolve(strict=False) == legacy:
            raise PermissionError(13, "The share is gone for a moment")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    with pytest.raises(movies.state_db.StateDBError):
        movies.change_state(coord, 604, failed={"why": "Not found", "at": 1})
    assert legacy.read_bytes() == before_bytes
    assert not coord.state_db().is_migrated(movies.state_db.MOVIES_STORE)

    # 2. Once migrated, a corrupt SQLite row raises StateDBError on write without overwriting existing state.
    monkeypatch.setattr(Path, "read_text", real_read_text)
    movies.change_state(coord, 604, failed={"why": "Not found", "at": 2})
    db = coord.state_db()
    with db.write() as conn:
        conn.execute("UPDATE movies_state SET payload_json = ? WHERE tmdb_id = ?", ("{corrupt", "603"))
    with pytest.raises(movies.state_db.StateDBError):
        movies.change_state(coord, 603, pending={"old": None, "at": 3})
    assert movies.read_movie_state(coord, 604)["failed"]["why"] == "Not found"


def join_downloads(sync) -> None:
    for thread in list(sync.COORDINATOR.sync_threads):
        thread.join(10)


def sent_by(movies, monkeypatch) -> list[jobs.NormalizedJobRequest]:
    """The jobs admitted from now on, none of them run."""
    sent: list[jobs.NormalizedJobRequest] = []
    done = threading.Thread(target=lambda: None)
    done.start()
    monkeypatch.setattr(movies, "dispatch", lambda request, c: sent.append(request) or done)
    return sent


@responses.activate
def test_a_download_asked_for_takes_the_best_match_on_the_ladder_and_forgets_the_last_failure(env, monkeypatch):
    sync, movies, _, fake, _ = env
    set_config(sync, quality_ladders=[LADDER], settings={"quality_ladder": "4K first"})
    on_services(fake, {"AA": [video(2160, "HDR10")], "BB": [video(1080)], "CC": [video(2160, "DV")]})
    radarr_list([{**MATRIX, "hasFile": False}])
    old = {"why": "Not found", "at": 1, "for": ["RTLP", ""]}
    movies.change_state(sync.COORDINATOR, 603, failed=old, stopped=old, miss=old)
    sent = sent_by(movies, monkeypatch)
    movies.download_now(603, sync.COORDINATOR)
    join_downloads(sync)
    assert [(r.service, r.title_id, r.effective_options["radarr_tmdb"]) for r in sent] == [("CC", "CC-603", 603)]
    dl = sent[0].runtime_options()["options"]
    assert (dl["--quality"], dl["--range"]) == ([2160], ["DV"])  # what the search showed is what is asked for
    assert set(movies.read_state(sync.COORDINATOR)["603"]) == {"search"}


@responses.activate
def test_a_download_from_the_service_picked_takes_the_title_the_search_matched_or_checks_it(env, monkeypatch):
    sync, movies, _, fake, _ = env
    coord = sync.COORDINATOR
    on_services(fake, {"AA": [video(2160)], "BB": [video(1080)]})
    radarr_list([{**MATRIX, "hasFile": False}])
    movies.search_movie(603, coord)
    sent = sent_by(movies, monkeypatch)
    looked = len(fake.recorded("catalogue.list_titles"))
    movies.download_now(603, coord, service="BB", title="BB-603")  # not the best, yet the one picked
    assert len(fake.recorded("catalogue.list_titles")) == looked  # matched already: not looked for again
    movies.download_now(603, coord, service="BB")  # no title: looked for on that service alone
    fake.catalogue.titles[("BB", "other")] = [{"type": "movie", "name": "The Matrix", "year": 2021}]
    with pytest.raises(sync.Unmatched, match="another film of that title"):
        movies.download_now(603, coord, service="BB", title="other")
    with pytest.raises(sync.Unmatched, match="cannot start with '-'"):
        movies.download_now(603, coord, service="BB", title="--proxy")
    with pytest.raises(sync.Unmatched, match="cannot include credentials"):
        movies.download_now(603, coord, service="BB", title="https://user:secret@host/x")
    join_downloads(sync)
    assert [(r.service, r.title_id) for r in sent] == [("BB", "BB-603")] * 2


@responses.activate
def test_a_download_with_no_match_to_take_says_what_was_found(env, monkeypatch):
    sync, movies, _, fake, _ = env
    coord = sync.COORDINATOR
    radarr_list([{**MATRIX, "hasFile": False}])
    sent = sent_by(movies, monkeypatch)
    on_services(fake, {})
    with pytest.raises(sync.Unmatched, match="No configured services to search. Connect a service in Services first"):
        movies.download_now(603, coord)
    on_services(fake, {"AA": [], "BB": []})
    fake.catalogue.search_results.clear()
    with pytest.raises(sync.Unmatched, match=r"Not found on any configured service \(AA, BB\)"):
        movies.download_now(603, coord)
    set_config(sync, quality_ladders=[LADDER], movies={603: {"ladder": "4K first"}})
    on_services(fake, {"AA": [video(720)]})
    with pytest.raises(sync.Unmatched, match="the quality ladder 4K first: AA has 720p HEVC SDR"):
        movies.download_now(603, coord)
    with pytest.raises(ValueError, match="4K first"):  # nor is it downloaded when picked: nothing outside the ladder
        movies.download_now(603, coord, service="AA", title="AA-603")
    assert sent == []


@responses.activate
def test_a_download_that_cant_start_says_why(env, monkeypatch):
    sync, movies, _, _, _ = env
    coord = sync.COORDINATOR
    radarr_list([{**MATRIX, "hasFile": False}])
    with pytest.raises(movies.NotNow, match="no movie with TMDB id 604"):
        movies.download_now(604, coord)
    monkeypatch.setattr(movies, "active_movies", lambda c: {603})
    with pytest.raises(movies.NotNow, match="downloading already"):
        movies.download_now(603, coord)
    responses.replace(responses.GET, f"{URL}/api/v3/movie", json=[{**MATRIX, "hasFile": True}])
    with pytest.raises(movies.NotNow, match="already has The Matrix"):
        movies.download_now(603, coord)


@responses.activate
def test_two_services_picked_at_once_for_a_movie_start_one_download(env, monkeypatch):
    sync, movies, _, fake, _ = env
    coord = sync.COORDINATOR
    on_services(fake, {"AA": [video(1080)], "BB": [video(1080)]})
    radarr_list([{**MATRIX, "hasFile": False}])
    movies.search_movie(603, coord)
    both, release = threading.Barrier(2, timeout=5), threading.Event()
    build = movies.movie_request
    monkeypatch.setattr(
        movies, "movie_request", lambda *a, **kw: both.wait() is None or build(*a, **kw)
    )  # both past the first look
    fake.on_call(
        "jobs.get", lambda *a, **kw: {"status": "downloading"} if not release.is_set() else {"status": "failed"}
    )
    refused: list[str] = []

    def pick(tag):
        try:
            movies.download_now(603, coord, service=tag, title=f"{tag}-603")
        except movies.NotNow as e:
            refused.append(str(e))

    picks = [threading.Thread(target=pick, args=(tag,)) for tag in ("AA", "BB")]
    for thread in picks:
        thread.start()
    for thread in picks:
        thread.join(10)
    release.set()
    join_downloads(sync)
    assert len(sync.job_store().load()) == 1 and refused == ["The Matrix (1999) is downloading already"]


@responses.activate
def test_a_download_asked_for_while_its_file_waits_retries_the_import_instead(env):
    sync, movies, downloads, fake, told = env
    folder = waiting_file(downloads)
    radarr_list([{**MATRIX, "hasFile": False}])
    radarr_takes(folder)
    movies.change_state(sync.COORDINATOR, 603, failed={"why": "Radarr's import failed: Permission denied", "at": 1})
    movies.download_now(603, sync.COORDINATOR)
    assert told == [("success", "The Matrix (1999) imported", "Radarr has its new file.")]
    assert fake.recorded("catalogue.search") == [] and fake.recorded("jobs.start") == []
    state = movies.read_state(sync.COORDINATOR)["603"]
    assert state["imported"]["file"] == 77 and "failed" not in state


@pytest.fixture
def page(env, monkeypatch):
    """web.py over the env, its Radarr set up, with a password to sign in with."""
    import asyncio

    from aiohttp.test_utils import TestClient, TestServer

    import downstream.web.web as web

    sync, movies, *_ = env
    web = importlib.reload(web)
    config = web.read_config()
    radarr_set = {**config["settings"], "radarr_url": URL, "radarr_api_key": KEY}
    web.write_config(
        {**config, "settings": radarr_set, "auth": {"password": web.hash_password("pw-for-tests"), "secret": "s" * 64}}
    )

    def run(steps):
        async def go():
            async with TestClient(TestServer(web.app)) as browser, TestClient(TestServer(web.app)) as script:
                return await steps(web, browser, script)

        return asyncio.run(go())

    return web, run


PAGE = {"X-DownStream": "1"}


@responses.activate
def test_the_movie_routes_need_a_signed_in_page_never_an_api_key(page):
    web, run = page
    radarr_list([{**MATRIX, "hasFile": False}])

    async def steps(web, browser, script):
        calls = (("get", "/api/movies"), ("put", "/api/movies/603"))
        calls += (("post", "/api/movies/603/search"), ("post", "/api/movies/603/download"))
        anonymous = [(await getattr(script, m)(p, headers=PAGE, json={})).status for m, p in calls]
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        key = (await (await browser.post("/api/api-key/new", headers=PAGE, json={"password": "pw-for-tests"})).json())[
            "key"
        ]
        keyed = [(await getattr(script, m)(p, headers={"X-Api-Key": key}, json={})).status for m, p in calls]
        listed = await browser.get("/api/movies", headers=PAGE)
        return anonymous, keyed, listed.status, await listed.text()

    anonymous, keyed, status, text = run(steps)
    assert anonymous == [401] * 4 and keyed == [401] * 4
    assert status == 200 and "The Matrix" in text and KEY not in text


def test_an_import_that_ends_while_radarr_answers_leaves_api_movies_on_the_count_before_it(page, monkeypatch):
    web, run = page

    release = threading.Event()

    def listing(*a):
        if web.movies.imports_ended:
            assert release.wait(5)
        else:
            web.movies.imports_ended = 1  # an import ends during the first read
        return []

    monkeypatch.setattr(web.movies, "imports_ended", 0)
    monkeypatch.setattr(web.radarr, "radarr_movies", listing)

    async def steps(web, browser, script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        first = await (await browser.get("/api/movies", headers=PAGE)).json()
        assert web.movies.imports_ended == 1
        try:
            warm = await (await browser.get("/api/movies", headers=PAGE)).json()
            return first, warm
        finally:
            release.set()

    expected = {"radarr": True, "movies": [], "ended": 0}
    assert run(steps) == (expected, expected)
    assert web.movies.imports_ended == 1


@responses.activate
def test_saving_a_movies_quality_keeps_its_options_and_ignores_legacy_languages(page):
    web, run = page
    sync = web.sonarr_sync
    kept = {"service_options": {"profile": "kids"}, "options": {"--proxy": PROXY}, "audio": ["de"], "subtitles": "es"}
    set_config(sync, movies={603: kept})

    async def steps(web, browser, script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        bad = await browser.put("/api/movies/603", headers=PAGE, json={"ladder": "nope"})
        body = {"ladder": "off", "audio": "en, fr", "subtitles": ["fr"], "service": "RTLP", "title": "m2", "hold": True}
        saved = await browser.put("/api/movies/603", headers=PAGE, json=body)
        new = await (await browser.put("/api/movies/700", headers=PAGE, json={"ladder": "off"})).json()
        cleared = await (await browser.put("/api/movies/700", headers=PAGE, json={})).json()
        return (bad.status, await bad.text()), saved.status, await saved.json(), new, cleared

    bad, status, saved, new, cleared = run(steps)
    assert bad[0] == 400 and "quality ladder nope" in bad[1]
    assert status == 200 and saved == {"ladder": "off"}
    films = yaml.safe_load(sync.CONFIG_FILE.read_text())["movies"]
    assert films[603] == {**saved, **kept}
    assert (new, cleared) == ({"ladder": "off"}, {}) and 700 not in films


@responses.activate
def test_a_movie_is_searched_then_downloaded_from_the_match_picked_through_the_page(page, env, monkeypatch):
    web, run = page
    fake = env[3]
    on_services(fake, {"AA": [video(2160, "DV", 24500)], "BB": [video(1080)]})
    set_config(web.sonarr_sync, movies={603: {"options": {"--proxy": PROXY}}})
    radarr_list([{**MATRIX, "hasFile": False}])
    sent = sent_by(web.movies, monkeypatch)

    async def steps(web, browser, script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        found = await browser.post("/api/movies/603/search", headers=PAGE, json={})
        listed = await (await browser.get("/api/movies", headers=PAGE)).json()
        bad = [
            (await browser.post("/api/movies/603/download", headers=PAGE, json=body)).status
            for body in (
                {"service": "NOPE"},
                {"service": "AA", "catalog": "itunes"},
                {"catalog": "subscription"},
                {"service": "ATVP", "catalog": "other"},
                {"service": "ATVP", "catalog": ["itunes"]},
                {"service": "AA", "title": "-x"},
                {"service": "AA", "title": "https://user:secret@host/x"},
                {"title": "AA-603"},
                ["AA"],
            )
        ]
        good = [
            (await browser.post("/api/movies/603/download", headers=PAGE, json=body)).status
            for body in ({"service": "BB", "title": "BB-603"}, {})
        ]
        good.append((await browser.post("/api/movies/603/download", headers=PAGE)).status)  # no body at all
        unknown = await browser.post("/api/movies/604/search", headers=PAGE, json={})
        return found.status, await found.json(), listed["movies"][0], bad, good, (unknown.status, await unknown.text())

    status, found, listed, bad, good, unknown = run(steps)
    assert status == 200 and found == listed["search"]
    assert [(m["service"], m["title"], m["quality"]) for m in found["matches"]] == [
        ("AA", "AA-603", "2160p HEVC DV · 24.5 Mbps"),
        ("BB", "BB-603", "1080p HEVC SDR"),
    ]
    assert not [w for w in ("hunter2", "options", KEY) if w in json.dumps([found, listed])]
    assert bad == [400] * 9 and good == [200] * 3
    assert [r.service for r in sent] == ["BB", "AA", "AA"]  # the one picked, then the best twice
    assert unknown == (409, "Radarr has no movie with TMDB id 604")


@responses.activate
def test_a_pick_the_ladder_no_longer_takes_is_told_as_such_never_as_radarrs_failure(page, env):
    web, run = page
    on_services(env[3], {"AA": [video(720)]})
    set_config(web.sonarr_sync, quality_ladders=[LADDER], movies={603: {"ladder": "4K first"}})
    radarr_list([{**MATRIX, "hasFile": False}])

    async def steps(web, browser, script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        refused = await browser.post("/api/movies/603/download", headers=PAGE, json={"service": "AA"})
        return refused.status, await refused.text()

    status, why = run(steps)
    assert status == 400 and "None of the quality ladder 4K first's steps is on AA" in why and "Radarr" not in why


def test_movie_language_settings_accept_ordered_codes_and_exclusions_only(page):
    web, _ = page
    malformed = ("-", "--quality", "--a-lang=en", "-e n", "en, --x", ["en"], False, None)
    unsupported = ("all, -en-US-GB", "-zzz", "zzz", "en-US-GB", "-all", "-best", "und")
    for name in ("movie_audio", "movie_subtitles"):
        for bad in (*malformed, *unsupported):
            with pytest.raises(web.web.HTTPBadRequest):
                web.check_settings({name: bad}, {})
        for codes in ("en, es, fr, en-US, pt-BR, zh-Hans", "orig, -orig, best", "all, -en-US"):
            assert web.check_settings({name: codes}, {})[name] == codes
        assert web.check_settings({name: " fr en, fr, -es -es "}, {})[name] == "fr, en, -es"
        assert web.check_settings({name: "  "}, {name: "fr"})[name] == ""


@responses.activate
def test_a_movies_setup_keeps_keys_that_are_no_id_and_merges_the_same_id_written_twice(page):
    web, run = page
    sync = web.sonarr_sync
    config = yaml.safe_load(sync.CONFIG_FILE.read_text())
    config.pop("movies", None)
    films = f"""movies:
  the-matrix: {{service: RTLP}}
  603: {{service: RTLP, options: {{"--proxy": {json.dumps(PROXY)}}}}}
  '603': {{service_options: {{profile: kids}}}}
"""  # 603 and '603': one film written twice, by hand
    sync.CONFIG_FILE.write_text(yaml.safe_dump(config, sort_keys=False) + films, encoding="utf-8")

    async def steps(web, browser, script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        saved = await browser.put("/api/movies/603", headers=PAGE, json={"ladder": "off"})
        return saved.status, await saved.json()

    assert run(steps) == (200, {"ladder": "off"})
    assert yaml.safe_load(sync.CONFIG_FILE.read_text())["movies"] == {
        "the-matrix": {"service": "RTLP"},
        603: {
            "service": "RTLP",  # an older DownStream's: not the page's to set or drop
            "ladder": "off",
            "options": {"--proxy": PROXY},
            "service_options": {"profile": "kids"},
        },
    }


def test_a_movies_setup_is_saved_on_the_requests_own_coordinator(page, tmp_path):
    import asyncio

    from aiohttp.test_utils import TestClient, TestServer

    web, _ = page
    coord = web.JobCoordinator(data_dir=tmp_path / "alt")
    coord.set_engine(web.sonarr_sync.ENGINE)  # the fake Downloader, which lists RTLP
    auth = {"password": web.hash_password("another-horse-battery"), "secret": "c" * 64}
    coord.config_store.write(
        {"auth": auth, "settings": {}, "movies": {603: {"audio": ["en"]}}},
        writer=web.write_atomic,
        serializer=web._dump_config_preserving_comments,
    )
    default_movies = web.read_config()["movies"]

    async def go():
        async with TestClient(TestServer(web.build_app(coordinator=coord, register_loops=False))) as client:
            cookies = {web.SESSION_COOKIE: web.session_value(coord.config_store.read_auth())}
            body = {"ladder": "off"}
            saved = await client.put("/api/movies/603", headers=PAGE, cookies=cookies, json=body)
            return saved.status, await saved.json()

    assert asyncio.run(go()) == (200, {"ladder": "off"})
    assert web.read_config(coord)["movies"] == {603: {"audio": ["en"], "ladder": "off"}}
    assert web.read_config()["movies"] == default_movies  # the process's own config is left as it was


def test_list_tracks_options_survive_real_served_plan_without_service_params(env):
    from downstream.downloader.core.run_plan import served_plan

    sync, movies, _, fake, _ = env
    on_services(fake, {"AA": [video(2160, "DV", 24000)]})
    movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    asked = fake.recorded("catalogue.list_tracks")[0][1]["options"]
    assert asked["service_params"] == {} and asked["range_fallback"] is True
    plan = served_plan(asked, flat=frozenset())
    assert {r.name for r in plan.params["range_"]} >= {"DV", "HDR10", "SDR"}
    assert plan.params["range_fallback"] is True


def test_empty_malformed_and_tracking_only_cookie_files_do_not_count_as_connected(env, tmp_path):
    sync, movies, _, fake, _ = env
    cookie_dir = tmp_path / "cookies"
    cookie_dir.mkdir()
    (cookie_dir / "EMPTY.txt").write_text("", encoding="utf-8")
    (cookie_dir / "BAD.txt").write_text("not a netscape cookie file\n", encoding="utf-8")
    (cookie_dir / "NOISE.txt").write_text(
        "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tTRUE\t2500000000\t_ga\tGA1.2.1\n",
        encoding="utf-8",
    )
    (cookie_dir / "GOOD.txt").write_text(
        "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tTRUE\t2500000000\tsession_id\tabc\n",
        encoding="utf-8",
    )
    fake.catalogue.services = [{"tag": t, "has_search": True} for t in ("EMPTY", "BAD", "NOISE", "GOOD")]
    sync.SETTINGS["cookies_dir"] = str(cookie_dir)
    assert movies.configured_services(sync.read_file(), sync.COORDINATOR) == ["GOOD"]


def test_search_prioritizes_matching_ids_before_title_filter_and_drops_credential_locators(env):
    sync, movies, _, fake, _ = env
    fake.catalogue.search_results[("RTLP", "The Matrix")] = [
        {"title": "The Matrix", "id": "https://user:secret@rtl/matrix"},
        {"title": "The Matrix", "id": "https://rtl/matrix?token=secret-tok"},
        {"title": "The Matrix", "id": "https://rtl/matrix#access_token=frag-tok"},
        {"title": "Matrix (Director's Cut)", "id": "localized-hit", "tmdb_id": "603"},
    ]
    fake.catalogue.titles[("RTLP", "localized-hit")] = [
        {"type": "movie", "name": "Matrix (Director's Cut)", "year": 1999, "tmdb_id": "603"}
    ]
    found = find(movies, sync, fake, {"service": "RTLP"}, MATRIX)
    assert found == {"title": "localized-hit", "name": "Matrix (Director's Cut)", "year": 1999, "how": "id"}
    assert [a[1] for a, _ in fake.recorded("catalogue.list_titles")] == ["localized-hit"]


def test_uncached_picked_title_rejects_different_film_from_the_same_year(env):
    sync, movies, _, fake, _ = env
    fake.catalogue.titles[("RTLP", "wrong-film")] = [{"type": "movie", "name": "Fight Club", "year": 1999}]
    with pytest.raises(sync.Unmatched, match="Fight Club"):
        find(movies, sync, fake, {"service": "RTLP", "title": "wrong-film"}, MATRIX)


def test_movie_generate_dv_false_override_beats_downloader_yaml_default(env):
    sync, movies, _, fake, _ = env
    fake.system.engine_config = EngineConfig(dl={"generate_dv": True}, cdm={"default": "local_wvd"})
    hybrid = {"name": "Hybrid", "steps": [{"codec": "", "range": "HYBRID", "min": 2160, "max": 0}]}
    set_config(
        sync,
        quality_ladders=[hybrid],
        settings={"quality_ladder": "Hybrid"},
        movies={603: {"options": {"--generate-dv": False}}},
    )
    on_services(fake, {"AA": [video(2160, "HDR10P", 20000)]})
    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    assert report.matches[0].ladder_fit is False
    assert report.matches[0].track_error == "Outside quality ladder Hybrid"


def test_editing_ladder_steps_under_same_name_invalidates_cached_search(env):
    sync, movies, _, fake, _ = env
    set_config(sync, quality_ladders=[LADDER], settings={"quality_ladder": "4K first"})
    on_services(fake, {"AA": [video(1080, "SDR", 8000)]})
    movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    own = movies.read_state(sync.COORDINATOR)["603"]
    assert movies.last_search(own, {}, sync.read_file()) is not None
    edited = {"name": "4K first", "steps": [{"codec": "", "range": "DV", "min": 2160, "max": 0}]}
    set_config(sync, quality_ladders=[edited], settings={"quality_ladder": "4K first"})
    assert movies.last_search(own, {}, sync.read_file()) is None


@responses.activate
def test_retry_import_raises_when_radarr_refuses_scan(env):
    sync, movies, downloads, _, _ = env
    folder = downloads / "radarr-603" / "The Matrix (1999)"
    folder.mkdir(parents=True)
    (folder / "matrix.mkv").write_bytes(b"film")
    radarr_list([{**MATRIX, "hasFile": False}])
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})
    responses.post(f"{URL}/api/v3/command", status=400, json={"message": "Permission denied"})
    with pytest.raises(movies.NotNow, match="Radarr answered with an error"):
        movies.download_now(603, sync.COORDINATOR)


@responses.activate
def test_search_route_rejects_signed_in_post_without_csrf_header_before_searching(page, monkeypatch):
    web, run = page
    called = []
    monkeypatch.setattr(web.movies, "search_movie", lambda *a, **kw: called.append(a))

    async def steps(web, browser, script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        reply = await browser.post("/api/movies/603/search", json={})
        return reply.status

    assert run(steps) == 403
    assert called == []


def test_download_preflight_falls_back_when_adapter_rejects_range_filters(env):
    from downstream.downloader.core.engine.types import TrackList

    sync, movies, downloads, fake, _ = env
    set_config(sync, quality_ladders=[LADDER], settings={"quality_ladder": "4K first"})
    on_services(fake, {"AA": [video(2160, "DV", 24000)]})

    def reject_multi_range(service, title_id, *, wanted=None, options=None, remote=None, policy=None):
        if options and "range_" in options:
            raise EngineError(APIErrorCode.INVALID_PARAMETERS, "multiple ranges not supported")
        return TrackList(raw=fake.catalogue.tracks[(service, title_id)])

    fake.on_call("catalogue.list_tracks", reject_multi_range)
    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    assert report.best is not None and report.best.service == "AA"
    req = movies.movie_request({}, MATRIX, "AA", "AA-603", sync.read_file(), downloads, fake.sync())
    assert req.service == "AA" and req.runtime_options()["options"]["--quality"] == [2160]


def test_amzn_style_refusal_falls_back_to_unfiltered_for_search_and_download(env):
    sync, movies, downloads, fake, _ = env
    on_services(fake, {"AMZN": [video(1080, "SDR", 8000, "AVC")]})
    seen_options: list[dict] = []

    def amzn_list_tracks(service, title_id, *, wanted=None, options=None, remote=None, policy=None):
        opts = dict(options or {})
        seen_options.append(opts)
        if opts.get("vcodec") and opts["vcodec"] != ["AVC"]:
            raise EngineError(APIErrorCode.FILTERS_REJECTED, "Amazon playback currently supports AVC video only")
        if opts.get("range_") and opts["range_"] != ["SDR"]:
            raise EngineError(APIErrorCode.FILTERS_REJECTED, "Amazon playback currently supports SDR video only")
        return TrackList(raw=fake.catalogue.tracks[(service, title_id)])

    fake.on_call("catalogue.list_tracks", amzn_list_tracks)

    # 1. Any-range ladder accepting SDR (e.g. Up to 1080p -> range: "")
    up_to_1080 = {"name": "Up to 1080p", "steps": [{"codec": "", "range": "", "min": 0, "max": 1080}]}
    set_config(sync, quality_ladders=[up_to_1080], settings={"quality_ladder": "Up to 1080p"})
    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    assert report.best is not None and report.best.service == "AMZN"
    assert (report.best.ladder_fit, report.best.ladder_step, report.best.track_error) == (True, 1, "")
    assert (report.best.height, report.best.codec, report.best.video_range) == (1080, "AVC", "SDR")
    assert len(seen_options) == 2 and "range_" in seen_options[0] and "range_" not in seen_options[1]
    seen_options.clear()
    req = movies.movie_request({}, MATRIX, "AMZN", "AMZN-603", sync.read_file(), downloads, fake.sync())
    dl = req.runtime_options()["options"]
    assert (dl["--quality"], dl["--vcodec"], dl["--range"]) == ([1080], ["AVC"], ["SDR"])
    assert len(seen_options) == 2 and "range_" in seen_options[0] and "range_" not in seen_options[1]

    # 2. Multi-codec SDR ladder (rejects non-AVC codec list on first ask, falls back unfiltered)
    seen_options.clear()
    multi_codec = {
        "name": "1080p",
        "steps": [
            {"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080},
            {"codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080},
        ],
    }
    set_config(sync, quality_ladders=[multi_codec], settings={"quality_ladder": "1080p"})
    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    assert report.best is not None and report.best.ladder_fit is True and report.best.track_error == ""
    assert (
        len(seen_options) == 2 and seen_options[0].get("vcodec") == ["AVC", "HEVC"] and "vcodec" not in seen_options[1]
    )
    seen_options.clear()
    req = movies.movie_request({}, MATRIX, "AMZN", "AMZN-603", sync.read_file(), downloads, fake.sync())
    assert req.runtime_options()["options"]["--vcodec"] == ["AVC"]
    assert (
        len(seen_options) == 2 and seen_options[0].get("vcodec") == ["AVC", "HEVC"] and "vcodec" not in seen_options[1]
    )

    # 3. Ladder rejecting SDR marks outside-ladder rather than surfacing the refusal
    seen_options.clear()
    hdr_only = {"name": "4K DV only", "steps": [{"codec": "HEVC", "range": "DV", "min": 2160, "max": 0}]}
    set_config(sync, quality_ladders=[hdr_only], settings={"quality_ladder": "4K DV only"})
    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    assert report.best is None and len(report.matches) == 1
    assert report.matches[0].ladder_fit is False
    assert report.matches[0].track_error == "Outside quality ladder 4K DV only"
    assert (report.matches[0].height, report.matches[0].codec, report.matches[0].video_range) == (1080, "AVC", "SDR")
    assert len(seen_options) == 2 and seen_options[0].get("vcodec") == ["HEVC"] and "vcodec" not in seen_options[1]
    seen_options.clear()
    with pytest.raises(ValueError, match="None of the quality ladder 4K DV only's steps"):
        movies.movie_request({}, MATRIX, "AMZN", "AMZN-603", sync.read_file(), downloads, fake.sync())
    assert len(seen_options) == 2 and seen_options[0].get("vcodec") == ["HEVC"] and "vcodec" not in seen_options[1]

    # 4. No active ladder (ANY_VIDEO fallback during both search and download preflight)
    seen_options.clear()
    set_config(sync, quality_ladders=[up_to_1080], settings={"quality_ladder": ""})
    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    assert report.best is not None and report.best.track_error == ""
    assert (report.best.height, report.best.codec, report.best.video_range) == (1080, "AVC", "SDR")
    assert len(seen_options) == 2 and "range_" in seen_options[0] and "range_" not in seen_options[1]
    seen_options.clear()
    req = movies.movie_request({}, MATRIX, "AMZN", "AMZN-603", sync.read_file(), downloads, fake.sync())
    dl = req.runtime_options()["options"]
    assert (dl["--quality"], dl["--vcodec"], dl["--range"]) == ([1080], ["AVC"], ["SDR"])
    assert len(seen_options) == 2 and "range_" in seen_options[0] and "range_" not in seen_options[1]


def test_invalid_input_is_no_filter_refusal_and_propagates_without_a_retry(env):
    sync, movies, downloads, fake, _ = env
    up_to_1080 = {"name": "Up to 1080p", "steps": [{"codec": "", "range": "", "min": 0, "max": 1080}]}
    set_config(sync, quality_ladders=[up_to_1080], settings={"quality_ladder": "Up to 1080p"})
    on_services(fake, {"AMZN": [video(1080, "SDR", 8000, "AVC")]})

    seen_options: list[dict] = []

    def always_bad_title(service, title_id, *, wanted=None, options=None, remote=None, policy=None):
        seen_options.append(dict(options or {}))
        raise EngineError(APIErrorCode.INVALID_INPUT, "Invalid input: Prime Video title ID or URL required")

    fake.on_call("catalogue.list_tracks", always_bad_title)

    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    assert len(report.matches) == 1
    assert "Prime Video title ID or URL required" in report.matches[0].track_error
    assert len(seen_options) == 1 and "range_" in seen_options[0]

    seen_options.clear()
    with pytest.raises(EngineError, match="Prime Video title ID or URL required") as caught:
        movies.movie_request({}, MATRIX, "AMZN", "bad-id", sync.read_file(), downloads, fake.sync())
    assert caught.value.code is APIErrorCode.INVALID_INPUT
    assert len(seen_options) == 1 and "range_" in seen_options[0]


def test_search_stops_before_list_tracks_when_deadline_already_expired(env, monkeypatch):
    sync, movies, _, fake, _ = env
    on_services(fake, {"AA": [video(2160, "DV")]})
    with pytest.raises(TimeoutError, match="No answer within"):
        movies.search_service("AA", {}, MATRIX, sync.read_file(), None, sync.COORDINATOR, deadline=time.monotonic() - 1)
    assert fake.recorded("catalogue.list_tracks") == []

    # Exhausting the budget during serve_params stops before find_film starts.
    now = [100.0]
    monkeypatch.setattr(movies.time, "monotonic", lambda: now[0])

    def slow_serve_params(*a, **kw):
        now[0] = 105.0
        return {}

    monkeypatch.setattr(sync, "serve_params", slow_serve_params)
    with pytest.raises(TimeoutError, match="No answer within"):
        movies.search_service("AA", {}, MATRIX, sync.read_file(), None, sync.COORDINATOR, deadline=101.0)
    assert fake.recorded("catalogue.search") == []


def test_search_refused_filters_retry_rebounds_to_remaining_deadline(env, monkeypatch):
    import asyncio
    from downstream.downloader.core.engine.sync_adapter import SyncEngine

    sync, movies, _, fake, _ = env
    on_services(fake, {"AMZN": [video(1080, "SDR", 8000, "AVC")]})

    now = [100.0]
    monkeypatch.setattr(movies.time, "monotonic", lambda: now[0])

    recorded_timeouts: list[float | None] = []

    def tracking_runner(coro, timeout):
        recorded_timeouts.append(timeout)
        return asyncio.run(coro)

    sync.set_engine(SyncEngine(fake, runner=tracking_runner))

    def slow_reject(service, title_id, *, wanted=None, options=None, remote=None, policy=None):
        if options and "range_" in options:
            now[0] += 6.0
            raise EngineError(APIErrorCode.FILTERS_REJECTED, "Amazon playback currently supports SDR video only")
        return TrackList(raw=fake.catalogue.tracks[(service, title_id)])

    fake.on_call("catalogue.list_tracks", slow_reject)

    # First list_tracks gets 10s budget, consumes 6s -> unfiltered retry must get remaining 4s, not another 10s.
    [match] = movies.search_service("AMZN", {}, MATRIX, sync.read_file(), None, sync.COORDINATOR, deadline=110.0)
    assert match is not None and match.track_error == ""
    assert recorded_timeouts[-2:] == [10.0, 4.0]

    # When the first list_tracks call spends the entire budget, do not start the unfiltered retry at all.
    now[0] = 200.0
    retry_calls = []

    def exhaust_budget(service, title_id, *, wanted=None, options=None, remote=None, policy=None):
        retry_calls.append(dict(options or {}))
        now[0] = 212.0
        raise EngineError(APIErrorCode.FILTERS_REJECTED, "Amazon playback currently supports SDR video only")

    fake.on_call("catalogue.list_tracks", exhaust_budget)
    with pytest.raises(TimeoutError, match="No answer within"):
        movies.search_service("AMZN", {}, MATRIX, sync.read_file(), None, sync.COORDINATOR, deadline=210.0)
    assert len(retry_calls) == 1


def test_unreachable_worker_only_service_stays_in_searched_and_reports_failure(env, monkeypatch):
    sync, movies, _, fake, _ = env
    fake.catalogue.services = []
    set_config(sync, service_defaults={"REM": {"backend": "down-worker"}})
    monkeypatch.setattr(
        sync,
        "resolve_worker",
        lambda *a, **kw: (_ for _ in ()).throw(sync.JobFailed("Worker down-worker is unreachable")),
    )
    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    assert report.searched == ("REM",)
    assert len(report.failures) == 1 and report.failures[0].service == "REM"
    assert "unreachable" in report.failures[0].reason


def test_string_false_generate_dv_override_matches_between_search_and_download(env):
    sync, movies, downloads, fake, _ = env
    fake.system.engine_config = EngineConfig(dl={"generate_dv": True}, cdm={"default": "local_wvd"})
    hybrid = {"name": "Hybrid", "steps": [{"codec": "", "range": "HYBRID", "min": 2160, "max": 0}]}
    set_config(
        sync,
        quality_ladders=[hybrid],
        settings={"quality_ladder": "Hybrid"},
        movies={603: {"options": {"--generate-dv": "false"}}},
    )
    on_services(fake, {"AA": [video(2160, "HDR10P", 20000)]})
    report = movies.search_movie(603, sync.COORDINATOR, movie=MATRIX)
    assert report.matches[0].ladder_fit is False
    with pytest.raises(ValueError, match="None of the quality ladder"):
        movies.movie_request(
            movies.movie_entries(sync.read_file())[603],
            MATRIX,
            "AA",
            "AA-603",
            sync.read_file(),
            downloads,
            fake.sync(),
        )


def test_cached_report_without_ladder_stamp_is_invalidated_when_ladder_is_active(env):
    sync, movies, _, _, _ = env
    set_config(sync, quality_ladders=[LADDER], settings={"quality_ladder": "4K first"})
    legacy = {"search": {"ladder_name": "4K first", "matches": [], "searched": [], "failures": [], "searched_at": 1}}
    assert movies.last_search(legacy, {}, sync.read_file()) is None


def test_no_ladder_movie_request_propagates_best_video_track_and_active_ladder_refuses_empty_tracks(env):
    sync, movies, downloads, fake, _ = env
    on_services(fake, {"AA": [video(2160, "DV", 24000), video(720, "SDR", 3000)]})
    req = movies.movie_request({}, MATRIX, "AA", "AA-603", sync.read_file(), downloads, fake.sync())
    dl = req.runtime_options()["options"]
    assert (dl["--quality"], dl["--vcodec"], dl["--range"]) == ([2160], ["HEVC"], ["DV"])

    set_config(sync, quality_ladders=[LADDER], settings={"quality_ladder": "4K first"})
    fake.catalogue.tracks[("AA", "AA-603")] = {"episodes": []}
    with pytest.raises(ValueError, match="No tracks listed on AA"):
        movies.movie_request({}, MATRIX, "AA", "AA-603", sync.read_file(), downloads, fake.sync())


def test_older_search_report_does_not_overwrite_newer_and_radarr_metadata_change_invalidates_cache(env):
    sync, movies, _, _, _ = env
    newer = {
        "searched_at": 200.0,
        "ladder_name": "",
        "ladder_stamp": "",
        "movie_title": "The Matrix",
        "movie_year": 1999,
    }
    older = {
        "searched_at": 100.0,
        "ladder_name": "",
        "ladder_stamp": "",
        "movie_title": "The Matrix",
        "movie_year": 1999,
    }
    movies.save_search_report(sync.COORDINATOR, 603, newer)
    movies.save_search_report(sync.COORDINATOR, 603, older)
    own = movies.read_state(sync.COORDINATOR)["603"]
    assert own["search"]["searched_at"] == 200.0
    assert movies.last_search(own, {}, sync.read_file(), MATRIX) is not None
    assert movies.last_search(own, {}, sync.read_file(), {**MATRIX, "year": 2021}) is None


@responses.activate
def test_retry_import_refuses_when_import_is_already_in_progress_and_stopped_reason_shows(env):
    sync, movies, downloads, _, _ = env
    folder = downloads / "radarr-603" / "The Matrix (1999)"
    folder.mkdir(parents=True)
    (folder / "matrix.mkv").write_bytes(b"film")
    radarr_list([{**MATRIX, "hasFile": False}])
    with movies.importing_lock:
        movies.importing.add(603)
    try:
        with pytest.raises(movies.NotNow, match="already being imported"):
            movies.download_now(603, sync.COORDINATOR)
    finally:
        with movies.importing_lock:
            movies.importing.discard(603)
    status, why = movies.where(
        {**MATRIX, "hasFile": False}, {"stopped": {"why": "Radarr moved file elsewhere", "at": 1}}, set(), downloads
    )
    assert (status, why) == ("missing", "Radarr moved file elsewhere")


def test_configured_services_does_not_resolve_workers_serially_before_search(env, monkeypatch):
    sync, movies, _, fake, _ = env
    fake.catalogue.services = []
    set_config(sync, service_defaults={"REM": {"backend": "slow-worker"}})
    called = []
    monkeypatch.setattr(sync, "resolve_worker", lambda *a, **kw: called.append(a))
    assert movies.configured_services(sync.read_file(), sync.COORDINATOR) == ["REM"]
    assert called == []


def test_check_settings_preserves_service_priority(page):
    web, _ = page
    checked = web.check_settings({}, {"service_priority": ["ATVP", "STAN"]})
    assert checked["service_priority"] == ["ATVP", "STAN"]


def test_worker_routed_service_without_search_is_skipped_without_calling_search(env, monkeypatch):
    sync, movies, _, fake, _ = env
    fake.catalogue.services = [{"tag": "REM", "has_search": False}]
    set_config(sync, service_defaults={"REM": {"backend": "worker-a"}})
    monkeypatch.setattr(sync, "resolve_worker", lambda *a, **kw: ("worker-a", fake.sync()))
    assert movies.search_service("REM", {}, MATRIX, sync.read_file(), None, sync.COORDINATOR) == []
    assert fake.recorded("catalogue.search") == []


@responses.activate
def test_on_disk_movie_can_be_searched_and_redownloaded_via_manual_import(env):
    sync, movies, downloads, fake, told = env
    coord = sync.COORDINATOR
    on_services(fake, {"AA": [video(2160, "DV", 15000, "HEVC")], "BB": [video(1080, "SDR", 6000, "AVC")]})
    radarr_list([{**MATRIX, "hasFile": True, "movieFile": {"id": 5}}])

    report = movies.search_movie(603, coord)
    assert [m.service for m in report.matches] == ["AA", "BB"]

    # Without replace=True, an On Disk movie is still refused.
    with pytest.raises(movies.NotNow, match="already has The Matrix"):
        movies.download_now(603, coord, service="AA", title="AA-603")

    # Failed replacement download with no output retires replace permission and records failure for file 5.
    fake.on_call("jobs.get", lambda *a, **kw: {"status": "failed", "error_message": "stopped"})
    movies.download_now(603, coord, service="AA", title="AA-603", replace=True, reviewed_file=5)
    join_downloads(sync)
    state = movies.read_state(coord)["603"]
    assert "replace" not in state
    assert state["failed"]["old"] == 5 and state["failed"]["url"] == URL

    # A file dropped after a failed replacement is NOT auto-imported without active replace permission.
    folder = waiting_file(downloads)
    assert movies.sync_movies(coordinator=coord) == 0
    assert (folder / "film.mkv").exists()

    # Now run a real replacement where the file is produced and Radarr ManualImport replaces file 5 -> 88.
    seen = sync.seen_by("radarr_downloads", folder)
    file_path = sync.seen_by("radarr_downloads", folder / "film.mkv")
    imported = {"done": False}
    manual_bodies: list[dict] = []

    def get_movie(_req):
        file_id = 88 if imported["done"] else 5
        return 200, {}, json.dumps({**MATRIX, "hasFile": True, "movieFile": {"id": file_id}})

    def post_command(req):
        body = json.loads(req.body)
        manual_bodies.append(body)
        imported["done"] = True
        return 200, {}, json.dumps({"id": 701, "status": "completed"})

    responses.add_callback(responses.GET, f"{URL}/api/v3/movie/1", callback=get_movie)
    responses.get(
        f"{URL}/api/v3/manualimport",
        json=[
            {"path": f"{seen}/other-video.mkv", "folderName": folder.name},
            {
                "path": file_path,
                "folderName": folder.name,
                "quality": {"quality": {"id": 19, "name": "WEBDL-2160p"}},
                "languages": [{"id": 1, "name": "English"}],
                "releaseGroup": "AA",
                "indexerFlags": 0,
            },
        ],
    )
    responses.add_callback(responses.POST, f"{URL}/api/v3/command", callback=post_command)
    responses.get(f"{URL}/api/v3/command/701", json={"id": 701, "status": "completed"})

    movies.change_state(coord, 603, replace={"old": 5, "at": 10.0, "url": URL})
    # Retry without replace=True is refused even when a replacement file is waiting.
    with pytest.raises(movies.NotNow, match="already has The Matrix"):
        movies.download_now(603, coord)

    assert movies.sync_movies(coordinator=coord) == 0
    assert manual_bodies == [
        {
            "name": "ManualImport",
            "importMode": "Move",
            "files": [
                {
                    "path": file_path,
                    "movieId": 1,
                    "quality": {"quality": {"id": 19, "name": "WEBDL-2160p"}},
                    "languages": [{"id": 1, "name": "English"}],
                    "releaseGroup": "AA",
                    "indexerFlags": 0,
                    "folderName": folder.name,
                }
            ],
        }
    ]
    after = movies.read_state(coord)["603"]
    assert after["imported"]["file"] == 88 and "replace" not in after and "pending" not in after
    assert told == [("success", "The Matrix (1999) imported", "Radarr has its new file.")]


@responses.activate
def test_on_disk_replacement_guards_against_file_change_server_change_and_wrong_candidate(env):
    sync, movies, downloads, _, _ = env
    coord = sync.COORDINATOR

    # 1. File replaced externally during manualimport candidate discovery -> aborted before POST /command
    folder = waiting_file(downloads)
    file_path = sync.seen_by("radarr_downloads", folder / "film.mkv")
    movies.change_state(coord, 603, replace={"old": 5, "at": 10.0, "url": URL})
    lookups = {"n": 0}

    def movie_changes(_req):
        lookups["n"] += 1
        file_id = 5 if lookups["n"] == 1 else 99
        return 200, {}, json.dumps({**MATRIX, "hasFile": True, "movieFile": {"id": file_id}})

    responses.add_callback(responses.GET, f"{URL}/api/v3/movie/1", callback=movie_changes)
    responses.get(f"{URL}/api/v3/manualimport", json=[{"path": file_path}])
    with pytest.raises(RuntimeError, match="already replaced The Matrix"):
        movies.import_movie(MATRIX, downloads, URL, KEY, coord)
    assert "replace" not in movies.read_state(coord)["603"]

    # 2. ManualImport returns only a different video in the folder -> refused (exact path required)
    movies.change_state(coord, 603, replace={"old": 5, "at": 10.0, "url": URL})
    responses.replace(responses.GET, f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": True, "movieFile": {"id": 5}})
    responses.replace(
        responses.GET,
        f"{URL}/api/v3/manualimport",
        json=[{"path": file_path.replace("film.mkv", "other.mkv")}],
    )
    with pytest.raises(RuntimeError, match="no matching video file"):
        movies.import_movie(MATRIX, downloads, URL, KEY, coord)

    # 3. Replacement permission from a different Radarr server URL is ignored and retired
    movies.change_state(coord, 603, replace={"old": 5, "at": 10.0, "url": "http://other-radarr:7878"})
    assert movies.import_movie(MATRIX, downloads, URL, KEY, coord) is None
    assert "replace" not in movies.read_state(coord)["603"]

    # 4. Missing movieFile id is refused for replace=True
    radarr_list([{**MATRIX, "hasFile": True}])
    with pytest.raises(movies.NotNow, match="did not report a file id"):
        movies.download_now(603, coord, service="AA", title="AA-603", replace=True, reviewed_file=5)

    # 5. Unrelated waiting file on disk blocks fresh replace download until cleared
    responses.replace(responses.GET, f"{URL}/api/v3/movie", json=[{**MATRIX, "hasFile": True, "movieFile": {"id": 5}}])
    with pytest.raises(movies.NotNow, match="clear it before redownloading"):
        movies.download_now(603, coord, service="AA", title="AA-603", replace=True, reviewed_file=5)

    # 6. Swapping the waiting file after an initial failed import is detected and retires replace permission
    stamped = movies._file_stamp(movies.movie_root(603, downloads), folder / "film.mkv")
    movies.change_state(coord, 603, replace={"old": 5, "at": 10.0, "url": URL, "file": stamped})
    (folder / "film.mkv").write_bytes(b"different replacement payload")
    responses.replace(responses.GET, f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": True, "movieFile": {"id": 5}})
    with pytest.raises(RuntimeError, match="changed since the replacement download finished"):
        movies.import_movie(MATRIX, downloads, URL, KEY, coord)
    assert "replace" not in movies.read_state(coord)["603"]

    # 7. Orphaned replace permission (e.g. paused/restored job that failed with no output) is retired during sync
    (folder / "film.mkv").unlink()
    movies.change_state(coord, 603, replace={"old": 5, "at": 10.0, "url": URL})
    assert movies.sync_movies(coordinator=coord) == 0
    assert "replace" not in movies.read_state(coord)["603"]

    # 8. Stale retry=True with no waiting file refuses instead of starting a fresh download
    with pytest.raises(movies.NotNow, match="No download is waiting to import"):
        movies.download_now(603, coord, replace=True, retry=True, reviewed_file=5)

    # 9. Stale pending scan from a previously Missing movie does not block a fresh On Disk Redownload at admission
    movies.change_state(coord, 603, pending={"old": None, "at": 1.0, "url": URL}, replace=None)
    on_services(env[3], {"AA": [video(1080)]})
    movies.search_movie(603, coord)
    env[3].on_call("jobs.get", lambda *a, **kw: {"status": "failed", "error_message": "done"})
    before_starts = len(env[3].recorded("jobs.start"))
    movies.download_now(603, coord, service="AA", title="AA-603", replace=True, reviewed_file=5)
    join_downloads(sync)
    assert len(env[3].recorded("jobs.start")) == before_starts + 1
    assert "pending" not in movies.read_state(coord)["603"]

    # 10. Multiple waiting videos under an active replace record are refused before any ManualImport
    folder = waiting_file(downloads)
    (folder / "second.mkv").write_bytes(b"second film")
    movies.change_state(coord, 603, replace={"old": 5, "at": 10.0, "url": URL})
    with pytest.raises(RuntimeError, match="Multiple video files wait"):
        movies.import_movie(MATRIX, downloads, URL, KEY, coord)
    (folder / "second.mkv").unlink()

    # 11. File swapped during manualimport candidate discovery is caught before POST /command
    file_path = sync.seen_by("radarr_downloads", folder / "film.mkv")
    movies.change_state(coord, 603, replace={"old": 5, "at": 10.0, "url": URL})
    responses.replace(responses.GET, f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": True, "movieFile": {"id": 5}})

    def swap_during_discovery(_req):
        (folder / "film.mkv").write_bytes(b"swapped during candidate discovery")
        return 200, {}, json.dumps([{"path": file_path}])

    responses.remove(responses.GET, f"{URL}/api/v3/manualimport")
    responses.add_callback(responses.GET, f"{URL}/api/v3/manualimport", callback=swap_during_discovery)
    with pytest.raises(RuntimeError, match="changed since the replacement download finished"):
        movies.import_movie(MATRIX, downloads, URL, KEY, coord)
    assert "replace" not in movies.read_state(coord)["603"]

    # 12. finish_imports does not delete a brand-new replacement admitted after the sync snapshot was taken
    (folder / "film.mkv").unlink()
    fresh_rep = {"old": 5, "at": 999.0, "url": URL}
    movies.change_state(coord, 603, replace=fresh_rep)
    assert (
        movies.finish_imports([], URL, KEY, coord, snapshot={"603": {"pending": {"old": None, "at": 1.0, "url": URL}}})
        == 0
    )
    assert movies.read_state(coord)["603"]["replace"] == fresh_rep


@responses.activate
def test_where_and_listing_handle_on_disk_states_stale_replace_and_expired_pending(env):
    sync, movies, downloads, _, _ = env
    movie = {**MATRIX, "hasFile": True, "movieFile": {"id": 5}}
    active_rep = {"old": 5, "at": 10.0, "url": URL}

    # Active download on an On Disk movie shows Downloading
    assert movies.where(movie, {"replace": active_rep}, {603}, downloads, url=URL) == ("downloading", "")

    # Failed replacement download shows On Disk + failure reason (even after replace permission is retired)
    assert movies.where(
        movie, {"failed": {"why": "Licence refused", "at": 20.0, "old": 5, "url": URL}}, set(), downloads, url=URL
    ) == ("imported", "Licence refused")

    # Waiting replacement file with no failure shows Downloading; with failure shows On Disk + failure
    waiting_file(downloads)
    assert movies.where(movie, {"replace": active_rep}, set(), downloads, url=URL) == ("downloading", "")
    assert movies.where(
        movie,
        {"replace": active_rep, "failed": {"why": "Permission denied", "at": 20.0}},
        set(),
        downloads,
        url=URL,
    ) == ("imported", "Permission denied")

    # External replacement in Radarr (file id changed 5 -> 99) clears stale failure AND hides waiting in listing()
    changed = {**movie, "movieFile": {"id": 99}}
    movies.change_state(sync.COORDINATOR, 603, replace=active_rep, failed={"why": "Permission denied", "at": 20.0})
    radarr_list([changed])
    listed = movies.listing(URL, KEY, sync.COORDINATOR)
    assert [(m["status"], m["why"], m["waiting"]) for m in listed] == [("imported", "", False)]

    # Expired pending scan from a previously Missing movie does NOT leave On Disk stuck on Downloading
    assert movies.where(movie, {"pending": {"old": None, "at": 1.0, "url": URL}}, set(), downloads, url=URL) == (
        "imported",
        "",
    )


@responses.activate
def test_download_movie_api_validates_replace_and_allows_on_disk_redownload(env, page):
    sync, movies, downloads, fake, _ = env
    _, run = page
    on_services(fake, {"AA": [video(1080)]})
    radarr_list([{**MATRIX, "hasFile": True, "movieFile": {"id": 5}}])
    movies.search_movie(603, sync.COORDINATOR)
    release = threading.Event()
    fake.on_call(
        "jobs.get", lambda *a, **kw: {"status": "downloading"} if not release.is_set() else {"status": "failed"}
    )

    async def steps(_web, browser, _script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        bad = await browser.post(
            "/api/movies/603/download",
            headers=PAGE,
            json={"service": "AA", "title": "AA-603", "replace": "yes"},
        )
        refused = await browser.post(
            "/api/movies/603/download",
            headers=PAGE,
            json={"service": "AA", "title": "AA-603"},
        )
        ok = await browser.post(
            "/api/movies/603/download",
            headers=PAGE,
            json={"service": "AA", "title": "AA-603", "replace": True, "movieFileId": 5},
        )
        state_while_running = movies.read_state(sync.COORDINATOR)["603"].get("replace")
        return bad.status, refused.status, ok.status, state_while_running

    bad_s, refused_s, ok_s, rep = run(steps)
    release.set()
    join_downloads(sync)
    assert (bad_s, refused_s, ok_s) == (400, 409, 200)
    assert rep["old"] == 5 and rep["url"] == URL
    # Once the job failed with no output file, replace permission is retired.
    assert "replace" not in movies.read_state(sync.COORDINATOR)["603"]


def test_configured_services_includes_multi_source_series_and_source_season_pages(env, monkeypatch, tmp_path):
    sync, movies, _, fake, _ = env
    monkeypatch.setitem(sync.SETTINGS, "cookies_dir", str(tmp_path / "none"))
    fake.auth.profiles = {}
    fake.catalogue.services = [service(tag) for tag in ("STAN", "ATVP", "PMTP", "UNUSED")]
    config = {
        "series": {
            349422: {
                "sources": [
                    {
                        "service": "STAN",
                        "title": "https://stan/fbi",
                        "season_pages": {1: {"service": "PMTP", "url": "https://pmtp/s1"}},
                    },
                    {"service": "ATVP", "title": "https://tv.apple.com/fbi"},
                ]
            }
        }
    }
    assert movies.configured_services(config, sync.COORDINATOR) == ["ATVP", "PMTP", "STAN"]


def test_movie_request_resolves_proxy_precedence_and_explicit_empty_sentinels_via_resolve_dl_params(env):
    sync, movies, downloads, fake, _ = env
    assert not hasattr(sync, "_drop_yaml_proxy")

    # 1. Movie --no-proxy overrides YAML proxy, and explicit-empty sentinels clear YAML/default lists and templates.
    fake.system.config_data = EngineConfig(
        dl={
            "proxy": "http://yaml:3128",
            "proxy_download": "http://yaml-media:3128",
            "range_priority": ["DV", "HDR10"],
            "sub_track_name_template": "{language}",
            "skip_existing": True,
        },
        cdm={},
    )
    config = set_config(
        sync,
        defaults={
            "--vcodec-priority": "HEVC,AVC",
            "--acodec-priority": "EC3,AAC",
        },
        service_defaults={
            "RTLP": {
                "options": {"--workers": "4"},
                "service_options": {"--region": "au"},
            }
        },
    )
    entry = {
        "options": {
            "--no-proxy": True,
            "--no-proxy-download": True,
            "--range-priority": {"clear": True},
            "--vcodec-priority": {"clear": True},
            "--acodec-priority": "",  # legacy blank string inherits defaults instead of clearing
            "--sub-track-name-template": {"clear": True},
        },
        "service_options": {"--client": "tv"},
    }
    req = movies.movie_request(entry, MATRIX, "RTLP", "https://rtl/matrix", config, downloads, fake.sync())
    dl = req.runtime_options()["options"]
    own = req.runtime_options()["service_options"]
    assert dl["--no-proxy"] is True and "--proxy" not in dl
    assert dl["--no-proxy-download"] is True and "--proxy-download" not in dl
    assert dl["--range-priority"] == []
    assert dl["--vcodec-priority"] == []
    assert dl["--acodec-priority"] == ["EC3", "AAC"]
    assert dl["--sub-track-name-template"] == ""
    assert dl["--workers"] == 4
    assert "--skip-existing" not in dl
    assert own == {"--region": "au", "--client": "tv"}

    # 2. Higher-layer movie --proxy overrides lower-layer defaults --no-proxy.
    config_no_proxy = set_config(sync, defaults={"--no-proxy": True})
    req_proxy = movies.movie_request(
        {"options": {"--proxy": "http://movie-own:3128"}},
        MATRIX,
        "RTLP",
        "https://rtl/matrix",
        config_no_proxy,
        downloads,
        fake.sync(),
    )
    dl_proxy = req_proxy.runtime_options()["options"]
    assert dl_proxy["--proxy"] == "http://movie-own:3128"
    assert "--no-proxy" not in dl_proxy


def test_recheck_partial_merges_by_service_and_retries_failures(env, monkeypatch):
    from downstream.web import recheck

    sync, movies, _, fake, _ = env
    coord = sync.COORDINATOR
    on_services(fake, {"AA": [video(1080)], "BB": [video(2160)]})
    now = 1800000000
    calls = []
    original = movies.search_service

    def search(service, *args, **kwargs):
        calls.append(service)
        if service == "CC" and calls.count("CC") == 1:
            raise TimeoutError("no answer")
        return original(service, *args, **kwargs)

    monkeypatch.setattr(movies, "search_service", search)

    def check(services, mode="partial", movie=MATRIX, eligible=None):
        result = movies.recheck_movie(
            movie,
            coord,
            eligible or services,
            recheck.Policy(mode=mode, days=2, services=tuple(services) if eligible else ()),
            now,
            config=sync.read_file(),
            entry={},
            own=movies.read_state(coord).get("603", {}),
        )
        if result:
            report, ok = result
            movies.save_search_report(coord, 603, report)
            return ok
        return None

    assert check(["AA", "BB"])
    assert sorted(calls) == ["AA", "BB"]
    now += 86400
    assert check(["AA", "BB"]) is None
    assert check(["AA"], "full", eligible=["AA", "BB"])
    report = movies.read_state(coord)["603"]["search"]
    assert [r["service"] for r in report["matches"]] == ["BB", "AA"]
    assert report["service_searched_at"] == {"AA": 1800086400, "BB": 1800000000}
    assert report["searched_at"] == 1800000000
    now += 86400
    assert check(["AA", "BB", "CC"]) is False
    assert sorted(calls) == ["AA", "AA", "BB", "BB", "CC"]
    assert check(["AA", "BB", "CC"])
    assert calls[-1] == "CC"
    assert check(["AA", "BB", "CC"]) is None
    assert check(["AA"], "full")
    report = movies.read_state(coord)["603"]["search"]
    assert report["searched"] == ["AA"]
    assert {match["service"] for match in report["matches"]} == {"AA"}
    assert set(report["service_searched_at"]) == set(report["service_signatures"]) == {"AA"}
    assert check(["AA"], movie={**MATRIX, "year": 2000})
    assert calls[-1] == "AA"


def test_recheck_never_replaces_malformed_movie_state(env):
    sync, movies, _, _, _ = env
    coord = sync.COORDINATOR
    path = movies.state_path(coord)
    broken = '{"603": {"import":'
    path.write_text(broken)
    with pytest.raises(OSError):
        movies.save_search_reports(coord, {"604": {"searched_at": 20}}, snapshot_at=10)
    assert path.read_text() == broken


def test_recheck_normalizes_defaults_and_does_not_reuse_changed_unselected_matches(env):
    from downstream.web import recheck

    sync, movies, _, fake, _ = env
    coord = sync.COORDINATOR
    on_services(fake, {"AA": [video(1080)], "BB": [video(2160)]})
    now = 1800000000
    config = sync.read_file()
    config.pop("defaults", None)

    def refresh(policy, own):
        return movies.recheck_movie(MATRIX, coord, ["AA", "BB"], policy, now, config=config, entry={}, own=own)

    previous, ok = refresh(recheck.Policy(), {})
    assert ok and len(previous["matches"]) == 2
    config["defaults"] = {}
    assert refresh(recheck.Policy(), {"search": previous}) is None
    config["service_defaults"] = {"BB": {"worker": "changed"}}
    report, ok = refresh(recheck.Policy(mode="full", services=("AA",)), {"search": previous})
    assert ok and report["searched"] == ["AA"]
    assert [match["service"] for match in report["matches"]] == ["AA"]


def test_recheck_reprobes_when_worker_url_changes(env, monkeypatch):
    from downstream.web import recheck

    sync, movies, _, fake, _ = env
    coord = sync.COORDINATOR
    on_services(fake, {"AA": [video(1080)]})
    calls = []
    original = movies.search_service

    def search(service, *args, **kwargs):
        calls.append(service)
        return original(service, *args, **kwargs)

    monkeypatch.setattr(movies, "search_service", search)
    monkeypatch.setattr(sync, "resolve_worker", lambda service, config, coordinator=None: ("remote", fake.sync()))
    now = 1800000000
    config = {
        **sync.read_file(),
        "settings": {"workers": [{"name": "remote", "url": "https://worker-a.example", "enabled": True}]},
        "service_defaults": {"AA": {"worker": "remote"}},
    }
    first, ok = movies.recheck_movie(
        MATRIX, coord, ["AA"], recheck.Policy(days=2), now, config=config, entry={}, own={}
    )
    assert ok and calls == ["AA"]
    assert (
        movies.recheck_movie(
            MATRIX, coord, ["AA"], recheck.Policy(days=2), now + 60, config=config, entry={}, own={"search": first}
        )
        is None
    )
    repointed = {
        **config,
        "settings": {"workers": [{"name": "remote", "url": "https://worker-b.example", "enabled": True}]},
    }
    second, ok = movies.recheck_movie(
        MATRIX, coord, ["AA"], recheck.Policy(days=2), now + 60, config=repointed, entry={}, own={"search": first}
    )
    assert ok and calls == ["AA", "AA"]
    assert second["service_signatures"]["AA"] != first["service_signatures"]["AA"]


def test_movies_sqlite_migration_decoupled_from_jobs_lock_cache_token_and_freshness(env, tmp_path):
    sync, movies, _, _, _ = env
    coord = sync.COORDINATOR

    # 1. Legacy movies.json migrates on first access and archives to movies.json.migrated.
    legacy = movies.state_path(coord)
    legacy.write_text(
        json.dumps(
            {
                "603": {"failed": {"why": "old", "at": 1}, "search": {"searched_at": 100.0, "matches": []}},
                "604": {"imported": {"file": 9, "at": 50}},
            }
        ),
        encoding="utf-8",
    )
    assert movies.read_movie_state(coord, 603)["failed"]["why"] == "old"
    assert not legacy.exists()
    assert (tmp_path / "movies.json.migrated").is_file()

    # 2. coord._movies_cache reuses same snapshot when unchanged and invalidates on write.
    snap1 = movies.read_state(coord)
    snap2 = movies.read_state(coord)
    assert snap1 is snap2
    movies.change_state(coord, 604, imported={"file": 10, "at": 55})
    snap3 = movies.read_state(coord)
    assert snap3 is not snap1 and snap3["604"]["imported"]["file"] == 10

    # 3. change_state and save_search_reports do NOT acquire coord.jobs_lock.
    lock_held = threading.Event()
    release_lock = threading.Event()

    def hold_jobs_lock():
        with coord.jobs_lock:
            lock_held.set()
            release_lock.wait(timeout=5.0)

    holder = threading.Thread(target=hold_jobs_lock)
    holder.start()
    try:
        assert lock_held.wait(timeout=5.0)
        movies.change_state(coord, 603, pending={"old": 1, "at": 200})
        movies.save_search_reports(
            coord,
            {"603": {"searched_at": 150.0, "matches": [{"service": "AA"}]}},
            snapshot_at=150.0,
        )
    finally:
        release_lock.set()
        holder.join(timeout=5.0)
    row603 = movies.read_movie_state(coord, 603)
    assert row603["pending"] == {"old": 1, "at": 200}
    assert row603["search"]["searched_at"] == 150.0

    # 4. Concurrent change_state vs save_search_reports: stale search cannot overwrite newer interactive search,
    #    and concurrent field changes on the same movie are preserved.
    movies.save_search_report(coord, 603, {"searched_at": 300.0, "matches": [{"service": "BB"}]})
    movies.save_search_reports(
        coord,
        {
            "603": {"searched_at": 200.0, "matches": [{"service": "STALE"}]},
            "605": {"searched_at": 200.0, "matches": [{"service": "CC"}]},
        },
        snapshot_at=200.0,
    )
    assert movies.read_movie_state(coord, 603)["search"]["matches"] == [{"service": "BB"}]
    assert movies.read_movie_state(coord, 605)["search"]["matches"] == [{"service": "CC"}]

    # Concurrent multi-threaded change_state + save_search_reports preserve all disjoint fields and movies.
    errors: list[BaseException] = []

    def do_change(idx: int) -> None:
        try:
            movies.change_state(coord, 700 + idx, failed={"why": f"err-{idx}", "at": idx})
        except BaseException as exc:
            errors.append(exc)

    def do_search(idx: int) -> None:
        try:
            movies.save_search_reports(
                coord,
                {str(700 + idx): {"searched_at": 500.0 + idx, "matches": []}},
                snapshot_at=500.0 + idx,
            )
        except BaseException as exc:
            errors.append(exc)

    workers = [threading.Thread(target=do_change, args=(i,)) for i in range(6)] + [
        threading.Thread(target=do_search, args=(i,)) for i in range(6)
    ]
    for t in workers:
        t.start()
    for t in workers:
        t.join(timeout=5.0)
    assert not errors
    for i in range(6):
        entry = movies.read_movie_state(coord, 700 + i)
        assert entry["failed"]["why"] == f"err-{i}"
        assert entry["search"]["searched_at"] == 500.0 + i

    # 5. Malformed legacy movies.json does not crash-loop startup migrate_all(), keeps non-strict reads empty,
    #    and fails closed on strict reads and writes until repaired.
    from downstream.web.coordinator import JobCoordinator

    bad_dir = tmp_path / "bad-movies"
    bad_dir.mkdir()
    bad_file = bad_dir / "movies.json"
    bad_file.write_text("{corrupt", encoding="utf-8")
    bad_coord = JobCoordinator(data_dir=bad_dir)
    try:
        bad_coord.state_db().migrate_all()
        assert movies.read_state(bad_coord) == {}
        assert movies.read_movie_state(bad_coord, 603) == {}
        with pytest.raises(movies.state_db.LegacyStoreFormatError):
            movies.read_state(bad_coord, strict=True)
        with pytest.raises(movies.state_db.LegacyStoreFormatError):
            movies.change_state(bad_coord, 603, failed={"why": "x", "at": 1})
        assert bad_file.is_file()
        assert not bad_coord.state_db().is_migrated(movies.state_db.MOVIES_STORE)
        # Repair and confirm clean migration.
        bad_file.write_text(json.dumps({"603": {"imported": {"file": 1, "at": 2}}}), encoding="utf-8")
        bad_coord.state_db().migrate_all()
        assert movies.read_movie_state(bad_coord, 603)["imported"]["file"] == 1
    finally:
        bad_coord.state_db().close()


@responses.activate
def test_monitor_updates_only_the_current_radarr_title(page):
    _, run = page
    path = f"{URL}/api/v3/movie/1"
    current = {**MATRIX, "qualityProfileId": 8, "tags": [7]}
    radarr_list([current])
    responses.get(path, json=current)
    responses.put(f"{URL}/api/v3/movie/editor", json=[{**current, "monitored": False}])

    async def steps(_web, browser, _script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        body = {"id": 1, "expected": True, "monitored": False}
        for tmdb, changes, expected in (
            (603, {"monitored": 0}, 400),
            (603, {"path": "/other"}, 400),
            (603, {"expected": False, "monitored": True}, 409),
            (1091, {}, 409),
            (603, {}, 200),
        ):
            result = await browser.put(f"/api/movies/{tmdb}/monitored", headers=PAGE, json={**body, **changes})
            assert result.status == expected, await result.text()
        assert await result.json() == {"monitored": False}

    run(steps)
    writes = [json.loads(c.request.body) for c in responses.calls if c.request.method == "PUT"]
    assert writes == [{"movieIds": [1], "monitored": False}]


@responses.activate
def test_manual_movie_review_checks_the_file_without_a_profile(env, page):
    _, run = page
    radarr_list([{**MATRIX, "hasFile": True, "movieFile": {"id": 9}}])

    async def steps(_web, browser, _script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        body = {"service": "RTLP", "title": "m1", "replace": True}
        missing = await browser.post("/api/movies/603/download", headers=PAGE, json=body)
        assert missing.status == 409 and "file" in await missing.text()
        body["movieFileId"] = 8
        for changes, expected in (({"movieFileId": True}, 400), ({"tracks": {"audio": "--proxy"}}, 400), ({}, 409)):
            result = await browser.post("/api/movies/603/download", headers=PAGE, json={**body, **changes})
            assert result.status == expected, await result.text()
        assert "file" in await result.text()

    run(steps)


def test_one_movie_track_selection_preserves_defaults_for_the_next_download(env):
    sync, movies, downloads, fake, _ = env
    config = set_config(sync, settings={"movie_audio": "en", "movie_subtitles": "en"})
    args = ({}, MATRIX, "RTLP", "https://rtl/matrix", config, downloads, fake.sync())
    chosen = movies.movie_request(*args, tracks={"audio": "es", "subtitles": "off"}).runtime_options()["options"]
    assert chosen["--a-lang"] == ["es"] and chosen["--no-subs"] is True
    assert "--s-lang" not in chosen
    named = movies.movie_request(*args, tracks={"subtitles": "fr"}).runtime_options()["options"]
    assert named["--s-lang"] == ["fr"] and not named.get("--no-subs")
    defaults = movies.movie_request(*args).runtime_options()["options"]
    assert (defaults["--a-lang"], defaults["--s-lang"]) == (["en"], ["en"])


@responses.activate
def test_removed_movie_file_stops_replacement_before_job_start(env):
    sync, movies, _, fake, _ = env
    on_services(fake, {"AA": [video(1080)]})
    on_disk = {**MATRIX, "hasFile": True, "movieFile": {"id": 5}}
    movies.search_movie(603, sync.COORDINATOR, movie=on_disk)
    radarr_list([on_disk])
    radarr_list([{**MATRIX, "hasFile": False}])
    with pytest.raises(movies.NotNow, match="removed the file"):
        movies.download_now(603, sync.COORDINATOR, service="AA", title="AA-603", replace=True, reviewed_file=5)
    assert fake.recorded("jobs.start") == []


def matrix_on_disk():
    return {
        **MATRIX,
        "hasFile": True,
        "movieFile": {"id": 42, "mediaInfo": {"resolution": "1280x720", "videoCodec": "H.264"}},
        "images": [{"coverType": "poster", "remoteUrl": "https://image.tmdb.org/t/p/original/matrix.jpg"}],
    }


@responses.activate
def test_movie_upgrades_from_search_appear_before_a_full_check(page, env):
    web, run = page
    on_services(env[3], {"ATVP": [video(2160, "DV")]})
    radarr_list([matrix_on_disk()])

    async def steps(web, browser, script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        calls = len(responses.calls)
        assert (await (await browser.get("/api/upgrades")).json())["items"] == []
        assert len(responses.calls) == calls
        search = await browser.post("/api/movies/603/search", headers=PAGE, json={})
        assert (await search.json())["matches"][0]["height"] == 2160
        library = await (await browser.get("/api/movies")).json()
        calls = len(responses.calls)
        found = await (await browser.get("/api/upgrades")).json()
        assert [item["tmdbId"] for item in found["items"]] == [603]
        item = found["items"][0]
        assert (item["kind"], item["movieFileId"], item["running"]) == ("movie", 42, False)
        assert (item["service"], item["title_id"], item["catalog"]) == ("ATVP", "ATVP-603", "subscription")
        assert item["poster"] == library["movies"][0]["poster"] and item["poster"].startswith("/artwork/")
        assert len(responses.calls) == calls
        assert (await (await browser.get("/api/upgrades?tvdb=603")).json())["items"] == []

    run(steps)


@responses.activate
def test_movie_upgrades_scan_radarr_alone_and_reuse_a_complete_check(page, env, monkeypatch):
    web, _ = page
    sync, movies, _, fake, _ = env
    monkeypatch.setattr(sync, "SONARR", "")
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)
    on_services(fake, {"AA": [video(1080)]})
    radarr_list([matrix_on_disk(), {**THING, "hasFile": False}])
    assert web.scan_upgrades()
    last = json.loads(web.UPGRADES_FILE.read_text())
    assert [item["tmdbId"] for item in last["items"]] == [603]
    assert web.upgrade_scan["done"] == web.upgrade_scan["total"] == 1
    assert movies.read_state(sync.COORDINATOR)["603"]["search"]["searched"] == ["AA"]
    assert web.scan_upgrades()
    assert web.scan_upgrades(only={603})
    assert json.loads(web.UPGRADES_FILE.read_text())["items"] == last["items"]
    assert len(fake.recorded("catalogue.search")) == 1


@responses.activate
def test_movie_upgrades_refuse_a_changed_file_without_a_profile(page, env, monkeypatch):
    web, run = page
    on_services(env[3], {"AA": [video(1080)]})
    radarr_list([matrix_on_disk()])
    web.movies.search_movie(603, env[0].COORDINATOR)
    sent = sent_by(web.movies, monkeypatch)

    async def steps(web, browser, script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        for file_id, expected in [(41, 409), (True, 400), ("42", 400), (None, 400), (42, 200)]:
            body = {"service": "AA", "title": "AA-603", "replace": True, "movieFileId": file_id}
            answer = await browser.post("/api/movies/603/download", headers=PAGE, json=body)
            assert answer.status == expected

    run(steps)
    assert len(sent) == 1


@pytest.mark.parametrize(
    ("height", "dynamic", "priority", "enabled", "expected"),
    [
        (2160, "SDR", [], False, "quality"),
        (1080, "DV", [], False, "quality"),
        (1080, "SDR", ["AA"], True, "service"),
        (1080, "SDR", ["AA"], False, None),
        (1080, "SDR", [], True, None),
        (720, "DV", ["AA"], True, None),
    ],
)
def test_movie_replacement_needs_more_than_bitrate_or_alphabetical_order(
    env, height, dynamic, priority, enabled, expected
):
    sync, movies, _, fake, _ = env
    config = set_config(sync, settings={"service_priority": priority, "upgrade_by_service_priority": enabled})
    movie = matrix_on_disk()
    movie["movieFile"].update(sceneName="The.Matrix.1080p.BB.WEB-DL", mediaInfo={"width": 1920, "height": 800})
    on_services(fake, {"AA": [video(height, dynamic, 20000)], "BB": [video(1080)]})
    report = movies.search_movie(603, sync.COORDINATOR, movie=movie).to_public()
    item = movies.upgrade_from_report(movie, report, {}, config)
    assert (item["upgrade_reason"] if item else None) == expected


def test_movie_ladder_compares_hybrid_layers_and_honours_other_groups(env):
    sync, movies, _, fake, _ = env
    config = set_config(sync, settings={"movie_quality_ladder": LADDER["name"]}, quality_ladders=[LADDER])
    movie = matrix_on_disk()
    on_services(fake, {"AA": [video(2160, "DV")]})
    report = movies.search_movie(603, sync.COORDINATOR, movie=movie).to_public()
    assert movies.upgrade_from_report(movie, report, {}, config)["betterStep"] == 1
    movie["movieFile"].update(
        releaseGroup="Old", mediaInfo={"resolution": "3840x1600", "videoDynamicRange": "DV HDR10+"}
    )
    assert not movies.upgrade_eligible(movie, {}, config, ["AA"])
    assert movies.upgrade_from_report(movie, report, {}, config) is None
    config["defaults"] = {"--tag": "New"}
    config["settings"]["upgrade_other_groups"] = True
    assert movies.upgrade_eligible(movie, {}, config, ["AA"])
    item = movies.upgrade_from_report(movie, report, {}, config)
    assert item["fileStep"] == item["betterStep"] == 1
    assert item["file"].endswith("DV + HDR10P from Old")
    assert not movies.upgrade_eligible(movie, {"skip_upgrades": True}, config, ["AA"])


@responses.activate
def test_radarr_and_sonarr_failures_keep_the_other_library_and_the_retry_date(page, env, monkeypatch):
    web, _ = page
    sync, movies, _, fake, _ = env
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)
    on_services(fake, {"AA": [video(1080)]})
    radarr_list([matrix_on_disk()])
    old = "2026-01-01T00:00:00+00:00"
    episode = {"episodeId": 603, "tvdbId": 1, "sxxeyy": "S01E01"}
    web.UPGRADES_FILE.write_text(json.dumps({"checked": old, "items": [episode], "scanned": [1]}))

    def down(*a, **kw):
        raise requests.ConnectionError()

    monkeypatch.setattr(web, "upgrade_candidates", down)
    assert not web.scan_upgrades()
    last = json.loads(web.UPGRADES_FILE.read_text())
    assert last["checked"] == old and last["scanned"] == [1]
    assert [i.get("tmdbId") for i in last["items"] if i.get("kind") == "movie"] == [603]
    assert any(i.get("episodeId") == 603 for i in last["items"])
    monkeypatch.setattr(web, "upgrade_candidates", lambda *a: [])
    monkeypatch.setattr(movies.radarr, "radarr_movies", down)
    assert not web.scan_upgrades()
    last = json.loads(web.UPGRADES_FILE.read_text())
    assert last["checked"] == old and web.upgrade_scan["errors"] == 1
    assert [i["tmdbId"] for i in last["items"]] == [603]


@responses.activate
def test_movie_scan_retries_incomplete_search_and_keeps_the_last_recommendation(page, env, monkeypatch):
    from datetime import datetime, timezone

    web, _ = page
    sync, movies, _, fake, _ = env
    coord = sync.COORDINATOR
    monkeypatch.setattr(sync, "SONARR", "")
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)
    monkeypatch.setitem(sync.SETTINGS, "upgrade_check_days", 1)
    on_services(fake, {"AA": [video(1080)]})
    movie = matrix_on_disk()
    radarr_list([movie])
    web.run_scheduled_upgrades(datetime.now(timezone.utc))
    saved = json.loads(web.UPGRADES_FILE.read_text())
    assert [item["tmdbId"] for item in saved["items"]] == [603]

    on_services(fake, {"AA": [video(720)], "BB": [video(720)]})
    fake.fail_next("catalogue.list_tracks", EngineError(APIErrorCode.SERVICE_ERROR, "Access denied"))
    assert not web.scan_upgrades()
    assert web.upgrade_scan["errors"] == 1
    retry = json.loads(web.UPGRADES_FILE.read_text())
    assert (retry["items"], retry["checked"]) == (saved["items"], saved["checked"])
    assert movies.upgrade_listing(coord, [movie], retry["items"], URL)[0]["service"] == "AA"

    assert web.scan_upgrades()
    assert json.loads(web.UPGRADES_FILE.read_text())["items"] == []
    assert movies.upgrade_listing(coord, [movie], saved["items"], URL) == []


def test_movie_upgrade_listing_keeps_upgrades_after_an_older_import_and_hides_newer_imports(env):
    sync, movies, _, fake, _ = env
    coord = sync.COORDINATOR
    movie = matrix_on_disk()
    on_services(fake, {"AA": [video(1080)]})
    movies.change_state(coord, 603, imported={"file": 10, "at": 100.0})
    movies.search_movie(603, coord, movie=movie)
    listed = movies.upgrade_listing(coord, [movie], [], URL)
    assert [item["tmdbId"] for item in listed] == [603]

    movies.change_state(coord, 603, imported={"file": 99, "at": time.time() + 60.0})
    assert movies.upgrade_listing(coord, [movie], [], URL) == []


def test_stored_movie_find_requires_the_reviewed_radarr_file_and_preferences(env):
    sync, movies, _, fake, _ = env
    coord = sync.COORDINATOR
    movie = matrix_on_disk()
    on_services(fake, {"AA": [video(1080)]})
    report = movies.search_movie(603, coord, movie=movie).to_public()
    item = movies.upgrade_from_report(movie, report, {}, sync.read_file())
    movies.change_state(coord, 603, search=None)

    def listed():
        return movies.upgrade_listing(coord, [movie], [item], URL)

    assert [row["movieFileId"] for row in listed()] == [42]
    movie["movieFile"]["id"] = 43
    assert listed() == []
    movie["movieFile"]["id"] = 42
    movies.change_state(coord, 603, imported={"file": 43, "at": time.time()})
    assert listed() == []
    movies.change_state(coord, 603, imported=None)
    set_config(sync, settings={"service_priority": ["AA"]})
    assert listed() == []


@responses.activate
def test_movie_scan_treats_profile_and_access_rejections_as_complete(page, env, monkeypatch):
    web, _ = page
    sync, movies, _, fake, _ = env
    monkeypatch.delenv("SONARR_URL", raising=False)
    monkeypatch.setattr(sync, "SONARR", "")
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)
    profile = {
        "name": "Strict 1080p",
        "steps": [{"tier": 1, "codec": "HEVC", "range": "SDR", "min": 1080, "max": 1080}],
        "profile": {
            "order": "quality",
            "rules": ["hevc"],
            "min_score": 500,
            "upgrades": True,
            "target_tier": 1,
            "target_score": 100,
            "min_gain": 1,
        },
    }
    rules = [{"id": "hevc", "name": "HEVC", "field": "codec", "value": "HEVC", "points": 100}]
    config = set_config(
        sync,
        settings={"radarr_url": URL, "radarr_api_key": KEY, "movie_quality_ladder": profile["name"]},
        quality_ladders=[profile],
        scoring_rules=rules,
    )
    on_services(fake, {"NF": [video(1080)], "BB": [video(1080)]})
    fake.catalogue.titles[("NF", "NF-603")][0]["availability"] = {"access": "unknown"}
    fake.catalogue.tracks[("BB", "BB-603")] = {
        "video": [{"height": 1080, "codec": "HEVC", "range": "SDR", "bitrate": 5000}],
        "audio": [{"codec": "EC3", "channels": "5.1", "language": "en"}],
        "subtitles": [],
    }
    movie = matrix_on_disk()
    radarr_list([movie])
    assert web.scan_upgrades()
    assert web.upgrade_scan["errors"] == 0
    saved = json.loads(web.UPGRADES_FILE.read_text())
    assert saved["checked"] and saved["items"] == []

    before = len(fake.recorded("catalogue.search"))
    assert web.scan_upgrades()
    assert len(fake.recorded("catalogue.search")) == before

    at_target = {
        **movie,
        "movieFile": {
            "id": 50,
            "mediaInfo": {
                "resolution": "1920x1080",
                "videoCodec": "HEVC",
                "videoDynamicRangeType": "SDR",
                "videoBitrate": 5000000,
                "audioStreams": [{"codec": "EAC3", "channels": 6, "language": "en"}],
            },
        },
    }
    assert not movies.upgrade_eligible(at_target, {}, config, ["NF", "BB"])


def test_movie_upgrade_listing_skips_malformed_stored_rows(env):
    sync, movies, _, _, _ = env
    coord = sync.COORDINATOR
    movie = matrix_on_disk()
    bad_stored = {
        "kind": "movie",
        "tmdbId": 603,
        "movieFileId": 42,
        "profile_stamp": "",
        "checked": "not-a-timestamp",
    }
    assert movies.upgrade_listing(coord, [movie], [bad_stored], URL) == []

    no_file_id = {**movie, "movieFile": {"mediaInfo": {"resolution": "1280x720"}}}
    assert not movies.upgrade_eligible(no_file_id, {}, sync.read_file(), ["AA"])
    assert movies.upgrade_listing(coord, [no_file_id], [bad_stored], URL) == []

    movies.change_state(
        coord,
        603,
        search={
            "ladder_name": "",
            "ladder_stamp": "",
            "searched": ["AA"],
            "searched_at": time.time(),
            "matches": [{"ladder_fit": True, "height": 2160}],
            "failures": [],
        },
    )
    assert movies.upgrade_listing(coord, [movie], [bad_stored], URL) == []


@responses.activate
def test_stopped_scan_retains_unvisited_movies_and_service_change_forces_recheck(page, env, monkeypatch):
    web, _ = page
    sync, movies, _, fake, _ = env
    monkeypatch.delenv("SONARR_URL", raising=False)
    monkeypatch.setattr(sync, "SONARR", "")
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)
    on_services(fake, {"AA": [video(1080)]})
    movie = matrix_on_disk()
    radarr_list([movie])
    assert web.scan_upgrades()
    first = json.loads(web.UPGRADES_FILE.read_text())
    assert [i["tmdbId"] for i in first["items"]] == [603]

    # Stop before scanning movies: prior movie finds stay and checked date does not advance.
    old_checked = "2026-01-01T00:00:00+00:00"
    web.UPGRADES_FILE.write_text(json.dumps({**first, "checked": old_checked}))

    def stop_during_tv(*a, **kw):
        web.upgrade_scan["stop"] = True
        return []

    monkeypatch.setattr(web, "upgrade_candidates", stop_during_tv)
    assert not web.scan_upgrades()
    after_stop = json.loads(web.UPGRADES_FILE.read_text())
    assert after_stop["stopped"] is True
    assert after_stop["checked"] == old_checked
    assert [i["tmdbId"] for i in after_stop["items"]] == [603]

    # Changing service defaults invalidates the cached search signature and forces a fresh search.
    monkeypatch.setattr(web, "upgrade_candidates", lambda *a, **kw: [])
    set_config(
        sync,
        settings={"radarr_url": URL, "radarr_api_key": KEY},
        service_defaults={"AA": {"options": {"--quality": "2160"}}},
    )
    before = len(fake.recorded("catalogue.search"))
    assert web.scan_upgrades()
    assert len(fake.recorded("catalogue.search")) == before + 1


# ---- A replacement is approved only for the file its search was made for (#401) ----

UNSEARCHED = "The last search doesn't cover the file Radarr has now. Search again before replacing it."


def in_mode(sync, fake, mode: str) -> None:
    """The Matrix on AA, judged by a quality ladder, by none or by a streaming profile."""
    from downstream.web.profiles import templates

    ladders = {
        "legacy": {"quality_ladders": [LADDER], "settings": {"quality_ladder": LADDER["name"]}},
        "off": {"settings": {"quality_ladder": ""}},
        "profile": {**templates(), "settings": {"quality_ladder": "1080p Quality HDR"}},
    }
    radarr = {"radarr_url": URL, "radarr_api_key": KEY, "radarr_downloads": "/radarr-dl"}  # a search reads them again
    settings = {**sync.read_file().get("settings", {}), **radarr, **ladders[mode]["settings"]}
    set_config(sync, **{**ladders[mode], "settings": settings})
    on_services(fake, {"AA": [video(1080, "HDR10" if mode == "profile" else "SDR", 5000)]})
    fake.catalogue.tracks[("AA", "AA-603")].update(
        audio=[{"codec": "EC3", "channels": "5.1", "language": "fr", "is_original": True, "bitrate": 768}],
        subtitles=[{"language": "en"}],
    )


def radarr_has(file_id: int | None) -> dict:
    """Radarr's one movie, with this file or none: a later put() is what it answers from then on."""
    film = dict(MATRIX)
    put(film, file_id)
    responses.add_callback(responses.GET, f"{URL}/api/v3/movie", callback=lambda _req: (200, {}, json.dumps([film])))
    return film


def put(film: dict, file_id: int | None) -> None:
    film.pop("movieFile", None)
    film.update({"hasFile": True, "movieFile": {"id": file_id}} if file_id else {"hasFile": False})


def replacing(movies, sync, file_id: int) -> None:
    movies.download_now(603, sync.COORDINATOR, service="AA", title="AA-603", replace=True, reviewed_file=file_id)


def forget_the_searched_file(movies, sync) -> None:
    """The stored search as a DownStream before #401 saved it."""
    search = dict(movies.read_movie_state(sync.COORDINATOR, 603)["search"])
    search.pop("movie_file_id", None)
    movies.change_state(sync.COORDINATOR, 603, search=search)


@pytest.mark.parametrize("mode", ["legacy", "off", "profile"])
@responses.activate
def test_a_changed_file_is_replaced_only_after_a_new_search(page, env, monkeypatch, mode):
    web, run = page
    in_mode(web.sonarr_sync, env[3], mode)
    film = radarr_has(5)
    sent = sent_by(web.movies, monkeypatch)

    async def steps(web, browser, script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})

        async def ask(action, **body):
            answer = await browser.post(f"/api/movies/603/{action}", headers=PAGE, json=body)
            return answer.status, await answer.text()

        async def replace(file_id):
            return await ask("download", service="AA", title="AA-603", replace=True, movieFileId=file_id)

        assert (await ask("search"))[0] == 200
        put(film, 6)
        assert await replace(5) == (409, "Radarr changed the file on disk. Search again before replacing it.")
        assert await replace(6) == (409, UNSEARCHED)  # the second click, or a request of its own
        reopened = await (await browser.get("/api/movies?refresh=1", headers=PAGE)).json()
        (listed,) = reopened["movies"]
        assert (listed["movieFileId"], listed["search"]["movie_file_id"]) == (6, 5)  # what the page explains it by
        assert await replace(6) == (409, UNSEARCHED)
        assert not sent

        assert (await ask("search"))[0] == 200
        assert (await replace(5))[0] == 409  # a tab left open on the old file
        assert not sent
        assert (await replace(6))[0] == 200

    run(steps)
    assert [(r.service, r.title_id) for r in sent] == [("AA", "AA-603")]


@responses.activate
def test_a_replacement_with_no_service_picked_searches_for_the_file_there_now(env, monkeypatch):
    sync, movies, _, fake, _ = env
    in_mode(sync, fake, "off")
    film = radarr_has(5)
    sent = sent_by(movies, monkeypatch)
    movies.search_movie(603, sync.COORDINATOR)
    put(film, 6)
    movies.download_now(603, sync.COORDINATOR, replace=True, reviewed_file=6)
    assert [(r.service, r.title_id) for r in sent] == [("AA", "AA-603")]


@pytest.mark.parametrize("mode", ["legacy", "off"])
@responses.activate
def test_a_file_that_arrived_after_the_search_needs_a_new_one(env, monkeypatch, mode):
    sync, movies, _, fake, _ = env
    in_mode(sync, fake, mode)
    film = radarr_has(None)
    sent = sent_by(movies, monkeypatch)
    movies.search_movie(603, sync.COORDINATOR)
    put(film, 6)
    with pytest.raises(movies.NotNow) as refused:
        replacing(movies, sync, 6)
    assert str(refused.value) == UNSEARCHED and not sent
    movies.search_movie(603, sync.COORDINATOR)
    replacing(movies, sync, 6)
    assert len(sent) == 1


@pytest.mark.parametrize("mode", ["legacy", "off"])
@responses.activate
def test_a_search_saved_without_its_file_still_downloads_a_missing_movie_but_replaces_nothing(env, monkeypatch, mode):
    sync, movies, _, fake, _ = env
    in_mode(sync, fake, mode)
    film = radarr_has(None)
    sent = sent_by(movies, monkeypatch)
    movies.search_movie(603, sync.COORDINATOR)
    forget_the_searched_file(movies, sync)
    searches = len(fake.recorded("catalogue.search"))
    movies.download_now(603, sync.COORDINATOR, service="AA", title="AA-603")
    assert len(sent) == 1 and len(fake.recorded("catalogue.search")) == searches

    put(film, 5)
    with pytest.raises(movies.NotNow) as refused:
        replacing(movies, sync, 5)
    assert str(refused.value) == UNSEARCHED and len(sent) == 1
    assert [m["service"] for m in movies.listing(URL, KEY, sync.COORDINATOR)[0]["search"]["matches"]] == ["AA"]
    movies.search_movie(603, sync.COORDINATOR)
    replacing(movies, sync, 5)
    assert len(sent) == 2


@responses.activate
def test_a_movie_never_searched_is_not_replaced(env, monkeypatch):
    sync, movies, _, fake, _ = env
    in_mode(sync, fake, "off")
    radarr_has(5)
    sent = sent_by(movies, monkeypatch)
    with pytest.raises(movies.NotNow) as refused:
        replacing(movies, sync, 5)
    assert str(refused.value) == UNSEARCHED and not sent


@pytest.mark.parametrize("mode", ["legacy", "off"])
@responses.activate
def test_a_file_deleted_after_the_search_is_not_replaced_and_the_movie_still_downloads(env, monkeypatch, mode):
    sync, movies, _, fake, _ = env
    in_mode(sync, fake, mode)
    film = radarr_has(5)
    sent = sent_by(movies, monkeypatch)
    movies.search_movie(603, sync.COORDINATOR)
    put(film, None)
    with pytest.raises(movies.NotNow, match="Radarr changed the file on disk. Search again before replacing it."):
        replacing(movies, sync, 5)
    assert not sent
    movies.download_now(603, sync.COORDINATOR, service="AA", title="AA-603")
    assert len(sent) == 1
    put(film, 6)  # and the file that then arrives is not the one searched for either
    with pytest.raises(movies.NotNow) as refused:
        replacing(movies, sync, 6)
    assert str(refused.value) == UNSEARCHED and len(sent) == 1


@responses.activate
def test_a_file_changed_while_the_search_runs_needs_a_new_one(env, monkeypatch):
    sync, movies, _, fake, _ = env
    in_mode(sync, fake, "off")
    film = radarr_has(5)
    sent = sent_by(movies, monkeypatch)
    search_service = movies.search_service

    def changed_meanwhile(*args, **kwargs):
        put(film, 6)
        return search_service(*args, **kwargs)

    monkeypatch.setattr(movies, "search_service", changed_meanwhile)
    movies.search_movie(603, sync.COORDINATOR)
    with pytest.raises(movies.NotNow) as refused:
        replacing(movies, sync, 6)
    assert str(refused.value) == UNSEARCHED and not sent
    movies.search_movie(603, sync.COORDINATOR)
    replacing(movies, sync, 6)
    assert len(sent) == 1


@responses.activate
def test_a_search_for_the_old_file_that_ends_last_never_undoes_the_new_ones_approval(env, monkeypatch):
    sync, movies, _, fake, _ = env
    in_mode(sync, fake, "off")
    film = radarr_has(5)
    sent = sent_by(movies, monkeypatch)
    search_service = movies.search_service

    def overtaken(*args, **kwargs):
        """The file changes and another tab searches from start to end while this search waits for its service."""
        monkeypatch.setattr(movies, "search_service", search_service)
        put(film, 6)
        movies.search_movie(603, sync.COORDINATOR)
        return search_service(*args, **kwargs)

    monkeypatch.setattr(movies, "search_service", overtaken)
    assert movies.search_movie(603, sync.COORDINATOR).movie_file_id == 5
    assert movies.read_movie_state(sync.COORDINATOR, 603)["search"]["movie_file_id"] == 6
    replacing(movies, sync, 6)
    assert len(sent) == 1


@pytest.mark.parametrize("mode", ["legacy", "off"])
@responses.activate
def test_a_failed_replacement_is_tried_again_from_the_same_search(env, mode):
    sync, movies, _, fake, _ = env
    in_mode(sync, fake, mode)
    radarr_has(5)
    fake.on_call("jobs.get", lambda *a, **kw: {"status": "failed", "error_message": "stopped"})
    movies.search_movie(603, sync.COORDINATOR)
    for tries in (1, 2):
        replacing(movies, sync, 5)
        join_downloads(sync)
        assert len(fake.recorded("jobs.start")) == tries
        assert movies.read_movie_state(sync.COORDINATOR, 603)["failed"]["old"] == 5


@responses.activate
def test_a_replacement_that_waits_is_handed_to_radarr_again_whatever_the_search_covers(env, monkeypatch):
    sync, movies, downloads, fake, _ = env
    in_mode(sync, fake, "off")
    radarr_has(5)
    movies.search_movie(603, sync.COORDINATOR)
    forget_the_searched_file(movies, sync)
    waiting_file(downloads)
    movies.change_state(sync.COORDINATOR, 603, replace={"old": 5, "at": 10.0, "url": URL})
    handed = []
    monkeypatch.setattr(movies, "import_and_tell", lambda movie, *a: handed.append(movie["tmdbId"]))
    movies.download_now(603, sync.COORDINATOR, replace=True, retry=True, reviewed_file=5)
    assert handed == [603]


@pytest.mark.parametrize("mode", ["legacy", "off"])
def test_a_recheck_never_passes_an_older_files_matches_on_to_the_new_file(env, mode):
    from downstream.web import recheck

    sync, movies, _, fake, _ = env
    in_mode(sync, fake, mode)
    coord = sync.COORDINATOR
    on_services(fake, {"AA": [video(1080)], "BB": [video(1080)]})
    film = dict(MATRIX)

    def check(**policy):
        searches = len(fake.recorded("catalogue.search"))
        result = movies.recheck_movie(
            film,
            coord,
            ["AA", "BB"],
            recheck.Policy(**policy),
            1800000000,
            config=sync.read_file(),
            entry={},
            own=movies.read_movie_state(coord, 603),
        )
        if result:
            movies.save_search_report(coord, 603, result[0])
        saved = movies.read_movie_state(coord, 603)["search"]
        return len(fake.recorded("catalogue.search")) - searches, saved["movie_file_id"], sorted(saved["searched"])

    put(film, 5)
    assert check() == (2, 5, ["AA", "BB"])
    assert check() == (0, 5, ["AA", "BB"])
    assert check(mode="full", services=("AA",)) == (1, 5, ["AA", "BB"])  # BB's match, for the same file, is kept
    put(film, 6)
    assert check(mode="full", services=("AA",)) == (1, 6, ["AA"])  # BB's was for file 5
    assert check() == (1, 6, ["AA", "BB"])
    put(film, None)
    assert check() == (0, 6, ["AA", "BB"])  # nothing left to replace


@responses.activate
def test_the_upgrade_check_searches_again_for_a_file_changed_without_a_profile(page, env, monkeypatch):
    web, _ = page
    sync, movies, _, fake, _ = env
    coord = sync.COORDINATOR
    monkeypatch.setattr(sync, "SONARR", "")
    monkeypatch.setattr(web, "UPGRADE_PAUSE", 0)
    on_services(fake, {"AA": [video(1080)]})
    movie = matrix_on_disk()
    responses.add_callback(responses.GET, f"{URL}/api/v3/movie", callback=lambda _req: (200, {}, json.dumps([movie])))
    assert web.scan_upgrades() and web.scan_upgrades()
    assert len(fake.recorded("catalogue.search")) == 1
    movie["movieFile"]["id"] = 43
    assert movies.upgrade_listing(coord, [movie], [], URL) == []  # the search was for file 42
    assert web.scan_upgrades()
    assert len(fake.recorded("catalogue.search")) == 2
    assert [item["movieFileId"] for item in movies.upgrade_listing(coord, [movie], [], URL)] == [43]
    sent = sent_by(movies, monkeypatch)
    replacing(movies, sync, 43)
    assert len(sent) == 1

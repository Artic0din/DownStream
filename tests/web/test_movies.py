"""Radarr's monitored missing movies (#131): discovery, title and year matching, the download, Radarr's import."""

from __future__ import annotations

import importlib
import json
import time
from pathlib import Path

import pytest
import requests
import responses
import yaml

from downstream.downloader.core.engine import EngineConfig, EngineError, FakeEngine, JobStarted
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
                "movies": {603: {"service": "RTLP", "title": "https://rtl/matrix"}},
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
        titles={("RTLP", "https://rtl/matrix"): [{"type": "movie", "name": "The Matrix", "id": "m1", "year": 1999}]},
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
    # a pasted page stays the override: a year off is still it
    fake.catalogue.titles[("RTLP", "https://rtl/thing")] = [{"type": "movie", "name": "The Thing", "year": 1983}]
    assert find(movies, sync, fake, {"service": "RTLP", "title": "https://rtl/thing"}, THING)["how"] == "pasted"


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


def test_a_pasted_page_is_taken_only_when_it_is_one_film_of_radarrs_year(env):
    sync, movies, _, fake, _ = env
    entry = {"service": "RTLP", "title": "https://rtl/matrix"}
    assert find(movies, sync, fake, entry, MATRIX) == {
        "title": "https://rtl/matrix",
        "name": "The Matrix",
        "year": 1999,
        "how": "pasted",
    }
    fake.catalogue.titles[("RTLP", "https://rtl/matrix")][0]["year"] = 2021
    with pytest.raises(sync.Unmatched, match="another film of that title"):
        find(movies, sync, fake, entry, MATRIX)
    fake.catalogue.titles[("RTLP", "https://rtl/matrix")].append({"type": "movie", "name": "Two", "year": 1999})
    with pytest.raises(sync.Unmatched, match="lists 2 films"):
        find(movies, sync, fake, entry, MATRIX)


def test_a_miss_is_kept_a_day_and_a_match_until_the_movie_changes_service_or_title(env):
    sync, movies, _, fake, _ = env
    coord, engine, config = sync.COORDINATOR, fake.sync(), sync.read_file()
    entry = {"service": "RTLP"}
    with pytest.raises(sync.Unmatched):
        movies.matched(entry, MATRIX, config, coord, engine)
    with pytest.raises(sync.Unmatched):
        movies.matched(entry, MATRIX, config, coord, engine)
    assert len(fake.recorded("catalogue.search")) == 1  # not searched again within the day
    entry = {"service": "RTLP", "title": "https://rtl/matrix"}  # its URL pasted: looked for at once
    assert movies.matched(entry, MATRIX, config, coord, engine)["title"] == "https://rtl/matrix"
    movies.matched(entry, MATRIX, config, coord, engine)
    assert len(fake.recorded("catalogue.list_titles")) == 1  # the match is kept


def test_a_listing_the_service_failed_just_now_keeps_no_miss_one_it_refuses_still_does(env):
    sync, movies, _, fake, _ = env
    coord, engine, config = sync.COORDINATOR, fake.sync(), sync.read_file()
    entry = {"service": "RTLP"}
    fake.catalogue.search_results[("RTLP", "The Matrix")] = [{"title": "The Matrix", "id": "m"}]
    fake.catalogue.titles[("RTLP", "m")] = [{"type": "movie", "name": "The Matrix", "year": 1999}]
    reset = EngineError(APIErrorCode.NETWORK_ERROR, "Connection reset", retryable=True)
    fake.fail_next("catalogue.list_titles", reset)
    with pytest.raises(EngineError, match="Connection reset"):
        movies.matched(entry, MATRIX, config, coord, engine)
    assert "miss" not in (movies.read_state(coord).get("603") or {})
    assert movies.matched(entry, MATRIX, config, coord, engine)["title"] == "m"  # the service back: found at once

    fake.catalogue.search_results[("RTLP", "The Thing")] = [{"title": "The Thing", "id": "t"}]
    fake.fail_next("catalogue.list_titles", EngineError(APIErrorCode.NOT_FOUND, "No such title"))
    with pytest.raises(sync.Unmatched):
        movies.matched(entry, THING, config, coord, engine)
    assert movies.read_state(coord)["1091"]["miss"]["for"] == ["RTLP", ""]


# ---- Discovery and the download ----


def radarr_list(movies_listed: list[dict]) -> None:
    responses.get(f"{URL}/api/v3/movie", json=movies_listed)


@responses.activate
def test_the_sync_downloads_monitored_missing_movies_set_up_here_and_nothing_else(env, monkeypatch):
    sync, movies, downloads, fake, _ = env
    set_config(
        sync,
        movies={
            603: {"service": "RTLP", "title": "https://rtl/matrix"},
            604: {"service": "RTLP", "title": "https://rtl/held", "hold": True},
            605: {"service": "RTLP", "title": "https://rtl/skip", "skip": True},
            606: {"title": "https://rtl/no-service"},
            607: {"service": "RTLP", "title": "https://rtl/owned"},
            608: {"service": "RTLP", "title": "https://rtl/unmonitored"},
        },
    )
    radarr_list(
        [
            {**MATRIX, "hasFile": False},
            *({"id": i, "tmdbId": i, "title": f"M{i}", "monitored": True, "hasFile": False} for i in (604, 605, 606)),
            {"id": 609, "tmdbId": 609, "title": "Not set up", "monitored": True, "hasFile": False},
            {"id": 607, "tmdbId": 607, "title": "Owned", "monitored": True, "hasFile": True},
            {"id": 608, "tmdbId": 608, "title": "Off", "monitored": False, "hasFile": False},
        ]
    )
    for page in ("held", "skip", "no-service", "owned", "unmonitored"):  # each a film: only its setup keeps it out
        fake.catalogue.titles[("RTLP", f"https://rtl/{page}")] = [{"type": "movie", "name": page, "year": None}]
    sent = []
    monkeypatch.setattr(movies, "dispatch", lambda request, coord: sent.append(request))
    assert movies.sync_movies() == 0
    assert [r.effective_options["radarr_tmdb"] for r in sent] == [603]
    request = sent[0]
    assert (request.service, request.title_id) == ("RTLP", "https://rtl/matrix")
    assert [(i.selector, i.label) for i in request.items] == [(None, "The Matrix (1999)")]  # a film: no `wanted`
    assert request.effective_options["output_dir"] == str((downloads / "radarr-603" / "The Matrix (1999)").resolve())


@responses.activate
def test_a_movie_downloads_without_wanted_and_radarr_imports_it_checked(env, monkeypatch):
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

    assert movies.sync_movies() == 0
    for thread in list(sync.COORDINATOR.sync_threads):
        thread.join(10)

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
def test_a_movie_waiting_or_still_downloading_is_never_downloaded_twice(env, monkeypatch):
    sync, movies, downloads, _, _ = env
    radarr_list([{**MATRIX, "hasFile": False}])
    sent, imports = [], []
    monkeypatch.setattr(movies, "dispatch", lambda request, coord: sent.append(request))
    monkeypatch.setattr(movies, "import_and_tell", lambda movie, *a: imports.append(movie["tmdbId"]) or False)
    folder = downloads / "radarr-603" / "The Matrix (1999)"
    folder.mkdir(parents=True)
    (folder / "film.mkv").write_bytes(b"film")
    assert movies.sync_movies() == 0
    assert (sent, imports) == ([], [603])  # handed to Radarr again, not downloaded

    (folder / "film.mkv").unlink()
    monkeypatch.setattr(movies, "active_movies", lambda coord: {603})
    assert movies.sync_movies() == 0
    assert sent == []  # its job still works on it


def test_the_same_film_queued_twice_is_one_job(env):
    sync, movies, downloads, fake, _ = env
    config = sync.read_file()
    match = {"title": "https://rtl/matrix"}
    request = movies.movie_request(config["movies"][603], MATRIX, match, config, downloads, fake.sync())
    store = sync.job_store()
    assert isinstance(store.admit(request), jobs.Added)
    assert movies.dispatch(request, sync.COORDINATOR) is None
    assert len(store.load()) == 1
    assert movies.active_movies(sync.COORDINATOR) == {603}


def test_the_movies_options_audio_subtitles_and_ladder_reach_its_job(env, monkeypatch):
    sync, movies, downloads, fake, _ = env
    config = set_config(
        sync,
        defaults={"--quality": "720"},
        quality_ladders=[{"name": "1080p", "steps": [{"codec": "AVC", "range": "SDR", "min": 1080, "max": 1080}]}],
    )
    entry = {"service": "RTLP", "title": "https://rtl/matrix", "audio": ["fr", "en"], "subtitles": "en"}
    request = movies.movie_request(entry, MATRIX, {"title": "https://rtl/matrix"}, config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert (dl["--quality"], dl["--a-lang"], dl["--s-lang"]) == ([720], ["fr", "en"], ["en"])

    asked = []

    def tracks(show, config, request, ladder, engine):
        asked.append(request["wanted"])
        return [{"video": [{"height": 1080, "codec": "AVC", "range": "SDR"}], "audio": [], "subtitles": []}]

    monkeypatch.setattr(sync, "list_tracks", tracks)
    entry["ladder"] = "1080p"
    request = movies.movie_request(entry, MATRIX, {"title": "https://rtl/matrix"}, config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert asked == [None]  # the film's own tracks: no episode asked for
    assert (dl["--quality"], dl["--vcodec"], dl["--range"]) == ([1080], ["AVC"], ["SDR"])
    assert "--wanted" not in dl and "--service" not in dl and "--title-id" not in dl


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
    config = set_config(sync, defaults={"--quality": "720"})
    entry = {"service": "RTLP", "title": "https://rtl/matrix", "audio": ["fr"]}
    request = movies.movie_request(entry, MATRIX, {"title": "https://rtl/matrix"}, config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert (dl["--proxy"], dl["--quality"], dl["--a-lang"], dl["--s-lang"]) == (
        "http://yaml:3128",
        [720],
        ["fr"],
        ["de"],
    )
    assert "--skip-existing" not in dl


def test_a_movie_download_sends_no_proxy_whose_login_the_engines_config_masked(env):
    sync, movies, downloads, fake, _ = env
    fake.system.config_data = EngineConfig(
        dl={"proxy": "http://***@yaml:3128", "proxy_download": "http://***@media:3128", "quality": [1080]}, cdm={}
    )
    config = sync.read_file()
    entry = {"service": "RTLP", "title": "https://rtl/matrix"}
    request = movies.movie_request(entry, MATRIX, {"title": "https://rtl/matrix"}, config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert "--proxy" not in dl and "--proxy-download" not in dl and dl["--quality"] == [1080]
    # the movie's own proxies still go
    entry["options"] = {"--proxy": "http://own:3128", "--proxy-download": "http://ownmedia:3128"}
    request = movies.movie_request(entry, MATRIX, {"title": "https://rtl/matrix"}, config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert (dl["--proxy"], dl["--proxy-download"]) == ("http://own:3128", "http://ownmedia:3128")


def test_a_movies_own_false_flag_beats_downstream_yamls_true(env):
    sync, movies, downloads, fake, _ = env
    fake.system.config_data = EngineConfig(dl={"no_audio": True, "no_subs": True}, cdm={})
    config = sync.read_file()
    entry = {"service": "RTLP", "title": "https://rtl/matrix", "options": {"--no-audio": False}}
    request = movies.movie_request(entry, MATRIX, {"title": "https://rtl/matrix"}, config, downloads, fake.sync())
    dl = request.runtime_options()["options"]
    assert "--no-audio" not in dl and dl["--no-subs"] is True


# ---- Radarr's import, checked ----


def waiting_file(downloads: Path) -> Path:
    folder = downloads / "radarr-603" / "The Matrix (1999)"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "film.mkv").write_bytes(b"film")
    return folder


def entry_of(sync) -> dict:
    return sync.read_file()["movies"][603]


@responses.activate
def test_a_failed_import_keeps_the_file_and_is_told_once_per_cause(env):
    sync, movies, downloads, _, told = env
    waiting_file(downloads)
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})
    responses.post(f"{URL}/api/v3/command", json={"id": 9}, status=201)
    responses.get(f"{URL}/api/v3/command/9", json={"id": 9, "status": "failed", "message": "Permission denied"})
    for _ in range(2):
        assert movies.import_and_tell(MATRIX, entry_of(sync), downloads, URL, KEY, sync.COORDINATOR) is True
    assert told == [("error", "The Matrix (1999) not imported", "Radarr's import failed: Permission denied")]
    assert movies.waiting(603, downloads)  # tried again at the next sync, never downloaded again
    assert movies.read_state(sync.COORDINATOR)["603"]["failed"]["why"] == "Radarr's import failed: Permission denied"


@responses.activate
def test_an_import_radarr_ended_without_the_file_stops_the_movie_until_its_setup_changes(env, monkeypatch):
    sync, movies, downloads, _, told = env
    folder = waiting_file(downloads)
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})

    def scan(request):
        (folder / "film.mkv").unlink()  # taken, but not to this movie
        return 201, {}, json.dumps({"id": 9})

    responses.add_callback(responses.POST, f"{URL}/api/v3/command", callback=scan)
    responses.get(f"{URL}/api/v3/command/9", json={"id": 9, "status": "completed", "message": "Unknown movie"})
    assert movies.import_and_tell(MATRIX, entry_of(sync), downloads, URL, KEY, sync.COORDINATOR) is True
    assert told[0][2] == "Radarr finished the import but The Matrix (1999) has no new file: Unknown movie"

    radarr_list([{**MATRIX, "hasFile": False}])
    sent = []
    monkeypatch.setattr(movies, "dispatch", lambda request, coord: sent.append(request))
    assert movies.sync_movies() == 0
    assert sent == []  # not downloaded again and again
    set_config(sync, movies={603: {"service": "RTLP", "title": "https://rtl/matrix-4k"}})
    monkeypatch.setattr(movies, "matched", lambda *a, **kw: {"title": "https://rtl/matrix-4k"})
    assert movies.sync_movies() == 0
    assert len(sent) == 1


@responses.activate
def test_a_movie_radarr_got_elsewhere_is_not_imported_over(env):
    sync, movies, downloads, _, _ = env
    waiting_file(downloads)
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": True, "movieFile": {"id": 5}})
    assert movies.import_movie(MATRIX, entry_of(sync), downloads, URL, KEY, sync.COORDINATOR) is None
    assert [c.request.method for c in responses.calls] == ["GET"]
    assert movies.waiting(603, downloads)  # kept for a look by hand


@responses.activate
def test_radarrs_words_never_carry_its_api_key_to_the_state_the_log_or_a_notification(env, capsys):
    sync, movies, downloads, _, told = env
    folder = waiting_file(downloads)
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})
    responses.post(f"{URL}/api/v3/command", json={"id": 9}, status=201)
    responses.get(f"{URL}/api/v3/command/9", json={"id": 9, "status": "failed", "exception": f"Key {KEY.upper()} bad"})
    assert movies.import_and_tell(MATRIX, entry_of(sync), downloads, URL, KEY, sync.COORDINATOR) is True
    assert told[-1][2] == "Radarr's import failed: Key ••• bad"

    responses.reset()  # Radarr takes the file, yet not to this movie: the movie stopped, its cause kept
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})

    def scan(request):
        (folder / "film.mkv").unlink()
        return 201, {}, json.dumps({"id": 10})

    responses.add_callback(responses.POST, f"{URL}/api/v3/command", callback=scan)
    responses.get(f"{URL}/api/v3/command/10", json={"id": 10, "status": "completed", "message": f"{KEY} refused"})
    assert movies.import_and_tell(MATRIX, entry_of(sync), downloads, URL, KEY, sync.COORDINATOR) is True
    state = movies.read_state(sync.COORDINATOR)["603"]
    assert state["stopped"]["why"].endswith("has no new file: ••• refused")
    shown = json.dumps(state) + json.dumps(told) + capsys.readouterr().out
    assert KEY.lower() not in shown.lower()


@responses.activate
def test_a_scan_whose_check_failed_is_checked_again_before_any_new_download(env, monkeypatch):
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
    assert movies.import_and_tell(MATRIX, entry_of(sync), downloads, URL, KEY, sync.COORDINATOR) is True
    assert movies.read_state(sync.COORDINATOR)["603"]["pending"]["old"] is None

    radarr_list([{**MATRIX, "hasFile": False}])
    sent = []
    monkeypatch.setattr(movies, "dispatch", lambda request, coord: sent.append(request))
    assert movies.sync_movies() == 0  # Radarr may still be importing it: waited for, never downloaded again
    assert sent == [] and "pending" in movies.read_state(sync.COORDINATOR)["603"]

    # Radarr has it now: recorded as imported, the check done
    responses.replace(responses.GET, f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": True, "movieFile": {"id": 77}})
    assert movies.sync_movies() == 0
    state = movies.read_state(sync.COORDINATOR)["603"]
    assert sent == [] and "pending" not in state and state["imported"]["file"] == 77


@responses.activate
def test_a_movie_its_follower_imported_after_radarr_listed_it_missing_is_not_downloaded_again(env, monkeypatch):
    sync, movies, _, _, _ = env
    coord, late = sync.COORDINATOR, {"import": True}

    def listed(request):  # the download's follower imports it while Radarr answers: the answer is from before
        if late["import"]:
            movies.change_state(coord, 603, imported={"file": 77, "at": time.time()})
        return 200, {}, json.dumps([{**MATRIX, "hasFile": False}])

    responses.add_callback(responses.GET, f"{URL}/api/v3/movie", callback=listed)
    sent = []
    monkeypatch.setattr(movies, "dispatch", lambda request, coord: sent.append(request))
    assert movies.sync_movies() == 0
    assert sent == []

    # imported before Radarr was asked, yet missing now: Radarr lost the file since, so it downloads again
    late["import"] = False
    movies.change_state(coord, 603, imported={"file": 77, "at": time.time() - 60})
    assert movies.sync_movies() == 0
    assert [r.effective_options["radarr_tmdb"] for r in sent] == [603]


@responses.activate
def test_a_movie_its_follower_imported_while_it_was_matched_is_not_downloaded_again(env, monkeypatch):
    sync, movies, _, _, _ = env
    radarr_list([{**MATRIX, "hasFile": False}])
    sent = []
    monkeypatch.setattr(movies, "dispatch", lambda request, coord: sent.append(request))

    def matched(entry, movie, config, coord, engine):  # the follower's import lands while the film is matched
        movies.change_state(coord, 603, imported={"file": 77, "at": time.time()})
        return {"title": "https://rtl/matrix"}

    monkeypatch.setattr(movies, "matched", matched)
    assert movies.sync_movies() == 0
    assert sent == []


@responses.activate
def test_a_scan_left_unchecked_past_the_import_wait_without_a_file_stops_the_movie(env, monkeypatch):
    sync, movies, _, _, told = env
    movies.change_state(sync.COORDINATOR, 603, pending={"old": None, "at": 1, "url": URL})
    radarr_list([{**MATRIX, "hasFile": False}])
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})
    sent = []
    monkeypatch.setattr(movies, "dispatch", lambda request, coord: sent.append(request))
    assert movies.sync_movies() == 1
    state = movies.read_state(sync.COORDINATOR)["603"]
    assert sent == [] and "pending" not in state and state["stopped"]["for"] == ["RTLP", "https://rtl/matrix"]
    assert movies.sync_movies() == 0 and sent == []  # stopped: not downloaded again and again


@responses.activate
def test_a_scan_handed_over_mid_sweep_or_cut_short_is_waited_for_never_sent_twice(env, monkeypatch):
    sync, movies, downloads, _, _ = env
    set_config(sync, movies={603: {"service": "RTLP", "title": "u1"}, 1091: {"service": "RTLP", "title": "u2"}})
    monkeypatch.setattr(movies, "matched", lambda *a, **kw: {"title": "x"})
    sent = []

    def dispatch(request, coord):  # while the sync starts The Thing, The Matrix's follower hands it to Radarr
        sent.append(request.effective_options["radarr_tmdb"])
        movies.change_state(coord, 603, pending={"old": None, "at": time.time(), "url": URL})

    monkeypatch.setattr(movies, "dispatch", dispatch)
    radarr_list([{**THING, "hasFile": False}, {**MATRIX, "hasFile": False}])
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})
    assert movies.sync_movies() == 0
    assert sent == [1091]  # The Matrix's scan is waited for, not downloaded again

    # its file still waits, the command's poll cut short: Radarr is not sent a second scan
    waiting_file(downloads)
    assert movies.sync_movies() == 0
    assert all(c.request.method == "GET" for c in responses.calls) and sent == [1091, 1091]
    assert "pending" in movies.read_state(sync.COORDINATOR)["603"]


@responses.activate
def test_a_scan_left_unchecked_on_a_radarr_since_replaced_is_dropped_untold(env):
    sync, movies, _, _, told = env
    movies.change_state(sync.COORDINATOR, 603, pending={"old": None, "at": time.time(), "url": "http://old:7878"})
    # the Radarr set up now has a file for it, never this scan's
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": True, "movieFile": {"id": 5}})
    assert movies.import_and_tell(MATRIX, entry_of(sync), Path("/nowhere"), URL, KEY, sync.COORDINATOR) is False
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
    assert movies.import_movie(MATRIX, entry_of(sync), downloads, URL, KEY, sync.COORDINATOR) == 78
    assert any(c.request.url.endswith("/api/v3/movie?tmdbId=603") for c in responses.calls)


@responses.activate
def test_a_radarr_without_the_movie_is_never_sent_its_file(env):
    sync, movies, downloads, _, _ = env
    waiting_file(downloads)
    responses.get(f"{URL}/api/v3/movie/1", json={**THING, "id": 1, "hasFile": False})
    responses.get(f"{URL}/api/v3/movie", json=[{**THING, "id": 1}])
    with pytest.raises(RuntimeError, match="no movie with TMDB id 603"):
        movies.import_movie(MATRIX, entry_of(sync), downloads, URL, KEY, sync.COORDINATOR)
    assert all(c.request.method == "GET" for c in responses.calls) and movies.waiting(603, downloads)


def test_one_import_of_a_movie_at_a_time(env, monkeypatch):
    sync, movies, downloads, _, _ = env
    ran = []
    monkeypatch.setattr(movies, "import_movie", lambda *a: ran.append(1))
    movies.importing.add(603)  # the download's follower hands it over now
    try:
        assert movies.import_and_tell(MATRIX, entry_of(sync), downloads, URL, KEY, sync.COORDINATOR) is False
    finally:
        movies.importing.discard(603)
    assert ran == []
    assert movies.import_and_tell(MATRIX, entry_of(sync), downloads, URL, KEY, sync.COORDINATOR) is False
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
    args = (MATRIX, entry_of(sync), downloads, URL, KEY, sync.COORDINATOR)
    assert movies.imports_ended == 0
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
    assert len(responses.calls) == 0 and not (tmp_path / movies.STATE_FILE).exists()
    assert fake.recorded("catalogue.search") == [] and sync.job_store().load() == ()
    config = sync.CONFIG_STORE.read_normalized()
    assert config["movies"] == {603: {"service": "RTLP", "title": "https://rtl/matrix"}}
    sync.CONFIG_STORE.write(config)
    assert yaml.safe_load(sync.CONFIG_FILE.read_text())["movies"][603]["title"] == "https://rtl/matrix"


# ---- The page (#132): the list, a movie's setup, a download asked for by hand ----

PROXY = "http://user:hunter2@proxy:3128"


@responses.activate
def test_the_page_lists_each_movie_where_it_stands_without_its_options(env, monkeypatch):
    sync, movies, downloads, _, _ = env
    set_config(
        sync,
        movies={
            603: {"service": "RTLP", "title": "https://rtl/matrix", "options": {"--proxy": PROXY}, "audio": ["en"]},
            604: {"service": "RTLP", "hold": True},
            605: {"service": "RTLP"},
            606: {"service": "RTLP"},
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
        604: ("held", ""),
        605: ("downloading", ""),
        606: ("missing", "Radarr said •••"),  # Radarr's words, never its key
        607: ("missing", ""),
    }
    assert listed[603]["setup"] == {"service": "RTLP", "title": "https://rtl/matrix", "audio": ["en"]}
    assert listed[603]["poster"] == "https://image/603.jpg" and listed[607]["setup"] == {}
    assert PROXY not in json.dumps(listed)
    assert all({"options", "service_options"}.isdisjoint({**m, **m["setup"]}) for m in listed.values())


@responses.activate
def test_a_language_alone_is_a_list_and_a_failed_import_whose_file_waits_offers_a_retry(env):
    sync, movies, downloads, _, _ = env
    coord = sync.COORDINATOR
    set_config(sync, movies={603: {"service": "RTLP", "audio": "en", "subtitles": "fr"}})  # as YAML may have them
    radarr_list([{**MATRIX, "hasFile": False}])
    waiting_file(downloads)
    assert [(m["status"], m["why"], m["setup"]) for m in movies.listing(URL, KEY, coord)] == [
        ("downloading", "", {"service": "RTLP", "audio": ["en"], "subtitles": ["fr"]})  # waits for Radarr's import
    ]
    responses.get(f"{URL}/api/v3/movie/1", json={**MATRIX, "hasFile": False})
    responses.post(f"{URL}/api/v3/command", json={"id": 9}, status=201)
    responses.get(f"{URL}/api/v3/command/9", json={"id": 9, "status": "failed", "message": "Permission denied"})
    assert movies.import_and_tell(MATRIX, entry_of(sync), downloads, URL, KEY, coord) is True
    assert movies.waiting(603, downloads)
    why = "Radarr's import failed: Permission denied"
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, coord)] == [("missing", why)]  # a Retry
    movies.importing.add(603)  # the next sync hands it to Radarr again: downloading, not failed, meanwhile
    try:
        assert [m["status"] for m in movies.listing(URL, KEY, coord)] == ["downloading"]
    finally:
        movies.importing.discard(603)


def failed_job(sync, movies, downloads, fake, cause: str = "") -> jobs.DownstreamJob:
    """The Matrix's job, admitted and failed before any video; its run's card tells `cause`."""
    from dataclasses import replace

    config = sync.read_file()
    request = movies.movie_request(config["movies"][603], MATRIX, {"title": "m1"}, config, downloads, fake.sync())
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
def test_a_failed_download_is_compared_with_the_newest_thing_told_not_the_first_kind(env):
    sync, movies, downloads, fake, _ = env
    coord = sync.COORDINATOR
    radarr_list([{**MATRIX, "hasFile": False}])
    failed_job(sync, movies, downloads, fake, cause="Licence refused")
    key = movies.setup_key(entry_of(sync))
    later = time.time() + 60
    movies.change_state(coord, 603, failed={"why": "Radarr's import failed: old", "at": 1})
    movies.change_state(coord, 603, stopped={"why": "Radarr has no new file", "for": key, "at": later})
    assert [m["why"] for m in movies.listing(URL, KEY, coord)] == ["Radarr has no new file"]  # newer than the job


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
    assert movies.import_and_tell(MATRIX, entry_of(sync), downloads, URL, KEY, coord) is True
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
    assert movies.import_and_tell(MATRIX, entry_of(sync), downloads, URL, KEY, coord) is True
    state = movies.read_state(coord)["603"]
    # Radarr queued nothing: no scan to check, the failure shown with its Retry
    assert not state.get("pending")
    assert [(m["status"], m["why"]) for m in movies.listing(URL, KEY, coord)] == [("missing", state["failed"]["why"])]

    responses.remove(refused)
    responses.post(f"{URL}/api/v3/command", body=requests.Timeout("read timed out"))
    assert movies.import_and_tell(MATRIX, entry_of(sync), downloads, URL, KEY, coord) is True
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
    movies.change_state(coord, 603, failed={"why": "Radarr's import failed", "at": 1})
    path, real = movies.state_path(coord), Path.read_text
    before = path.read_bytes()

    def unreadable(self, *args, **kwargs):
        if self == path:
            raise PermissionError(13, "The share is gone for a moment")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    with pytest.raises(PermissionError):
        movies.change_state(coord, 604, miss={"why": "Not found", "at": 1})
    assert path.read_bytes() == before


@responses.activate
def test_a_movie_asked_for_by_hand_forgets_its_miss_and_starts_or_says_why_not(env, monkeypatch):
    sync, movies, _, _, _ = env
    coord = sync.COORDINATOR
    responses.get(f"{URL}/api/v3/movie", json=[{**MATRIX, "hasFile": False}])
    movies.change_state(coord, 603, miss={"at": time.time(), "why": "Not found", "for": ["RTLP", "https://rtl/matrix"]})
    sent = []
    done = __import__("threading").Thread(target=lambda: None)
    done.start()
    monkeypatch.setattr(movies, "dispatch", lambda request, c: sent.append(request) or done)
    movies.download_now(603, coord)
    for thread in list(coord.sync_threads):
        thread.join(10)
    assert [r.effective_options["radarr_tmdb"] for r in sent] == [603]
    assert "miss" not in movies.read_state(coord)["603"]

    monkeypatch.setattr(movies, "dispatch", lambda request, c: None)
    with pytest.raises(movies.NotNow, match="queued already"):
        movies.download_now(603, coord)
    monkeypatch.setattr(movies, "active_movies", lambda c: {603})
    with pytest.raises(movies.NotNow, match="downloading already"):
        movies.download_now(603, coord)
    with pytest.raises(movies.NotNow, match="Pick a service"):
        movies.download_now(604, coord)
    responses.replace(responses.GET, f"{URL}/api/v3/movie", json=[{**MATRIX, "hasFile": True}])
    with pytest.raises(movies.NotNow, match="already has The Matrix"):
        movies.download_now(603, coord)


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
        calls = (("get", "/api/movies"), ("put", "/api/movies/603"), ("post", "/api/movies/603/download"))
        anonymous = [(await getattr(script, m)(p, headers=PAGE, json={})).status for m, p in calls]
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        key = (await (await browser.post("/api/api-key/new", headers=PAGE, json={"password": "pw-for-tests"})).json())[
            "key"
        ]
        keyed = [(await getattr(script, m)(p, headers={"X-Api-Key": key}, json={})).status for m, p in calls]
        listed = await browser.get("/api/movies", headers=PAGE)
        return anonymous, keyed, listed.status, await listed.text()

    anonymous, keyed, status, text = run(steps)
    assert anonymous == [401, 401, 401] and keyed == [401, 401, 401]
    assert status == 200 and "The Matrix" in text and KEY not in text


def test_an_import_that_ends_while_radarr_answers_leaves_api_movies_on_the_count_before_it(page, monkeypatch):
    web, run = page

    def listing(*a):
        web.movies.imports_ended += 1  # an import ends while /api/movies waits on Radarr
        return []

    monkeypatch.setattr(web.movies, "listing", listing)

    async def steps(web, browser, script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        return await (await browser.get("/api/movies", headers=PAGE)).json()

    assert run(steps) == {"radarr": True, "movies": [], "ended": 0}
    assert web.movies.imports_ended == 1  # the stream's 1 differs from 0: the screen loads again


@responses.activate
def test_a_movies_setup_is_checked_and_saved_at_once_keeping_its_options(page, monkeypatch):
    web, run = page
    sync = web.sonarr_sync
    set_config(sync, movies={603: {"service": "RTLP", "title": "https://rtl/matrix", "options": {"--proxy": PROXY}}})

    async def steps(web, browser, script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        replies = [
            await browser.put("/api/movies/603", headers=PAGE, json=body)
            for body in ({"service": "NOPE"}, {"ladder": "nope"}, {"audio": ["e n"]}, {"title": "-x"})
        ]
        bad = [(r.status, await r.text()) for r in replies]
        saved = await browser.put(
            "/api/movies/603",
            headers=PAGE,
            json={"service": "RTLP", "title": " https://rtl/m2 ", "audio": "en, fr", "hold": True, "skip": "yes"},
        )
        new = await (await browser.put("/api/movies/700", headers=PAGE, json={"service": "RTLP"})).json()
        cleared = await (await browser.put("/api/movies/700", headers=PAGE, json={})).json()
        refused = await browser.post("/api/movies/604/download", headers=PAGE)
        return bad, saved.status, await saved.json(), new, cleared, refused.status, await refused.text()

    bad, status, saved, new, cleared, refused, why = run(steps)
    assert [status for status, _ in bad] == [400] * 4
    words = [text for _, text in bad]
    assert ["Unknown service" in words[0], "quality ladder nope" in words[1], "languages" in words[2]] == [True] * 3
    assert "'-'" in words[3]
    assert status == 200 and saved == {
        "service": "RTLP",
        "title": "https://rtl/m2",
        "audio": ["en", "fr"],
        "hold": True,
    }
    films = yaml.safe_load(sync.CONFIG_FILE.read_text())["movies"]
    assert films[603] == {**saved, "options": {"--proxy": PROXY}}  # set in config.yaml, kept
    assert (new, cleared) == ({"service": "RTLP"}, {}) and 700 not in films
    assert (refused, why) == (409, "Pick a service for this movie first")


@responses.activate
def test_a_movies_languages_take_downloaders_exclusions_and_nothing_option_like(page):
    web, run = page
    sync = web.sonarr_sync

    async def steps(web, browser, script):
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        bad = [
            (await browser.put("/api/movies/603", headers=PAGE, json={"audio": codes})).status
            for codes in (["-"], ["--quality"], ["--a-lang=en"], ["-e n"], "en, --x")
        ]
        # codes Downloader can't match: a second region, an unregistered language, leaving out every language
        unknown = [
            (await browser.put("/api/movies/603", headers=PAGE, json={"audio": codes})).status
            for codes in ("all, -en-US-GB", ["-zzz"], ["zzz"], ["en-US-GB"], ["-all"], ["-best"], ["und"])
        ]
        fine = [
            (await browser.put("/api/movies/603", headers=PAGE, json={"audio": codes})).status
            for codes in ("en, es, fr, en-US, pt-BR, zh-Hans", "orig, -orig, best", "all, -en-US")
        ]
        saved = await browser.put(
            "/api/movies/603", headers=PAGE, json={"audio": "all, -es", "subtitles": ["en", "-fr"]}
        )
        return bad, unknown, fine, saved.status, await saved.json()

    bad, unknown, fine, status, saved = run(steps)
    assert bad == [400] * 5
    assert unknown == [400] * 7
    assert fine == [200] * 3
    assert status == 200 and (saved["audio"], saved["subtitles"]) == (["all", "-es"], ["en", "-fr"])
    assert yaml.safe_load(sync.CONFIG_FILE.read_text())["movies"][603]["audio"] == ["all", "-es"]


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
        saved = await browser.put("/api/movies/603", headers=PAGE, json={"service": "RTLP", "title": "https://rtl/m2"})
        return saved.status, await saved.json()

    assert run(steps) == (200, {"service": "RTLP", "title": "https://rtl/m2"})
    assert yaml.safe_load(sync.CONFIG_FILE.read_text())["movies"] == {
        "the-matrix": {"service": "RTLP"},
        603: {
            "service": "RTLP",
            "title": "https://rtl/m2",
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
        {"auth": auth, "settings": {}, "movies": {603: {"service": "RTLP"}}},
        writer=web.write_atomic,
        serializer=web._dump_config_preserving_comments,
    )
    default_movies = web.read_config()["movies"]

    async def go():
        async with TestClient(TestServer(web.build_app(coordinator=coord, register_loops=False))) as client:
            cookies = {web.SESSION_COOKIE: web.session_value(coord.config_store.read_auth())}
            body = {"service": "RTLP", "title": "https://rtl/m2"}
            saved = await client.put("/api/movies/603", headers=PAGE, cookies=cookies, json=body)
            return saved.status, await saved.json()

    assert asyncio.run(go()) == (200, {"service": "RTLP", "title": "https://rtl/m2"})
    assert web.read_config(coord)["movies"] == {603: {"service": "RTLP", "title": "https://rtl/m2"}}
    assert web.read_config()["movies"] == default_movies  # the process's own config is left as it was


@responses.activate
def test_movie_quality_endpoint_probes_caches_refreshes_and_never_leaks_options(page, env, tmp_path):
    import asyncio

    from aiohttp.test_utils import TestClient, TestServer
    from downstream.downloader.core.engine import TrackList

    web, run = page
    sync, movies_mod, _, fake, _ = env
    radarr_list([{**MATRIX, "hasFile": False}])
    set_config(
        sync,
        movies={
            603: {
                "service": "RTLP",
                "title": "https://rtl/matrix",
                "options": {"--proxy": PROXY},
            }
        },
    )
    calls: list[dict] = []
    mode = {"quality": "4k", "error": None}

    def list_tracks_handler(service, title_id, *, wanted=None, options=None, remote=None, policy=None):
        calls.append({"service": service, "title_id": title_id, "wanted": wanted})
        if mode["error"] == "engine":
            raise EngineError(APIErrorCode.NETWORK_ERROR, f"{PROXY} timed out")
        h = 2160 if mode["quality"] == "4k" else 1080
        r = "DV" if mode["quality"] == "4k" else "SDR"
        return TrackList(
            raw={
                "video": [{"height": h, "codec": "HEVC", "range": r, "bitrate": 16_000_000}],
                "audio": [{"codec_display": "EC3", "channels": "5.1", "atmos": True, "bitrate": 768_000}],
            }
        )

    fake.on_call("catalogue.list_tracks", list_tracks_handler)

    async def steps(web, browser, script):
        anon = await script.post("/api/movies/603/quality", headers=PAGE)
        await browser.post("/api/login", headers=PAGE, json={"password": "pw-for-tests"})
        key = (await (await browser.post("/api/api-key/new", headers=PAGE, json={"password": "pw-for-tests"})).json())[
            "key"
        ]
        keyed = await script.post("/api/movies/603/quality", headers={"X-Api-Key": key})
        first = await browser.post("/api/movies/603/quality", headers=PAGE)
        first_txt = await first.text()
        cached = await browser.post("/api/movies/603/quality", headers=PAGE, json={})
        listed = await browser.get("/api/movies", headers=PAGE)
        listed_txt = await listed.text()
        mode["quality"] = "1080p"
        refreshed = await browser.post("/api/movies/603/quality", headers=PAGE, json={"refresh": True})
        no_svc = await browser.post("/api/movies/604/quality", headers=PAGE)
        mode["error"] = "engine"
        failed = await browser.post("/api/movies/603/quality", headers=PAGE, json={"refresh": True})
        mode["error"] = None
        fake.catalogue.titles[("RTLP", "https://rtl/empty")] = []
        set_config(sync, movies={603: {"service": "RTLP", "title": "https://rtl/empty"}})
        unmatched = await browser.post("/api/movies/603/quality", headers=PAGE)
        return (
            anon.status,
            keyed.status,
            first.status,
            first_txt,
            cached.status,
            await cached.json(),
            listed.status,
            listed_txt,
            refreshed.status,
            await refreshed.json(),
            no_svc.status,
            failed.status,
            await failed.text(),
            unmatched.status,
            await unmatched.text(),
        )

    (
        anon_st,
        keyed_st,
        st1,
        txt1,
        st2,
        b2,
        lst_st,
        lst_txt,
        ref_st,
        ref_b,
        nosvc_st,
        fail_st,
        fail_txt,
        unm_st,
        unm_txt,
    ) = run(steps)
    assert (anon_st, keyed_st) == (401, 401)
    assert st1 == 200 and st2 == 200 and ref_st == 200 and lst_st == 200
    assert json.loads(txt1)["video"] == "2160p HEVC DV"
    assert json.loads(txt1)["audio"] == "EC3 5.1 Atmos"
    assert b2 == json.loads(txt1)
    assert len(calls) == 3  # first probe, refresh, failed refresh (cached call did not hit engine)
    assert calls[0]["wanted"] is None
    assert ref_b["video"] == "1080p HEVC SDR"
    assert not any(leak in txt1 for leak in ("hunter2", '"options"', '"service_options"', '"for"'))
    assert not any(leak in lst_txt for leak in ("hunter2", '"options"', '"service_options"', '"for"'))
    listed_movie = json.loads(lst_txt)["movies"][0]
    assert listed_movie["quality"]["video"] == "2160p HEVC DV"
    assert listed_movie["quality"]["audio"] == "EC3 5.1 Atmos"
    assert nosvc_st == 409
    assert fail_st == 502 and "hunter2" not in fail_txt

    # Unmatched film returns 400 and never pollutes movies.json with a download miss.
    assert unm_st == 400 and "lists 0 films" in unm_txt
    assert "quality" not in movies_mod.listing(URL, KEY, sync.COORDINATOR)[0]
    assert "miss" not in (movies_mod.read_state(sync.COORDINATOR).get("603") or {})
    assert movies_mod.listing(URL, KEY, sync.COORDINATOR)[0]["why"] == ""

    # Remote movie download skips list_tracks and listing() omits empty quality.
    set_config(sync, movies={603: {"service": "RTLP", "title": "https://rtl/matrix", "options": {"--remote": True}}})
    before_calls = len(calls)
    remote_q = movies_mod.probe_quality(603, sync.COORDINATOR, refresh=True)
    assert remote_q["remote"] is True and remote_q["video"] == "" and remote_q["audio"] == ""
    assert len(calls) == before_calls
    assert "quality" not in movies_mod.listing(URL, KEY, sync.COORDINATOR)[0]

    # Coordinator isolation: a separate JobCoordinator writes only to its own movies.json.
    alt_coord = web.JobCoordinator(data_dir=tmp_path / "alt-movies")
    alt_fake = FakeEngine(
        services=SERVICES,
        config=EngineConfig(dl={}, cdm={"default": "local_wvd"}),
        titles={("RTLP", "https://rtl/alt"): [{"type": "movie", "name": "The Matrix", "id": "m1", "year": 1999}]},
    )
    alt_fake.on_call(
        "catalogue.list_tracks",
        lambda *a, **kw: TrackList(
            raw={
                "video": [{"height": 720, "codec": "AVC", "range": "SDR", "bitrate": 4_000_000}],
                "audio": [{"codec_display": "AAC", "channels": "2.0", "bitrate": 192_000}],
            }
        ),
    )
    alt_coord.set_engine(alt_fake.sync())
    alt_auth = {"password": web.hash_password("alt-pw"), "secret": "s2"}
    alt_coord.config_store.write(
        {
            "auth": alt_auth,
            "settings": {"radarr_url": URL, "radarr_api_key": KEY},
            "movies": {603: {"service": "RTLP", "title": "https://rtl/alt"}},
        },
        writer=web.write_atomic,
        serializer=web._dump_config_preserving_comments,
    )
    default_state_before = movies_mod.read_state(sync.COORDINATOR)

    async def alt_go():
        async with TestClient(TestServer(web.build_app(coordinator=alt_coord, register_loops=False))) as client:
            cookies = {web.SESSION_COOKIE: web.session_value(alt_coord.config_store.read_auth())}
            r = await client.post("/api/movies/603/quality", headers=PAGE, cookies=cookies, json={})
            return r.status, await r.json()

    alt_st, alt_body = asyncio.run(alt_go())
    assert alt_st == 200 and alt_body["video"] == "720p AVC SDR" and alt_body["audio"] == "AAC 2.0"
    assert movies_mod.read_state(alt_coord)["603"]["quality"]["video"] == "720p AVC SDR"
    assert movies_mod.read_state(sync.COORDINATOR) == default_state_before


@responses.activate
def test_movie_quality_expiry_settings_invalidation_and_worker_failure_status(page, env, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from downstream.downloader.core.engine import TrackList

    web, run = page
    sync, movies_mod, _, fake, _ = env
    radarr_list([{**MATRIX, "hasFile": False}])
    fake.catalogue.titles[("RTLP", "https://rtl/matrix")] = [
        {"type": "movie", "name": "The Matrix", "id": "m1", "year": 1999}
    ]
    fake.on_call(
        "catalogue.list_tracks",
        lambda *a, **kw: TrackList(raw={"video": [{"height": 1080, "codec": "AVC", "range": "SDR"}], "audio": []}),
    )
    q = movies_mod.probe_quality(603, sync.COORDINATOR)
    assert q["video"] == "1080p AVC SDR"
    assert movies_mod.listing(URL, KEY, sync.COORDINATOR)[0]["quality"]["video"] == "1080p AVC SDR"

    # Expired quality (>7 days) is hidden from listing().
    own = movies_mod.read_state(sync.COORDINATOR)["603"]["quality"]
    old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    movies_mod.change_state(sync.COORDINATOR, 603, quality={**own, "checked": old})
    assert "quality" not in movies_mod.listing(URL, KEY, sync.COORDINATOR)[0]

    # Changing effective track option (--profile) invalidates cached quality even when service & URL match.
    movies_mod.change_state(sync.COORDINATOR, 603, quality=own)
    assert "quality" in movies_mod.listing(URL, KEY, sync.COORDINATOR)[0]
    set_config(sync, movies={603: {"service": "RTLP", "title": "https://rtl/matrix", "options": {"--profile": "alt"}}})
    assert "quality" not in movies_mod.listing(URL, KEY, sync.COORDINATOR)[0]

    # Worker JobFailed maps to 502 (not 500) with credentials redacted.
    monkeypatch.setattr(
        sync,
        "resolve_worker",
        lambda *a, **k: (_ for _ in ()).throw(sync.JobFailed("worker http://u:secretpw@box down")),
    )

    async def steps(_web, browser, _script):
        await browser.post("/api/login", json={"password": "pw-for-tests"}, headers=PAGE)
        r = await browser.post("/api/movies/603/quality", headers=PAGE, json={})
        return r.status, await r.text()

    st, txt = run(steps)
    assert st == 502 and "secretpw" not in txt

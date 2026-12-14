"""Radarr's monitored missing movies (#131): discovery, title and year matching, the download, Radarr's import."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest
import requests
import responses
import yaml

from downstream.downloader.core.engine import EngineConfig, FakeEngine, JobStarted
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
    # a film listed a year off is still it; with only the remake, none is taken
    fake.catalogue.titles[("RTLP", "thing-1982")] = [{"type": "movie", "name": "The Thing", "year": 1983}]
    assert find(movies, sync, fake, {"service": "RTLP"}, THING)["title"] == "thing-1982"
    del fake.catalogue.titles[("RTLP", "thing-1982")]
    with pytest.raises(sync.Unmatched, match="from 2011, not 1982"):
        find(movies, sync, fake, {"service": "RTLP"}, THING)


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


# ---- Discovery and the download ----


def radarr_list(movies_listed: list[dict]) -> None:
    responses.get(f"{URL}/api/v3/movie", json=movies_listed)


@responses.activate
def test_the_sync_downloads_monitored_missing_movies_set_up_here_and_nothing_else(env, monkeypatch):
    sync, movies, downloads, _, _ = env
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

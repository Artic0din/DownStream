"""The Movies screens (#132): Radarr's movies on a shelf, one movie's setup, and its download seen in Downloads.

Against the real server and its fakes: Radarr lists The Long Harbor (its page pasted, no service yet), Night Ferry (on
disk) and Quiet Coast (not set up); the fake Downloader lists The Long Harbor's page as one film.
"""

import json
import re

import pytest

from playwright.sync_api import Page, expect

from beta_harness import FILM, FILM_URL, assert_accessible, configured, on_screen, wait_until, with_radarr

ON_DISK = {"id": 2, "tmdbId": 700002, "title": "Night Ferry", "year": 2019, "monitored": True, "hasFile": True}
NOT_SET_UP = {"id": 3, "tmdbId": 700003, "title": "Quiet Coast", "year": 2024, "monitored": True, "hasFile": False}


def movies_link(page: Page):
    return page.get_by_role("navigation").first.get_by_role("link", name=re.compile(r"^Movies\b"))


def shelf(downstream, tmp_path, page: Page):
    server = downstream(with_radarr(tmp_path))
    server.sonarr.radarr = [FILM, ON_DISK, NOT_SET_UP]
    server.log_in(page)
    page.goto(server.url)
    return server


def test_without_radarr_movies_stays_out_of_the_navigation_and_points_to_its_setup(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(server.url)
    expect(screen.get_by_role("heading", name="Series", exact=True)).to_be_visible()
    expect(movies_link(screen)).to_be_hidden()
    screen.goto(f"{server.url}/#/movies")
    expect(screen.get_by_role("heading", name="Radarr Isn’t Set Up")).to_be_visible()
    screen.get_by_role("link", name="Set Up Radarr").click()
    expect(screen).to_have_url(re.compile(r"#/settings/connections$"))


def test_the_shelf_lists_radarrs_movies_searched_and_filtered_by_status(downstream, tmp_path, screen):
    shelf(downstream, tmp_path, screen)
    movies_link(screen).click()
    main = screen.get_by_role("main")
    expect(main.get_by_role("heading", name=re.compile("^Managed"))).to_have_count(0)  # no service yet: none managed
    expect(main.get_by_role("heading", name=re.compile("^Available to Manage"))).to_be_visible()
    for name in ("The Long Harbor, 2021, Missing", "Night Ferry, 2019, On Disk", "Quiet Coast, 2024, Missing"):
        expect(main.get_by_role("link", name=name)).to_be_visible()
    assert_accessible(screen)

    main.get_by_role("searchbox", name="Search Movies").fill("harbor")
    expect(main.get_by_role("link", name=re.compile("Night Ferry"))).to_have_count(0)
    expect(main.get_by_role("link", name=re.compile("The Long Harbor"))).to_be_visible()
    main.get_by_role("combobox", name="Show").select_option(label="On Disk")
    expect(main.get_by_role("heading", name="No Results for “harbor”")).to_be_visible()
    main.get_by_role("searchbox", name="Search Movies").fill("")  # On Disk alone: Night Ferry, and none other
    expect(main.get_by_role("link", name=re.compile("Night Ferry"))).to_be_visible()
    expect(main.get_by_role("link", name=re.compile("The Long Harbor|Quiet Coast"))).to_have_count(0)
    main.get_by_role("searchbox", name="Search Movies").fill("harbor")
    main.get_by_role("button", name="Clear").click()
    expect(main.get_by_role("link", name=re.compile("Night Ferry"))).to_be_visible()
    main.get_by_role("link", name=re.compile("Quiet Coast")).click()
    expect(screen).to_have_url(re.compile(r"#/movies/700003$"))
    expect(screen.get_by_role("heading", name="Quiet Coast", level=1)).to_be_visible()


def test_a_movies_setup_is_saved_then_its_download_starts_and_shows_in_downloads(downstream, tmp_path, page: Page):
    server = shelf(downstream, tmp_path, page)
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    expect(page.get_by_role("heading", name="The Long Harbor", level=1)).to_be_visible()
    expect(page.get_by_label("Movie URL")).to_have_value(FILM_URL)
    expect(page.get_by_role("button", name="Download")).to_have_count(0)  # no service to download from yet
    assert_accessible(page)

    page.get_by_label("Service", exact=True).select_option("ATVP")
    page.get_by_label("Audio Languages").fill("en, fr")
    page.get_by_role("button", name="Save").click()
    expect(page.locator("#live")).to_have_text("Saved")
    saved = server.config()["movies"][FILM["tmdbId"]]
    assert saved == {
        "service": "ATVP",
        "title": FILM_URL,
        "audio": ["en", "fr"],
        "options": {"--proxy": "http://user:hunter2@proxy:3128"},
    }
    assert "hunter2" not in page.content()  # its options never reach the page
    answer = page.evaluate("() => fetch('/api/movies', { headers: { 'X-DownStream': '1' } }).then(r => r.text())")
    assert "The Long Harbor" in answer
    assert not [w for w in ("hunter2", '"options"', '"service_options"') if w in answer]  # nor its API answer

    page.get_by_role("button", name="Download").click()
    expect(page.locator("#live")).to_have_text("The Long Harbor queued")
    wait_until(lambda: server.downloader.jobs)
    expect(page.locator(".hero .meta")).to_contain_text("Downloading")
    page.get_by_role("link", name="Open Downloads").click()
    job = page.get_by_role("main").get_by_role(
        "region", name=re.compile("6-digit code")
    )  # the fake film's job asks one
    expect(job).to_contain_text("The Long Harbor (2021) · Apple TV+")  # no SxxEyy, no empty part between dots
    expect(job).not_to_contain_text(re.compile(r"S\d\dE\d\d|· ·|undefined|null"))
    expect(job.get_by_role("button", name="Stop The Long Harbor (2021)", exact=True)).to_be_visible()


def test_a_download_refused_is_said_where_it_was_asked(downstream, tmp_path, page: Page):
    server = shelf(downstream, tmp_path, page)
    config = with_radarr(tmp_path)
    config["movies"][FILM["tmdbId"]]["service"] = "ATVP"
    config["movies"][FILM["tmdbId"]]["title"] = "https://tv.apple.com/movie/another-film/umc.cmc.other"  # lists no film
    server.web.write_config({**server.web.read_config(), "movies": config["movies"]})
    page.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    page.get_by_role("button", name="Download").click()
    expect(on_screen(page, re.compile("no such title|lists 0 films"))).to_be_visible()
    expect(page.get_by_role("button", name="Download")).to_be_enabled()


def test_a_failed_import_whose_file_waits_offers_a_retry_and_a_language_alone_shows(downstream, tmp_path, page: Page):
    config = with_radarr(tmp_path)
    config["movies"][FILM["tmdbId"]].update({"service": "ATVP", "subtitles": "en"})  # a language alone, as YAML may
    server = downstream(config)
    server.sonarr.radarr = [FILM]
    folder = tmp_path / "downloads" / f"radarr-{FILM['tmdbId']}" / "The Long Harbor (2021)"
    folder.mkdir(parents=True)
    (folder / "film.mkv").write_bytes(b"film")  # what the import failed on, still waiting
    failed = {"why": "Radarr's import failed: Permission denied", "at": 1}
    (server.data / "movies.json").write_text(json.dumps({str(FILM["tmdbId"]): {"failed": failed}}))
    server.log_in(page)
    page.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    expect(page.get_by_label("Subtitle Languages")).to_have_value("en")
    expect(page.get_by_role("alert")).to_contain_text("Permission denied")
    expect(page.get_by_role("link", name="Open Downloads")).to_have_count(0)  # nothing downloads: a Retry is offered
    page.get_by_role("button", name="Retry").click()
    expect(page.locator("#live")).to_have_text("The Long Harbor queued")  # handed to Radarr again, not downloaded
    assert not server.downloader.jobs


def waiting_on_radarr(downstream, tmp_path, page: Page):
    """The Long Harbor downloaded and waiting for Radarr's import: Downloading, until the import ends."""
    config = with_radarr(tmp_path)
    config["movies"][FILM["tmdbId"]]["service"] = "ATVP"
    server = downstream(config)
    server.sonarr.radarr = [{**FILM}, ON_DISK]
    folder = tmp_path / "downloads" / f"radarr-{FILM['tmdbId']}" / "The Long Harbor (2021)"
    folder.mkdir(parents=True)
    (folder / "film.mkv").write_bytes(b"film")
    server.log_in(page)
    return server


def import_ends(server, monkeypatch, refused: str = ""):
    """Radarr's import of The Long Harbor ends now, as a download's follower hands it over: the file taken, or refused."""
    movies, film = server.web.movies, server.sonarr.radarr[0]

    def import_movie(*a):
        if refused:
            raise RuntimeError(refused)
        film["hasFile"] = True
        return 9

    monkeypatch.setattr(movies, "import_movie", import_movie)
    sync = server.web.sonarr_sync
    entry = server.config()["movies"][FILM["tmdbId"]]
    movies.import_and_tell(film, entry, sync._coord_downloads(sync.COORDINATOR), "", "", sync.COORDINATOR)


def test_an_import_that_ends_while_the_shelf_is_open_shows_on_it_at_once(downstream, tmp_path, page: Page, monkeypatch):
    server = waiting_on_radarr(downstream, tmp_path, page)
    page.goto(f"{server.url}/#/movies")
    main = page.get_by_role("main")
    expect(main.get_by_role("link", name=re.compile(r"^The Long Harbor, 2021, Downloading"))).to_be_visible()
    page.evaluate("window.kept = 1")  # gone if the page loads again
    import_ends(server, monkeypatch)
    expect(main.get_by_role("link", name=re.compile(r"^The Long Harbor, 2021, On Disk"))).to_be_visible()
    assert page.evaluate("window.kept") == 1


def test_an_import_that_fails_while_the_movie_is_open_shows_with_its_retry(
    downstream, tmp_path, page: Page, monkeypatch
):
    server = waiting_on_radarr(downstream, tmp_path, page)
    page.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    expect(page.locator(".hero .meta")).to_contain_text("Downloading")
    page.get_by_label("Audio Languages").fill("de")  # typed, not saved: the import's end keeps it
    page.evaluate("window.kept = 1")
    import_ends(server, monkeypatch, "Radarr's import failed: Permission denied")
    expect(page.locator(".hero .meta")).to_contain_text("Failed")
    expect(page.get_by_role("alert")).to_contain_text("Permission denied")
    expect(page.get_by_role("button", name="Retry")).to_be_visible()
    expect(page.get_by_label("Audio Languages")).to_have_value("de")
    assert page.evaluate("window.kept") == 1


def test_a_download_that_fails_while_the_movie_is_open_shows_failed_with_its_retry(
    downstream, tmp_path, page: Page, monkeypatch
):
    config = with_radarr(tmp_path)
    config["movies"][FILM["tmdbId"]]["service"] = "ATVP"
    server = downstream(config)
    # the worker fails before any video and never reaches Radarr: no import's end moves the screen, the run's end must
    monkeypatch.setattr(server.web.movies, "import_and_tell", lambda *a: False)
    server.sonarr.radarr = [FILM]
    server.log_in(page)
    page.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    page.get_by_role("button", name="Download").click()
    expect(page.locator("#live")).to_have_text("The Long Harbor queued")
    wait_until(lambda: server.downloader.jobs, 10)
    expect(page.locator(".hero .meta")).to_contain_text("Downloading")
    page.get_by_label("Audio Languages").fill("de")  # typed, not saved: the download's end keeps it
    page.evaluate("window.kept = 1")
    key = server.config()["settings"]["radarr_api_key"]
    for job in server.downloader.jobs.values():  # the worker exits before any video: nothing for Radarr to import
        job.update(input_prompt=None, status="failed", error_message=f"Licence refused by {key}")
    expect(page.locator(".hero .meta")).to_contain_text("Failed", timeout=15_000)
    expect(page.get_by_role("alert")).to_contain_text("Licence refused by •••")
    expect(page.get_by_role("button", name="Retry")).to_be_visible()
    expect(page.get_by_label("Audio Languages")).to_have_value("de")
    assert key not in page.content() and page.evaluate("window.kept") == 1


@pytest.mark.parametrize("screen_of", ["shelf", "movie"])
def test_an_import_that_ends_before_the_live_stream_first_answers_shows_on_its_first_message(
    downstream, tmp_path, page: Page, monkeypatch, screen_of
):
    server = waiting_on_radarr(downstream, tmp_path, page)
    page.route("**/api/runs/live", lambda route: route.abort())  # the stream's first message: only once let through
    page.goto(f"{server.url}/#/movies" + ("" if screen_of == "shelf" else f"/{FILM['tmdbId']}"))

    def shown(word: str):
        if screen_of == "shelf":
            return page.get_by_role("main").get_by_role("link", name=re.compile(rf"^The Long Harbor, 2021, {word}"))
        return page.locator(".hero .meta").filter(has_text=word)

    expect(shown("Downloading")).to_be_visible()
    import_ends(server, monkeypatch)  # Radarr has the file before the browser has heard from the stream at all
    page.unroute("**/api/runs/live")
    expect(shown("On Disk")).to_be_visible(timeout=15_000)  # the stream back, and its first message is the import's end


def test_a_refresh_that_fails_keeps_the_shelf_shown(downstream, tmp_path, page: Page, monkeypatch):
    server = waiting_on_radarr(downstream, tmp_path, page)
    page.goto(f"{server.url}/#/movies")
    downloading = page.get_by_role("main").get_by_role("link", name=re.compile(r"^The Long Harbor, 2021, Downloading"))
    expect(downloading).to_be_visible()
    page.route("**/api/movies", lambda route: route.fulfill(status=502, body="Radarr is down"))
    with page.expect_response("**/api/movies") as answer:
        import_ends(server, monkeypatch)  # the shelf loads again, and Radarr can't be reached
    assert answer.value.status == 502
    page.wait_for_timeout(300)  # the failed answer handled
    expect(page.get_by_role("heading", name="Can’t Reach Radarr")).to_be_hidden()
    expect(downloading).to_be_visible()


def test_movie_page_shows_available_quality_before_download_probed_and_cached(downstream, tmp_path, page: Page):
    config = with_radarr(tmp_path)
    config["movies"][FILM["tmdbId"]]["service"] = "ATVP"
    server = downstream(config)
    server.sonarr.radarr = [FILM]
    server.log_in(page)

    probed = []
    page.on("request", lambda r: r.url.endswith(f"/api/movies/{FILM['tmdbId']}/quality") and probed.append(r.url))
    page.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    expect(page.locator("[data-mq]")).to_contain_text("Apple TV+: 1080p AVC SDR · EC3 5.1")
    expect(page.get_by_role("button", name="Download")).to_be_visible()
    expect(page.locator("#live")).to_have_text("")
    expect(page.get_by_role("alert")).to_have_count(0)
    assert len(probed) == 1
    assert_accessible(page)

    # Cached in movies.json and exposed on GET /api/movies: reload displays immediately without re-probing.
    page.reload()
    expect(page.locator("[data-mq]")).to_contain_text("Apple TV+: 1080p AVC SDR · EC3 5.1")
    page.wait_for_timeout(300)
    assert len(probed) == 1

    # Failed background quality check stays silent (no alert, no #live announcement).
    config["movies"][FILM["tmdbId"]]["title"] = "https://tv.apple.com/movie/broken/umc.cmc.missing"
    server.web.write_config({**server.web.read_config(), "movies": config["movies"]})
    page.reload()
    expect(page.get_by_role("button", name="Download")).to_be_visible()
    page.wait_for_timeout(300)
    expect(page.locator("[data-mq]")).to_be_empty()
    expect(page.get_by_role("alert")).to_have_count(0)
    expect(page.locator("#live")).to_have_text("")


def test_stale_movie_quality_response_does_not_overwrite_saved_setup(downstream, tmp_path, page: Page):
    config = with_radarr(tmp_path)
    config["movies"][FILM["tmdbId"]]["service"] = "ATVP"
    server = downstream(config)
    server.sonarr.radarr = [FILM]
    server.log_in(page)

    held_q = []
    page.route(re.compile(rf"/api/movies/{FILM['tmdbId']}/quality$"), lambda r: held_q.append(r))
    page.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    for _ in range(100):
        if len(held_q) >= 1:
            break
        page.wait_for_timeout(50)
    assert len(held_q) == 1

    # Save a new URL while the first quality probe is still in flight.
    page.get_by_label("Movie URL").fill("https://tv.apple.com/movie/updated/umc.cmc.new")
    page.get_by_role("button", name="Save").click()
    expect(page.locator("#live")).to_have_text("Saved")
    for _ in range(100):
        if len(held_q) >= 2:
            break
        page.wait_for_timeout(50)
    assert len(held_q) == 2

    # Finish the newer probe first, then deliver the stale probe response: the newer badge stays.
    held_q[1].fulfill(json={"video": "2160p HEVC DV", "audio": "EC3 5.1 Atmos", "checked": "2026-12-15T00:00:00+00:00"})
    expect(page.locator("[data-mq]")).to_contain_text("Apple TV+: 2160p HEVC DV · EC3 5.1 Atmos")
    held_q[0].fulfill(json={"video": "720p AVC SDR", "audio": "AAC 2.0", "checked": "2026-12-15T00:00:00+00:00"})
    page.wait_for_timeout(200)
    expect(page.locator("[data-mq]")).to_contain_text("Apple TV+: 2160p HEVC DV · EC3 5.1 Atmos")

"""The Movies screens (#132, #273): Radarr's movies on a shelf, one movie searched on every service, its preferences,
and its download seen in Downloads.

Against the real server and its fakes: Radarr lists The Long Harbor, Night Ferry (on disk) and Quiet Coast; the fake
Downloader has The Long Harbor on Apple TV+ (2160p DV) and on Disney+ (1080p SDR), and Quiet Coast nowhere.
"""

import asyncio
import importlib
import re

import pytest

from playwright.sync_api import Page, expect

from beta_harness import (
    FILM,
    FILM_PAGES,
    _until_route,
    assert_accessible,
    configured,
    tab_key,
    wait_until,
    with_radarr,
)
from downstream.web import catalogue, movies

ON_DISK = {"id": 2, "tmdbId": 700002, "title": "Night Ferry", "year": 2019, "monitored": True, "hasFile": True}
NOWHERE = {"id": 3, "tmdbId": 700003, "title": "Quiet Coast", "year": 2024, "monitored": True, "hasFile": False}
LADDER = {"name": "1080p", "steps": [{"codec": "", "range": "", "min": 1080, "max": 1080}]}
UNSEARCHED = "The last search doesn’t cover the file Radarr has now. Search again before replacing it."
SETTLED = "() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"


def open_library(page: Page):
    page.get_by_role("navigation").first.get_by_role("link", name=re.compile(r"^Library\b")).click()


def open_movies(page: Page):
    open_library(page)
    page.get_by_role("group", name="Library section").get_by_role("button", name="Movies", exact=True).click()
    expect(page).to_have_url(re.compile(r"#/movies$"))


def open_series_tab(page: Page):
    page.get_by_role("group", name="Library section").get_by_role("button", name="TV Shows", exact=True).click()
    expect(page).to_have_url(re.compile(r"#/series$"))


def set_status_filter(page: Page, label: str, *, field: str = "On disk"):
    page.get_by_role("button", name=re.compile(r"^Sort & filter")).click()
    dialog = page.get_by_role("dialog", name="Sort and filter")
    dialog.get_by_role("combobox", name=field).select_option(label=label)
    dialog.get_by_role("button", name=re.compile(r"^Show \d+ title")).click()
    expect(dialog).to_have_count(0)


def shelf(downstream, tmp_path, page: Page):
    server = downstream(with_radarr(tmp_path))
    server.sonarr.radarr = [FILM, ON_DISK, NOWHERE]
    server.log_in(page)
    page.goto(server.url)
    return server


def movie_page(server, page: Page, film: dict = FILM):
    page.goto(f"{server.url}/#/movies/{film['tmdbId']}")
    expect(page.get_by_role("heading", name=film["title"], level=1)).to_be_visible()


def search_services(page: Page):
    """The Available On section, the search asked for and answered."""
    page.locator("[data-search]").click()
    found = page.get_by_role("region", name="Available On")
    expect(found.get_by_role("button", name="Check Again")).to_be_visible()
    return found


def confirm_download(page: Page, button):
    button.click()
    dialog = page.locator("dialog.detail-dialog[open]")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Review", exact=True).click()
    dialog.locator("[data-confirm-download]").click()


def started(server) -> list[str]:
    """The service of each download the fake Downloader was asked for."""
    return [job["service"] for job in server.downloader.jobs.values()]


def test_without_radarr_movies_stays_out_of_the_navigation_and_points_to_its_setup(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(server.url)
    expect(screen.get_by_role("heading", name="Home", exact=True)).to_be_visible()
    open_library(screen)
    tabs = screen.get_by_role("group", name="Library section")
    expect(tabs.get_by_role("button", name="TV Shows", exact=True)).to_be_visible()
    expect(tabs.get_by_role("button", name="Movies", exact=True)).to_have_count(0)
    screen.goto(f"{server.url}/#/movies")
    expect(screen.get_by_role("heading", name="Radarr Isn’t Set Up")).to_be_visible()
    screen.get_by_role("link", name="Set Up Radarr").click()
    expect(screen).to_have_url(re.compile(r"#/settings/connections$"))


def test_the_shelf_lists_radarrs_movies_searched_and_filtered_by_status(downstream, tmp_path, screen):
    shelf(downstream, tmp_path, screen)
    open_movies(screen)
    main = screen.get_by_role("main")
    for tmdb_id, title, status_text in (
        (700001, "The Long Harbor", "Missing"),
        (700002, "Night Ferry", "On disk"),
        (700003, "Quiet Coast", "Missing"),
    ):
        card = main.locator(f'.lib-tile[data-item-key="{tmdb_id}"]')
        expect(card.locator(".lib-open")).to_contain_text(title)
        expect(card.locator(".lib-status-pill")).to_have_text(status_text)
    expect(main.get_by_role("heading", level=1)).to_have_text("Library")
    screen.get_by_role("button", name="Sort & filter").click()
    dialog = screen.get_by_role("dialog", name="Sort and filter")
    expect(dialog.get_by_role("combobox", name="On disk").get_by_role("option")).to_have_text(
        ["All", "Missing", "On disk", "Downloading", "Upgrades"]
    )
    dialog.get_by_role("button", name=re.compile(r"^Show \d+ title")).click()
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)

    search = main.get_by_role("searchbox", name="Filter Movies")
    search.fill("harbor")
    expect(main.locator('.lib-tile[data-item-key="700002"]')).to_have_count(0)
    expect(main.locator('.lib-tile[data-item-key="700001"]')).to_be_visible()
    set_status_filter(screen, "On disk")
    expect(main.get_by_role("heading", name="No Results for “harbor”")).to_be_visible()
    search.fill("")  # On disk alone: Night Ferry, and none other
    expect(main.locator('.lib-tile[data-item-key="700002"]')).to_be_visible()
    expect(main.locator('.lib-tile[data-item-key="700001"], .lib-tile[data-item-key="700003"]')).to_have_count(0)
    search.fill("harbor")
    main.get_by_role("button", name="Clear filters").click()
    expect(main.locator('.lib-tile[data-item-key="700002"]')).to_be_visible()
    main.locator('.lib-tile[data-item-key="700003"] .lib-open').click()
    expect(screen).to_have_url(re.compile(r"#/movies/700003$"))
    expect(screen.get_by_role("heading", name="Quiet Coast", level=1)).to_be_visible()


def sync_movies(server):
    """Publish a simulated external Radarr change before checking the updated shelf."""
    shelf = server.web.app[server.web.catalogue.SHELVES]["movies"]
    asyncio.run_coroutine_threadsafe(shelf.read(refresh=True), shelf.loop).result(5)


def add_harbor_movies(server):
    server.sonarr.radarr.extend(
        {**FILM, "id": i, "tmdbId": 700000 + i, "title": f"Harbor {i}", "hasFile": i == 10} for i in range(10, 50)
    )
    sync_movies(server)


def assert_tab_stays_on_the_shelf(page: Page, top: int):
    scroll = page.locator(".scroll")
    expect(scroll).to_have_js_property("scrollTop", top)
    focused = page.get_by_role("main").locator("a.lib-open:focus")
    expect(focused).to_be_in_viewport()
    href = focused.get_attribute("href")
    # Tabbing past the card's Choose button moves to the next in-viewport card without jumping scrollTop.
    page.keyboard.press(tab_key(page))
    page.keyboard.press(tab_key(page))
    expect(focused).to_be_in_viewport()
    expect(focused).not_to_have_attribute("href", href)
    expect(scroll).to_have_js_property("scrollTop", top)


def test_returning_from_series_keeps_the_keyboard_on_the_scrolled_movies(downstream, tmp_path, page):
    page.set_viewport_size({"width": 1280, "height": 800})
    server = shelf(downstream, tmp_path, page)
    add_harbor_movies(server)
    open_movies(page)
    main = page.get_by_role("main")
    movie = main.locator('.lib-tile[data-item-key="700034"]')
    expect(movie).to_be_visible()
    movie.evaluate("el => el.scrollIntoView({ block: 'end' })")
    top = page.locator(".scroll").evaluate("el => el.scrollTop")
    assert top > 0
    page.get_by_role("navigation").first.get_by_role("link", name=re.compile(r"^Home\b")).click()
    expect(main.get_by_role("heading", name="Home", exact=True)).to_be_visible()
    open_library(page)
    expect(page).to_have_url(re.compile(r"#/movies$"))

    assert_tab_stays_on_the_shelf(page, top)


@pytest.mark.parametrize("back", ["Back to Movies", "browser"])
@pytest.mark.parametrize("change, height", [("none", None), ("resize", None), ("import", None), ("import", 300)])
def test_back_to_the_scrolled_movie_shelf_restores_the_filters_and_focus(
    downstream, tmp_path, screen, back, change, height
):
    if height:
        screen.set_viewport_size({**screen.viewport_size, "height": height})
    server = shelf(downstream, tmp_path, screen)
    add_harbor_movies(server)
    open_movies(screen)
    main = screen.get_by_role("main")
    search = main.get_by_role("searchbox", name="Filter Movies")
    search.fill("Harbor")
    set_status_filter(screen, "Missing")
    movie = main.locator('.lib-tile[data-item-key="700034"] .lib-open')
    movie.focus()
    movie.evaluate("el => el.scrollIntoView({ block: 'end' })")
    scroll = screen.locator(".scroll")
    top = scroll.evaluate("el => el.scrollTop")
    assert top > 0
    screen.keyboard.press("Enter")
    expect(main.get_by_role("heading", name="Harbor 34", exact=True)).to_be_visible()
    if change == "resize":
        screen.set_viewport_size({"width": 390 if screen.viewport_size["width"] == 1280 else 1280, "height": 800})
    elif change == "import":
        next(m for m in server.sonarr.radarr if m["title"] == "Harbor 34")["hasFile"] = True
        sync_movies(server)
    if back == "Back to Movies":
        main.get_by_role("link", name=re.compile(r"^(Back to )?Movies$")).click()
    else:
        screen.go_back()

    expect(search).to_have_value("Harbor")
    expect(main.get_by_role("group", name="Active filters")).to_contain_text("Missing")
    if change != "resize":
        expect(scroll).to_have_js_property("scrollTop", top)
    if change == "import":
        expect(main.locator(".lib-tile")).to_have_count(39)
        expect(movie).to_have_count(0)
        expect(main.locator("a.lib-open:focus")).to_be_in_viewport()
    else:
        expect(movie).to_be_focused()
        expect(movie).to_be_in_viewport()
    expect(main.locator('.lib-tile[data-item-key="700010"], .lib-tile[data-item-key="700003"]')).to_have_count(0)


def test_back_after_a_movie_leaves_the_results_keeps_the_filters_until_cleared(downstream, tmp_path, page):
    server = shelf(downstream, tmp_path, page)
    open_library(page)
    main = page.get_by_role("main")
    series_search = main.get_by_role("searchbox", name="Filter TV Shows")
    series_search.fill("Field")
    set_status_filter(page, "Managed", field="Status")
    page.get_by_role("group", name="Library section").get_by_role("button", name="Movies", exact=True).click()
    search = main.get_by_role("searchbox", name="Filter Movies")
    search.fill("Harbor")
    set_status_filter(page, "Missing")
    main.locator('.lib-tile[data-item-key="700001"] .lib-open').click()
    expect(main.get_by_role("heading", name="The Long Harbor")).to_be_visible()
    server.sonarr.radarr = [{**FILM, "hasFile": True}, ON_DISK, NOWHERE]
    sync_movies(server)
    page.go_back()

    expect(main.get_by_role("heading", name="No Results for “Harbor”")).to_be_visible()
    expect(search).to_have_value("Harbor")
    expect(main.get_by_role("group", name="Active filters")).to_contain_text("Missing")
    expect(search).to_be_focused()
    main.get_by_role("button", name="Clear filters").click()
    expect(search).to_have_value("")
    expect(main.get_by_role("group", name="Active filters")).to_have_count(0)
    expect(main.locator('.lib-tile[data-item-key="700001"] .lib-status-pill')).to_have_text("On disk")
    expect(main.locator('.lib-tile[data-item-key="700003"] .lib-status-pill')).to_have_text("Missing")
    open_series_tab(page)
    expect(series_search).to_have_value("Field")
    expect(main.get_by_role("group", name="Active filters")).to_contain_text("Managed")


@pytest.mark.browser_context_args(timezone_id="America/Los_Angeles")
def test_movie_details_show_release_dates_without_a_timezone_shift(downstream, tmp_path, screen):
    server = shelf(downstream, tmp_path, screen)
    server.sonarr.radarr[0] = {
        **FILM,
        "inCinemas": "2024-02-29T00:00:00Z",
        "digitalRelease": "2024-03-01T00:00:00+11:00",
        "physicalRelease": "2025-01-01",
    }
    sync_movies(server)
    movie_page(server, screen)
    dates = screen.get_by_role("region", name="Release Dates")
    expect(dates.locator(".cell")).to_have_text(["Digital 1 Mar 2024", "Physical 1 Jan 2025", "Theatrical 29 Feb 2024"])
    movie_page(server, screen, NOWHERE)
    expect(dates.locator(".cell")).to_have_text(["Digital Unknown", "Physical Unknown", "Theatrical Unknown"])


def test_a_search_ranks_the_services_that_have_the_movie_and_the_shelf_then_names_the_best(
    downstream, tmp_path, screen
):
    server = shelf(downstream, tmp_path, screen)
    movie_page(server, screen)
    found = screen.get_by_role("region", name="Available On")
    expect(found.get_by_role("heading", name="Not Checked Yet")).to_be_visible()
    search = found.get_by_role("button", name="Search Services")
    expect(search).to_have_text("")
    expect(search.locator('use[href="#i-search"]')).to_be_visible()
    expect(found.locator('use[href="#i-search"]')).to_have_count(1)
    expect(found.get_by_role("listitem")).to_have_count(0)
    expect(screen.get_by_role("button", name=re.compile("^Download"))).to_have_count(0)
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)

    found = search_services(screen)
    expect(screen.locator("#live")).to_have_text("Found on 2 services")
    rows = found.get_by_role("listitem")
    expect(rows).to_have_count(2)
    for i, (tag, name) in enumerate((("ATVP", "Apple TV+"), ("DSNP", "Disney+"))):
        expect(rows.nth(i).get_by_role("img", name=name)).to_be_visible()
        expect(rows.nth(i).locator(f'img[alt="{name}"]')).to_have_attribute("src", f"/services/{tag}.png")
    expect(rows.nth(0)).to_contain_text(
        re.compile(r"Apple TV\+.*2160p H\.265 Dolby Vision · 15\.2 Mbps.*Audio: English, French")
    )
    expect(rows.nth(0)).to_contain_text("Subtitles: English")
    expect(rows.nth(1)).to_contain_text(re.compile(r"Disney\+.*1080p H\.264 SDR · 6\.4 Mbps"))
    expect(found).to_contain_text(re.compile(r"Searched 2 services · \d\d:\d\d"))
    expect(found.get_by_role("button", name="Download from Apple TV+")).to_be_enabled()
    again = found.get_by_role("button", name="Check Again")
    expect(again).to_be_enabled()
    expect(again).to_have_text("")
    expect(again.locator('use[href="#i-search"]')).to_be_visible()

    held = []
    screen.route(f"**/movies/{FILM['tmdbId']}/search", lambda route: held.append(route), times=1)
    again.click()
    for _ in range(100):
        if held:
            break
        screen.wait_for_timeout(50)
    assert held, "Expected Check Again to request a movie search"
    try:
        checking = found.get_by_role("button", name="Checking")
        expect(checking).to_have_attribute("aria-busy", "true")
        expect(checking.locator(".spin")).to_be_visible()
    finally:
        held.pop().continue_()
    expect(again).to_be_enabled()
    expect(search).to_have_count(0)
    assert not server.downloader.jobs  # a search alone downloads nothing
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    assert (
        found.locator(".fnote").first.bounding_box()["y"]
        > found.locator(".panel24").bounding_box()["y"] + found.locator(".panel24").bounding_box()["height"]
    )
    assert (
        screen.locator("[data-setup] .stack").bounding_box()["y"]
        > screen.locator("[data-setup] .group").bounding_box()["y"]
        + screen.locator("[data-setup] .group").bounding_box()["height"]
    )

    screen.goto(f"{server.url}/#/movies")
    tile = screen.get_by_role("main").locator('.lib-tile[data-item-key="700001"]')
    expect(tile.get_by_role("img", name="Apple TV+")).to_be_visible()
    expect(tile.get_by_role("img", name="Disney+")).to_be_visible()


@pytest.mark.parametrize(("both", "catalog"), [(False, "itunes"), (True, "itunes"), (True, "subscription")])
def test_itunes_movie_uses_the_apple_adapter_for_downloads(downstream, tmp_path, page, both, catalog):
    server = shelf(downstream, tmp_path, page)
    hit = {"id": FILM_PAGES["ATVP"], "title": FILM["title"], "type": "movie"}
    server.downloader.search_results["ATVP"] = [{**hit, "catalog": "itunes"}]
    if both:
        server.downloader.search_results["ATVP"].append(hit)
    movie_page(server, page)
    found = search_services(page)
    labels = ["Apple TV+", "iTunes"] if both else ["iTunes"]
    for index, name in enumerate(labels):
        row = found.get_by_role("listitem").nth(index)
        expect(row.get_by_text(name, exact=True)).to_be_visible()
        expect(row.get_by_role("img", name=name)).to_be_visible()
    expect(found.locator('img[alt="iTunes"]')).to_have_attribute("src", "/services/ITUNES.png")
    expect(found.locator('img[alt="iTunes"]')).to_have_js_property("naturalWidth", 100)
    if not both:
        expect(found.get_by_role("img", name="Apple TV+")).to_have_count(0)
        page.goto(f"{server.url}/#/movies")
        tile = page.locator('.lib-tile[data-item-key="700001"]')
        expect(tile.get_by_role("img", name="iTunes")).to_be_visible()
        tile.locator(".lib-open").click()
    with page.expect_request(f"**/api/movies/{FILM['tmdbId']}/download") as sent:
        name = "iTunes" if catalog == "itunes" else "Apple TV+"
        confirm_download(page, found.get_by_role("button", name=f"Download from {name}"))
    assert sent.value.post_data_json == {"service": "ATVP", "title": FILM_PAGES["ATVP"], "catalog": catalog}
    wait_until(lambda: started(server) == ["ATVP"])


def test_the_movies_ladder_decides_the_best_and_a_match_outside_it_cannot_be_downloaded(
    downstream, tmp_path, page: Page
):
    server = downstream({**with_radarr(tmp_path), "quality_ladders": [LADDER]})
    server.sonarr.radarr = [FILM]
    server.log_in(page)
    page.route("**/services/DSNP.png", lambda route: route.fulfill(status=404))
    movie_page(server, page)
    found = search_services(page)
    fallback = found.get_by_role("img", name="Disney+")
    expect(fallback).to_be_visible()
    expect(fallback.locator("img")).to_be_hidden()
    assert "DSNP" in fallback.evaluate("el => getComputedStyle(el, '::after').content")
    page.get_by_label("Quality").select_option("1080p")
    page.get_by_role("button", name="Save").click()
    expect(page.locator("#live")).to_have_text("Saved")
    expect(
        found.get_by_role("heading", name="Not Checked Yet")
    ).to_be_visible()  # ranked by another ladder: asked again
    rows = search_services(page).get_by_role("listitem")
    expect(rows.nth(0)).to_contain_text(re.compile(r"Disney\+.*Step 1: 1080p"))
    expect(rows.nth(1)).to_contain_text(re.compile(r"Apple TV\+.*Outside quality ladder 1080p"))
    expect(found.get_by_role("button", name="Download from Apple TV+")).to_be_disabled()
    page.wait_for_function(SETTLED)
    assert_accessible(page)
    confirm_download(page, found.get_by_role("button", name="Download from Disney+"))
    expect(page.locator("#live")).to_have_text("The Long Harbor queued")
    wait_until(lambda: started(server) == ["DSNP"])


def test_the_match_picked_is_the_one_downloaded_and_it_shows_in_downloads(downstream, tmp_path, page: Page):
    server = shelf(downstream, tmp_path, page)
    page.set_viewport_size({"width": 1280, "height": 800})
    movie_page(server, page)
    found = search_services(page)
    page.get_by_label("Quality").select_option("off")
    with page.expect_request("**/download") as asked:
        confirm_download(page, found.get_by_role("button", name="Download from Disney+"))
    assert asked.value.post_data_json == {"service": "DSNP", "title": FILM_PAGES["DSNP"]}
    expect(page.locator("#live")).to_have_text("The Long Harbor queued")
    wait_until(lambda: started(server) == ["DSNP"])
    expect(page.locator(".detail-pills")).to_contain_text("Downloading")
    expect(page.get_by_label("Quality")).to_have_value("off")
    for name in ("Download from Apple TV+", "Download from Disney+"):  # one at a time
        expect(found.get_by_role("button", name=name)).to_be_disabled()
    page.get_by_role("link", name="Open Downloads").click()
    job = page.get_by_role("main").get_by_role(
        "region", name=re.compile("6-digit code")
    )  # the fake film's job asks one
    expect(job).to_contain_text("The Long Harbor (2021) · Disney+")  # no SxxEyy, no empty part between dots
    expect(job).not_to_contain_text(re.compile(r"S\d\dE\d\d|· ·|undefined|null"))
    expect(job.get_by_role("button", name="Stop The Long Harbor (2021)", exact=True)).to_be_visible()


def test_a_movie_found_nowhere_says_so_with_the_services_that_failed(downstream, tmp_path, screen, monkeypatch):
    server = shelf(downstream, tmp_path, screen)
    real = server.web.movies.search_service

    def search_service(service, *a, **kw):
        if service == "DSNP":
            raise RuntimeError("Login refused at https://me:hunter2@disneyplus.com/login")
        return real(service, *a, **kw)

    monkeypatch.setattr(server.web.movies, "search_service", search_service)
    movie_page(server, screen, NOWHERE)
    found = search_services(screen)
    # Login failure is surfaced as an inline Sign in offer card without leaking credentials.
    expect(found).to_contain_text("Searched 2 services")
    expect(found).to_contain_text("Disney+")
    expect(found).to_contain_text("Login refused")
    expect(found.get_by_role("button", name="Sign in to Disney+")).to_be_visible()
    assert "hunter2" not in screen.content()
    expect(found.get_by_role("button", name="Check Again")).to_be_enabled()
    expect(found.get_by_role("button", name=re.compile("^Download"))).to_have_count(0)
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)


def test_movie_languages_save_and_clear_in_download_settings(downstream, tmp_path, screen):
    server = shelf(downstream, tmp_path, screen)
    screen.goto(f"{server.url}/#/settings/downloads")
    movies = screen.get_by_role("region", name="Movies")
    audio = movies.get_by_label("Audio Languages")
    subs = movies.get_by_label("Subtitle Languages")
    save = screen.locator(".savebar .btn")
    expect(audio).to_have_value("")
    expect(subs).to_have_value("")
    expect(save).to_be_disabled()
    audio.fill("en, --quality")
    save.click()
    expect(audio).to_have_attribute("aria-invalid", "true")
    expect(movies).to_contain_text("Movie audio languages")
    audio.fill("fr, en, fr")
    subs.fill("all, -es")
    save.click()
    expect(screen.locator("#live")).to_have_text("Saved")
    screen.reload()
    expect(audio).to_have_value("fr, en")
    expect(subs).to_have_value("all, -es")
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)

    server.downloader.search_results["DSNP"] = [{"id": "quiet-coast", "title": NOWHERE["title"], "type": "movie"}]
    server.downloader.titles_by_source["DSNP", "quiet-coast"] = [
        {"type": "movie", "name": NOWHERE["title"], "year": NOWHERE["year"]}
    ]
    for film, svc_name in ((FILM, "Apple TV+"), (NOWHERE, "Disney+")):
        movie_page(server, screen, film)
        expect(screen.get_by_label(re.compile("Audio Languages|Subtitle Languages"))).to_have_count(0)
        found = search_services(screen)
        confirm_download(screen, found.get_by_role("button", name=f"Download from {svc_name}"))
        expect(screen.locator(".detail-pills")).to_contain_text("Downloading")
    wait_until(lambda: len(started(server)) == 2)
    jobs = server.downloader.engine.recorded("jobs.start")
    assert {args[1] for args, _ in jobs} == {FILM_PAGES["ATVP"], "quiet-coast"}
    for _, job in jobs:
        assert (job["options"]["a_lang"], job["options"]["s_lang"]) == (["fr", "en"], ["all", "-es"])

    screen.goto(f"{server.url}/#/settings/downloads")
    audio.fill("")
    subs.fill("")
    save.click()
    expect(screen.locator("#live")).to_have_text("Saved")
    screen.reload()
    expect(audio).to_have_value("")
    expect(subs).to_have_value("")


def test_a_movies_quality_is_saved_and_its_options_never_reach_the_page(downstream, tmp_path, page: Page):
    server = shelf(downstream, tmp_path, page)
    movie_page(server, page)
    preferences = page.get_by_role("group", name="Preferences")
    expect(preferences.locator("label")).to_have_text(["Quality"])
    page.get_by_label("Quality").select_option("off")
    page.get_by_role("button", name="Save").click()
    expect(page.locator("#live")).to_have_text("Saved")
    page.reload()
    expect(page.get_by_label("Quality")).to_have_value("off")
    assert server.config()["movies"][FILM["tmdbId"]] == {
        "ladder": "off",
        "options": {"--proxy": "http://user:hunter2@proxy:3128"},
    }
    search_services(page)
    assert "hunter2" not in page.content()
    answer = page.evaluate("() => fetch('/api/movies', { headers: { 'X-DownStream': '1' } }).then(r => r.text())")
    assert "The Long Harbor" in answer and FILM_PAGES["DSNP"] in answer
    assert not [w for w in ("hunter2", '"options"', '"service_options"') if w in answer]  # nor its API answer


@pytest.mark.parametrize("service", ["Disney+", "Apple TV+"])
def test_a_download_refused_is_said_where_it_was_asked(downstream, tmp_path, page: Page, service):
    server = shelf(downstream, tmp_path, page)
    movie_page(server, page)
    found = search_services(page)
    server.sonarr.radarr = [{**FILM, "hasFile": True}]  # Radarr got it by itself since the page was drawn
    confirm_download(page, found.get_by_role("button", name=f"Download from {service}"))
    expect(page.get_by_role("alert")).to_have_text("Radarr already has The Long Harbor (2021)")
    expect(page.locator(".detail-pills")).to_contain_text("On disk")
    expect(found.get_by_role("button", name=f"Download from {service}")).to_have_count(0)
    assert not server.downloader.jobs


def test_a_failed_import_whose_file_waits_offers_a_retry(downstream, tmp_path, page: Page):
    config = with_radarr(tmp_path)
    config["movies"][FILM["tmdbId"]].update({"subtitles": "en"})
    server = downstream(config)
    server.sonarr.radarr = [{**FILM}]
    server.sonarr.radarr_import_error = "Permission denied"
    folder = tmp_path / "downloads" / f"radarr-{FILM['tmdbId']}" / "The Long Harbor (2021)"
    folder.mkdir(parents=True)
    (folder / "film.mkv").write_bytes(b"film")  # what the import failed on, still waiting
    failed = {"why": "Radarr's import failed: Permission denied", "at": 1}
    cached = {
        "searched": ["ATVP"],
        "matches": [
            {
                "service": "ATVP",
                "catalog": "subscription",
                "title": FILM_PAGES["ATVP"],
                "ladder_fit": True,
                "audio": [],
                "subtitles": [],
            }
        ],
        "failures": [],
        "ladder_name": "",
        "searched_at": 1,
    }
    server.web.movies.change_state(server.web.sonarr_sync.COORDINATOR, FILM["tmdbId"], failed=failed, search=cached)
    server.log_in(page)
    page.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    expect(page.get_by_role("alert")).to_contain_text("Permission denied")
    expect(page.get_by_label("Subtitle Languages")).to_have_count(0)
    assert (
        page.locator(".callout").bounding_box()["y"]
        > page.locator(".detail-head").bounding_box()["y"] + page.locator(".detail-head").bounding_box()["height"]
    )
    expect(page.get_by_role("link", name="Open Downloads")).to_have_count(0)  # nothing downloads: a Retry is offered
    expect(page.get_by_role("button", name="Download from Apple TV+")).to_be_disabled()  # its file is here
    # Refused retry surfaces the error instead of announcing success
    with page.expect_request("**/download") as asked:
        page.get_by_role("button", name="Retry Import").click()
    assert asked.value.post_data_json == {}  # hands the waiting file to Radarr, never re-validating a cached service
    expect(page.locator("[data-err]")).to_contain_text("Radarr answered with an error")
    # Accepted retry hands the file to Radarr and moves the movie to On disk
    server.sonarr.radarr_import_error = ""
    page.get_by_role("button", name="Retry Import").click()
    expect(page.locator("#live")).to_have_text("The Long Harbor handed to Radarr")
    expect(page.locator(".detail-pills")).to_contain_text("On disk")
    assert not server.downloader.jobs


def waiting_on_radarr(downstream, tmp_path, page: Page):
    """The Long Harbor downloaded and waiting for Radarr's import: Downloading, until the import ends."""
    server = downstream(with_radarr(tmp_path))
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
    movies.import_and_tell(film, sync.COORDINATOR.downloads_dir(), "", "", sync.COORDINATOR)


def test_an_import_that_ends_while_the_shelf_is_open_shows_on_it_at_once(downstream, tmp_path, page: Page, monkeypatch):
    server = waiting_on_radarr(downstream, tmp_path, page)
    page.goto(f"{server.url}/#/movies")
    main = page.get_by_role("main")
    tile = main.locator('.lib-tile[data-item-key="700001"]')
    expect(tile.locator(".lib-status-pill")).to_have_text("Downloading")
    search = main.get_by_role("searchbox", name="Filter Movies")
    search.focus()
    page.evaluate("window.kept = 1")  # gone if the page loads again
    import_ends(server, monkeypatch)
    expect(tile.locator(".lib-status-pill")).to_have_text("On disk")
    expect(search).to_be_focused()
    assert page.evaluate("window.kept") == 1


def test_a_refresh_that_removes_the_focused_movie_returns_focus_to_search(downstream, tmp_path, page, monkeypatch):
    server = waiting_on_radarr(downstream, tmp_path, page)
    page.goto(f"{server.url}/#/movies")
    search = page.get_by_role("searchbox", name="Filter Movies")
    search.fill("Harbor")
    set_status_filter(page, "Downloading")
    movie = page.locator('.lib-tile[data-item-key="700001"] .lib-open')
    movie.click()
    expect(page.get_by_role("heading", name="The Long Harbor")).to_be_visible()
    page.go_back()
    expect(movie).to_be_focused()
    import_ends(server, monkeypatch)
    expect(page.get_by_role("heading", name="No Results for “Harbor”")).to_be_visible()
    expect(search).to_be_focused()
    expect(search).to_have_value("Harbor")
    expect(page.get_by_role("group", name="Active filters")).to_contain_text("Downloading")


def test_a_refresh_that_removes_a_movie_keeps_focus_in_the_scrolled_results(downstream, tmp_path, page, monkeypatch):
    page.set_viewport_size({"width": 1280, "height": 800})
    server = waiting_on_radarr(downstream, tmp_path, page)
    add_harbor_movies(server)
    page.goto(f"{server.url}/#/movies")
    set_status_filter(page, "Missing")
    movie = page.locator('.lib-tile[data-item-key="700034"] .lib-open')
    movie.focus()
    movie.evaluate("el => el.scrollIntoView({ block: 'center' })")
    top = page.locator(".scroll").evaluate("el => el.scrollTop")
    assert top > 0
    next(m for m in server.sonarr.radarr if m["title"] == "Harbor 34")["hasFile"] = True
    import_ends(server, monkeypatch)

    expect(movie).to_have_count(0)
    expect(page.get_by_role("group", name="Active filters")).to_contain_text("Missing")
    assert_tab_stays_on_the_shelf(page, top)


@pytest.mark.parametrize("renamed", [False, True])
def test_a_refresh_does_not_move_the_shelf_after_scrolling_away(downstream, tmp_path, page, monkeypatch, renamed):
    server = waiting_on_radarr(downstream, tmp_path, page)
    add_harbor_movies(server)
    page.goto(f"{server.url}/#/movies")
    search = page.get_by_role("searchbox", name="Filter Movies")
    search.fill("Harbor")
    movie = page.locator('.lib-tile[data-item-key="700001"] .lib-open')
    movie.click()
    expect(page.get_by_role("heading", name="The Long Harbor")).to_be_visible()
    page.go_back()
    expect(movie).to_be_focused()
    other = page.locator('.lib-tile[data-item-key="700016"] .lib-open')
    other.evaluate("el => el.scrollIntoView({ block: 'start' })")
    expect(movie).not_to_be_in_viewport()
    scroll = page.locator(".scroll")
    top = scroll.evaluate("el => el.scrollTop")
    assert top > 0
    if renamed:
        server.sonarr.radarr[0]["title"] = "The Long Harbour"
    import_ends(server, monkeypatch)
    if renamed:
        expect(movie).to_have_count(0)
        expect(page.get_by_role("main").locator("a.lib-open:focus")).to_be_in_viewport()
    else:
        expect(page.locator('.lib-tile[data-item-key="700001"] .lib-status-pill')).to_have_text("On disk")
        expect(movie).to_be_focused()
    expect(search).to_have_value("Harbor")
    expect(scroll).to_have_js_property("scrollTop", top)


def test_an_import_that_fails_while_the_movie_is_open_shows_with_its_retry(
    downstream, tmp_path, page: Page, monkeypatch
):
    server = waiting_on_radarr(downstream, tmp_path, page)
    page.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    expect(page.locator(".detail-pills")).to_contain_text("Downloading")
    page.get_by_label("Quality").select_option("off")
    page.evaluate("window.kept = 1")
    import_ends(server, monkeypatch, "Radarr's import failed: Permission denied")
    expect(page.locator(".detail-pills")).to_contain_text("Failed")
    expect(page.get_by_role("alert")).to_contain_text("Permission denied")
    expect(page.get_by_role("button", name="Retry Import")).to_be_visible()
    expect(page.get_by_label("Quality")).to_have_value("off")
    assert page.evaluate("window.kept") == 1


def test_a_download_that_fails_while_the_movie_is_open_shows_failed_and_can_start_again(
    downstream, tmp_path, page: Page, monkeypatch
):
    server = downstream(with_radarr(tmp_path))
    # the worker fails before any video and never reaches Radarr: no import's end moves the screen, the run's end must
    monkeypatch.setattr(server.web.movies, "import_and_tell", lambda *a: False)
    server.sonarr.radarr = [FILM]
    server.log_in(page)
    movie_page(server, page)
    found = search_services(page)
    confirm_download(page, found.get_by_role("button", name="Download from Apple TV+"))
    expect(page.locator("#live")).to_have_text("The Long Harbor queued")
    wait_until(lambda: server.downloader.jobs, 10)
    expect(page.locator(".detail-pills")).to_contain_text("Downloading")
    page.get_by_label("Quality").select_option("off")
    page.evaluate("window.kept = 1")
    key = server.config()["settings"]["radarr_api_key"]
    for job in server.downloader.jobs.values():  # the worker exits before any video: nothing for Radarr to import
        job.update(input_prompt=None, status="failed", error_message=f"Licence refused by {key}")
    expect(page.locator(".detail-pills")).to_contain_text("Failed", timeout=15_000)
    expect(page.get_by_role("alert")).to_contain_text("Licence refused by •••")
    expect(
        found.get_by_role("button", name="Download from Apple TV+")
    ).to_be_enabled()  # nothing waits: downloaded again
    expect(page.get_by_label("Quality")).to_have_value("off")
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
            return page.locator('.lib-tile[data-item-key="700001"] .lib-status-pill').filter(has_text=word)
        return page.locator(".detail-pills").filter(has_text=word)

    expect(shown("Downloading")).to_be_visible()
    import_ends(server, monkeypatch)  # Radarr has the file before the browser has heard from the stream at all
    page.unroute("**/api/runs/live")
    expect(shown("On disk")).to_be_visible(timeout=15_000)  # the stream back, and its first message is the import's end


def test_a_refresh_that_fails_keeps_the_shelf_shown(downstream, tmp_path, page: Page, monkeypatch):
    server = waiting_on_radarr(downstream, tmp_path, page)
    page.goto(f"{server.url}/#/movies")
    downloading = page.locator('.lib-tile[data-item-key="700001"] .lib-status-pill').filter(has_text="Downloading")
    expect(downloading).to_be_visible()
    page.route("**/api/movies", lambda route: route.fulfill(status=502, body="Radarr is down"))
    with page.expect_response("**/api/movies") as answer:
        import_ends(server, monkeypatch)  # the shelf loads again, and Radarr can't be reached
    assert answer.value.status == 502
    page.wait_for_timeout(300)  # the failed answer handled
    expect(page.get_by_role("heading", name="Can’t Reach Radarr")).to_be_hidden()
    expect(downloading).to_be_visible()


def status_on(page: Page, screen_of: str, word: str | re.Pattern):
    """The Long Harbor's status, on the shelf's tile or on the movie's own page."""
    if screen_of == "shelf":
        return page.locator('.lib-tile[data-item-key="700001"] .lib-status-pill').filter(has_text=word)
    return page.locator(".detail-pills").filter(has_text=word)


def movies_url(server, screen_of: str) -> str:
    return f"{server.url}/#/movies" + ("" if screen_of == "shelf" else f"/{FILM['tmdbId']}")


def two_refreshes(server, page: Page, monkeypatch) -> list:
    """Two imports end, one after the other: the refresh each asks for, held until the test answers it."""
    held: list = []
    page.route(re.compile(r"/api/movies$"), lambda route: held.append(route))
    for n in (1, 2):
        import_ends(server, monkeypatch)
        _until_route(page, lambda n=n: len(held) == n)
    return held


def answer(server, page: Page, route, status: str | None) -> None:
    """One held refresh answered, its movie on that status (None: Radarr can't be reached), and drawn."""
    with page.expect_response(lambda r: r.request == route.request) as answered:
        if status is None:
            route.fulfill(status=502, body="Radarr is down")
        else:
            listed = page.request.get(f"{server.url}/api/movies", headers={"X-DownStream": "1"}).json()
            rows = [{**m, "status": status} if m["tmdbId"] == FILM["tmdbId"] else m for m in listed["movies"]]
            route.fulfill(json={**listed, "movies": rows})
    answered.value.finished()
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")


@pytest.mark.parametrize("newer_answers_first", [False, True], ids=["older-first", "newer-first"])
@pytest.mark.parametrize(
    "older, newer, shown",
    [("imported", None, "On disk"), ("imported", "missing", "Missing"), (None, None, "Downloading")],
    ids=["newer-fails", "both-succeed", "both-fail"],
)
@pytest.mark.parametrize("screen_of", ["shelf", "movie"])
def test_two_refreshes_that_overlap_show_the_newest_that_succeeded(
    downstream, tmp_path, page: Page, monkeypatch, screen_of, older, newer, shown, newer_answers_first
):
    server = waiting_on_radarr(downstream, tmp_path, page)
    page.goto(movies_url(server, screen_of))
    expect(status_on(page, screen_of, "Downloading")).to_be_visible()
    held = two_refreshes(server, page, monkeypatch)
    answers = [(held[0], older), (held[1], newer)]
    for route, status in reversed(answers) if newer_answers_first else answers:
        answer(server, page, route, status)
    expect(status_on(page, screen_of, shown)).to_be_visible()
    expect(page.get_by_role("heading", name="Can’t Reach Radarr")).to_have_count(0)

    # the other screen opens on the cached answer, its own refresh still held: the newest that succeeded there too
    other = "movie" if screen_of == "shelf" else "shelf"
    page.goto(movies_url(server, other))
    expect(status_on(page, other, shown)).to_be_visible()


def test_a_movie_gone_from_radarr_stays_gone_when_the_newer_refresh_fails(
    downstream, tmp_path, page: Page, monkeypatch
):
    server = waiting_on_radarr(downstream, tmp_path, page)
    page.goto(movies_url(server, "movie"))
    expect(status_on(page, "movie", "Downloading")).to_be_visible()
    older, newer = two_refreshes(server, page, monkeypatch)
    with page.expect_response(lambda r: r.request == older.request):
        older.fulfill(json={"radarr": True, "movies": [], "ended": 0})
    gone = page.get_by_role("heading", name="Can’t Find This Movie")
    expect(gone).to_be_visible()
    answer(server, page, newer, None)
    expect(gone).to_be_visible()


def test_a_refresh_left_over_from_another_movie_never_shows_on_this_one(downstream, tmp_path, page: Page, monkeypatch):
    server = waiting_on_radarr(downstream, tmp_path, page)
    page.goto(movies_url(server, "movie"))
    expect(status_on(page, "movie", "Downloading")).to_be_visible()
    held = two_refreshes(server, page, monkeypatch)
    page.evaluate(f"location.hash = '#/movies/{ON_DISK['tmdbId']}'")
    _until_route(page, lambda: len(held) == 3)  # Night Ferry's own, not answered yet
    answer(server, page, held[0], "imported")
    expect(page.get_by_role("heading", name=FILM["title"], level=1)).to_have_count(0)
    answer(server, page, held[2], "imported")
    expect(page.get_by_role("heading", name=ON_DISK["title"], level=1)).to_be_visible()


@pytest.mark.parametrize("screen_of", ["shelf", "movie"])
def test_a_first_answer_from_before_a_restart_is_asked_for_again(downstream, tmp_path, page: Page, screen_of):
    """The old process's answer arrives after the new one's first frame, and the new one counts from lower down."""
    server = waiting_on_radarr(downstream, tmp_path, page)
    listed = page.request.get(f"{server.url}/api/movies", headers={"X-DownStream": "1"}).json()
    held: list = []
    page.route(re.compile(r"/api/movies$"), lambda route: held.append(route))
    page.add_init_script(
        "window.EventSource = class extends EventSource { constructor(url) { super(url);"
        " this.addEventListener('message', () => { window.heard = true; }); } }"
    )
    page.goto(movies_url(server, screen_of))
    _until_route(page, lambda: len(held) == 1)
    page.wait_for_function("window.heard")
    held[0].fulfill(json={**listed, "ended": listed["ended"] + 1})
    _until_route(page, lambda: len(held) == 2)
    answer(server, page, held[1], "imported")
    expect(status_on(page, screen_of, "On disk")).to_be_visible()


@pytest.mark.parametrize("screen_of", ["shelf", "movie"])
def test_an_answer_before_the_live_stream_opens_asks_for_the_movies_once(downstream, tmp_path, page: Page, screen_of):
    """A process that counts from 0 answers -1 until its first read of Radarr."""
    server = waiting_on_radarr(downstream, tmp_path, page)
    listed = page.request.get(f"{server.url}/api/movies", headers={"X-DownStream": "1"}).json()
    asked: list = []
    page.route(re.compile(r"/api/runs/live"), lambda route: route.abort())
    page.route(
        re.compile(r"/api/movies$"),
        lambda route: (asked.append(route), route.fulfill(json={**listed, "ended": -1})),
    )
    page.goto(movies_url(server, screen_of))
    expect(status_on(page, screen_of, "Downloading")).to_be_visible()
    page.wait_for_timeout(500)
    assert len(asked) == 1


class Restarts:
    """The page's server, stopped and started again as a new process at the same address. Its live stream is the real
    one: cut as a stopped server cuts it, and let back only once the test says the new process is up."""

    def __init__(self, downstream, tmp_path, page: Page, monkeypatch):
        self.downstream, self.page, self.monkeypatch = downstream, page, monkeypatch
        self.asked: list = []  # every refresh of the movies that reached a server
        importlib.reload(movies)  # a process counts from its own start
        self.server = waiting_on_radarr(downstream, tmp_path, page)
        self.film = self.server.sonarr.radarr[0]
        self.file = next((tmp_path / "downloads").rglob("film.mkv"))
        self.up = True
        page.add_init_script(
            "window.EventSource = class extends EventSource { constructor(url) { super(url);"
            " (window.streams ??= []).push(this); this.addEventListener('message', e => { this.last = e; }); } }"
        )
        page.route(re.compile(r"/api/"), self.reach)

    @property
    def shelf(self) -> catalogue.Shelf:
        return self.server.web.app[catalogue.SHELVES]["movies"]

    def reach(self, route) -> None:
        if not self.up:
            route.abort()
            return
        if route.request.url.endswith("/api/movies"):
            self.asked.append(route.request)
        route.continue_()

    def cut(self) -> None:
        self.page.evaluate("() => { const s = streams.at(-1); s.close(); s.onerror(new Event('error')); }")

    def stop(self) -> None:
        """Radarr takes the file as this process stops: the library it saved still has the movie waiting."""
        self.up = False
        self.shelf.source = lambda: ""  # a stopped process saves nothing more
        self.cut()
        self.film["hasFile"] = True
        self.file.unlink()

    def start(self, imports: int = 0, *, synced: bool) -> None:
        """On the same data folder: its settings, sign-in and saved library. synced: its first read of Radarr is over
        before the page is back, else that read waits for sync()."""
        importlib.reload(movies)
        self.monkeypatch.setattr(catalogue, "STARTUP_DELAY", 3600)
        self.server = self.downstream(sweep=False, replaces=self.server)
        self.server.sonarr.radarr = [self.film, ON_DISK]
        self.server.web.movies.imports_ended += imports
        if synced:
            self.sync()
            wait_until(lambda: self.shelf.current and self.shelf.current["data"]["movies"][0]["hasFile"])
        self.up = True

    def sync(self) -> None:
        self.shelf.loop.call_soon_threadsafe(self.shelf.wake.set)


@pytest.mark.parametrize(
    "imports, synced",
    [(0, False), (0, True), (1, True)],
    ids=["no-imports-before-its-first-read", "no-imports", "one-import-each"],
)
@pytest.mark.parametrize("screen_of", ["shelf", "movie"])
def test_an_import_that_ends_across_a_restart_shows_once_the_page_reconnects(
    downstream, tmp_path, page: Page, monkeypatch, screen_of, imports, synced
):
    host = Restarts(downstream, tmp_path, page, monkeypatch)
    host.server.web.movies.imports_ended += imports
    page.goto(movies_url(host.server, screen_of))
    expect(status_on(page, screen_of, "Downloading")).to_be_visible()
    page.evaluate("window.kept = 1")
    host.stop()
    before = len(host.asked)
    host.start(imports, synced=synced)  # as many imports as the page last heard of from the old process
    _until_route(page, lambda: len(host.asked) > before, 15_000)
    if not synced:
        expect(status_on(page, screen_of, "Downloading")).to_have_count(0)  # answered from the saved library
        host.sync()
    expect(status_on(page, screen_of, "On disk")).to_be_visible()
    assert page.evaluate("window.kept") == 1

    # the same process from now on, and no new import: each frame, and a reconnect, ask for nothing
    page.wait_for_timeout(600)
    asked = len(host.asked)
    page.evaluate("() => { for (let i = 0; i < 3; i++) streams.at(-1).onmessage(streams.at(-1).last); }")
    streams = page.evaluate("streams.length")
    host.cut()
    page.wait_for_function("n => streams.length > n && streams.at(-1).last", arg=streams)
    page.wait_for_timeout(300)
    assert len(host.asked) == asked


@pytest.mark.parametrize("screen_of", ["shelf", "movie"])
def test_a_screen_whose_first_refresh_died_with_the_server_refreshes_once_it_is_back(
    downstream, tmp_path, page: Page, monkeypatch, screen_of
):
    host = Restarts(downstream, tmp_path, page, monkeypatch)
    page.goto(movies_url(host.server, "movie" if screen_of == "shelf" else "shelf"))
    expect(page.locator(".detail-pills, .lib-tile").first).to_be_visible()
    host.up = False  # this screen opens on the cached movies, and its own refresh never arrives
    with page.expect_event("requestfailed", lambda r: r.url.endswith("/api/movies")):
        page.evaluate("url => { location.hash = new URL(url).hash; }", movies_url(host.server, screen_of))
    expect(status_on(page, screen_of, "Downloading")).to_be_visible()
    host.stop()
    host.start(synced=True)
    expect(status_on(page, screen_of, "On disk")).to_be_visible(timeout=15_000)


def test_on_disk_details_refresh_after_replacement_without_losing_edits(downstream, tmp_path, screen, monkeypatch):
    server = shelf(downstream, tmp_path, screen)
    info = {
        "resolution": "3840x1600",
        "videoCodec": "HEVC",
        "videoDynamicRangeType": "DV HDR10",
        "videoBitrate": 18_500_000,
        "audioCodec": "EAC3",
        "audioChannels": 5.1,
        "audioLanguages": "eng/fre",
        "subtitles": "spa",
    }
    file = {"id": 5, "size": 12_500_000_000, "releaseGroup": "NTb", "mediaInfo": info}
    server.sonarr.radarr = [{**FILM, "hasFile": True, "movieFile": file}]
    movie_page(server, screen)
    pills = screen.locator(".detail-pills .detail-pill")
    expect(pills).to_have_text(["On disk", "2160p Dolby Vision", "Dolby Digital+ 5.1", "12.5 GB"])
    found = search_services(screen)
    assert screen.locator(".detail-pills").bounding_box()["y"] < found.bounding_box()["y"]
    screen.get_by_label("Quality").select_option("off")
    server.sonarr.radarr[0]["movieFile"] = {"id": 9, "mediaInfo": {"width": 1920, "height": 800, "videoCodec": "x264"}}
    import_ends(server, monkeypatch)
    expect(pills).to_have_text(["On disk", "1080p"])
    expect(screen.get_by_label("Quality")).to_have_value("off")


def test_an_on_disk_movie_can_be_searched_redownloaded_and_retried(downstream, tmp_path, page: Page):
    server = downstream(with_radarr(tmp_path))
    on_disk = {**FILM, "hasFile": True, "movieFile": {"id": 5}}
    server.sonarr.radarr = [on_disk]
    server.log_in(page)
    movie_page(server, page, on_disk)
    expect(page.locator(".detail-pills .detail-pill")).to_have_text(["On disk"])

    found = search_services(page)
    expect(page.locator("#live")).to_have_text("Found on 2 services")
    expect(found.get_by_role("button", name="Check Again")).to_be_enabled()
    expect(found.get_by_role("button", name="Replace from Apple TV+")).to_be_enabled()
    expect(found.get_by_role("button", name="Replace from Disney+")).to_be_enabled()
    page.wait_for_function(SETTLED)
    assert_accessible(page)

    with page.expect_request("**/download") as asked:
        confirm_download(page, found.get_by_role("button", name="Replace from Disney+"))
    assert asked.value.post_data_json == {
        "service": "DSNP",
        "title": FILM_PAGES["DSNP"],
        "replace": True,
        "movieFileId": 5,
    }
    expect(page.locator("#live")).to_have_text("The Long Harbor queued")
    wait_until(lambda: started(server) == ["DSNP"])
    expect(page.locator(".detail-pills")).to_contain_text("Downloading")
    expect(page.get_by_role("link", name="Open Downloads")).to_be_visible()
    expect(found.get_by_role("button", name="Download from Disney+")).to_be_disabled()

    # If the replacement file fails to import, On disk shows Retry Import and ManualImport replaces the old file id.
    folder = tmp_path / "downloads" / f"radarr-{FILM['tmdbId']}" / "The Long Harbor (2021)"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "film.mkv").write_bytes(b"new film")
    server.sonarr.radarr_import_error = "Permission denied"
    for job in server.downloader.jobs.values():
        job.update(input_prompt=None, status="completed")
    expect(page.get_by_role("button", name="Retry Import")).to_be_visible(timeout=15_000)
    expect(page.get_by_role("alert")).to_contain_text("Radarr answered with an error")
    expect(page.locator(".detail-pills")).to_contain_text("On disk")
    server.sonarr.radarr_import_error = ""
    with page.expect_request("**/download") as retried:
        page.get_by_role("button", name="Retry Import").click()
    assert retried.value.post_data_json == {"retry": True, "replace": True, "movieFileId": 5}
    expect(page.locator("#live")).to_have_text("The Long Harbor handed to Radarr")
    expect(page.locator(".detail-pills")).to_contain_text("On disk")
    expect(found.get_by_text(UNSEARCHED)).to_be_visible()  # the search was for the file just replaced
    expect(found.get_by_role("button", name="Replace from Apple TV+")).to_be_disabled()
    found.get_by_role("button", name="Check Again").click()
    expect(found.get_by_role("button", name="Replace from Apple TV+")).to_be_enabled()
    assert on_disk["movieFile"]["id"] == 6
    assert [i["path"] for i in server.sonarr.radarr_manual_imports] == [
        f"/radarr-dl/radarr-{FILM['tmdbId']}/The Long Harbor (2021)/film.mkv"
    ]


def test_cached_movie_detail_revalidates_external_preference_changes(downstream, tmp_path, page: Page):
    server = downstream({**with_radarr(tmp_path), "quality_ladders": [LADDER]})
    server.sonarr.radarr = [FILM, ON_DISK]
    server.log_in(page)
    page.goto(f"{server.url}/#/movies")
    expect(page.locator('.lib-tile[data-item-key="700001"] .lib-open')).to_be_visible()
    page.request.put(
        f"{server.url}/api/movies/{FILM['tmdbId']}",
        headers={"X-DownStream": "1"},
        data={"ladder": "1080p"},
    )
    page.locator('.lib-tile[data-item-key="700001"] .lib-open').click()
    expect(page.get_by_label("Quality")).to_have_value("1080p")


def test_monitoring_is_persisted_per_title_and_an_episode_is_independent(downstream, tmp_path, screen):
    server = downstream(with_radarr(tmp_path))
    server.sonarr.radarr = [dict(FILM), dict(NOWHERE)]
    server.log_in(screen)
    for path in ("movies/700001", "series/900001", "series/900001/episodes/1001"):
        screen.goto(f"{server.url}/#/{path}")
        eye = screen.get_by_role("button", name="Monitored", exact=True)
        eye.focus()
        expect(screen.get_by_role("tooltip")).to_have_text("Monitored")
        eye.press("Space")
        off = screen.get_by_role("button", name="Unmonitored", exact=True)
        expect(off).to_have_attribute("aria-pressed", "false")
        screen.reload()
        expect(off).to_be_visible()
    assert not server.sonarr.radarr[0]["monitored"] and server.sonarr.radarr[1]["monitored"]
    assert server.sonarr.series_edits == [{"seriesIds": [1], "monitored": False}]
    assert not server.sonarr.series(1)["monitored"]
    assert server.sonarr.monitored == {1001: False}


def test_movie_rechecks_the_reviewed_file_and_keeps_track_choices_local(downstream, tmp_path, screen):
    server = downstream(with_radarr(tmp_path))
    movie = {**FILM, "hasFile": True, "movieFile": {"id": 5}}
    server.sonarr.radarr = [movie]
    server.log_in(screen)
    movie_page(server, screen, movie)
    found = search_services(screen)
    replace = found.get_by_role("button", name="Replace from Disney+")
    replace.click()
    tracks = screen.get_by_role("dialog", name="Choose tracks")
    tracks.get_by_label("Subtitles").select_option("off")
    tracks.get_by_role("button", name="Review", exact=True).click()
    review = screen.get_by_role("dialog", name="Replace preview")
    expect(review).to_contain_text("Subtitles · Off")
    assert not started(server)
    server.sonarr.radarr[0]["movieFile"] = {"id": 11, "mediaInfo": {"width": 1280, "height": 720}}
    with screen.expect_response("**/download") as response:
        review.get_by_role("button", name="Queue replace").click()
    assert response.value.status == 409
    assert response.value.request.post_data_json["tracks"] == {"subtitles": "off"}
    expect(found.get_by_role("alert")).to_contain_text("changed the file")
    expect(screen.locator(".detail-pills")).to_contain_text("720p")
    assert not started(server)
    found.get_by_role("button", name="Review again").click()
    replace.click()
    expect(tracks.get_by_label("Subtitles")).to_have_value("")
    tracks.get_by_role("button", name="Review", exact=True).click()
    expect(review).to_contain_text("720p")


def test_failed_monitor_change_keeps_the_eye_and_a_conflict_refreshes_radarr(downstream, tmp_path, screen):
    server = downstream(with_radarr(tmp_path))
    server.sonarr.radarr = [dict(FILM)]
    server.log_in(screen)
    movie_page(server, screen)
    eye = screen.get_by_role("button", name="Monitored", exact=True)
    screen.route(
        "**/monitored",
        lambda route: route.fulfill(status=502, content_type="text/plain", body="Radarr offline"),
        times=1,
    )
    eye.click()
    expect(screen.get_by_role("alert")).to_contain_text("Radarr offline")
    expect(eye).to_have_attribute("aria-pressed", "true")
    server.sonarr.radarr[0]["monitored"] = False
    with screen.expect_response("**/monitored") as response:
        eye.click()
    assert response.value.status == 409
    expect(screen.get_by_role("button", name="Unmonitored", exact=True)).to_be_visible()
    assert not server.sonarr.radarr[0]["monitored"]


def test_movie_quick_picker_replaces_the_file_shown_on_the_shelf(downstream, tmp_path, screen):
    server = downstream(with_radarr(tmp_path))
    server.sonarr.radarr = [{**FILM, "hasFile": True, "movieFile": {"id": 57}}]
    server.log_in(screen)
    screen.goto(server.url)
    open_movies(screen)
    screen.get_by_role("button", name="Choose download options for The Long Harbor").click()
    picker = screen.get_by_role("dialog", name="The Long Harbor")
    picker.get_by_role("button", name="Check availability").click()
    with screen.expect_response("**/api/movies/700001/download") as queued:
        picker.locator(".lib-offer").filter(has_text="Disney+").get_by_role("button", name="Replace").click()
    assert queued.value.request.post_data_json == {
        "service": "DSNP",
        "title": FILM_PAGES["DSNP"],
        "replace": True,
        "movieFileId": 57,
    }
    assert queued.value.ok


def on_disk(downstream, tmp_path, page: Page, mode: str, file: dict | None):
    """The Long Harbor with this file or none, judged by the 1080p quality ladder or by none."""
    config = {**with_radarr(tmp_path), "quality_ladders": [LADDER]}
    config["settings"]["movie_quality_ladder"] = {"legacy": LADDER["name"], "off": "off"}[mode]
    server = downstream(config)
    server.sonarr.radarr = [{**FILM, **({"hasFile": True, "movieFile": file} if file else {})}]
    server.log_in(page)
    return server


def radarr_takes(server, page: Page, file: dict, *, synced: bool = True) -> None:
    """Radarr has another file from now on. synced: DownStream's own library copy has it too."""
    server.sonarr.radarr[0].update(hasFile=True, movieFile=file)
    if synced:
        listed = page.request.get(f"{server.url}/api/movies?refresh=1").json()
        assert listed["movies"][0]["movieFileId"] == file["id"]


def replace_directly(server, page: Page, file_id: int) -> int:
    """A replacement asked for without the page's own checks."""
    return page.request.post(
        f"{server.url}/api/movies/{FILM['tmdbId']}/download",
        headers={"X-DownStream": "1"},
        data={"service": "DSNP", "title": FILM_PAGES["DSNP"], "replace": True, "movieFileId": file_id},
    ).status


@pytest.mark.parametrize("mode", ["legacy", "off"])
def test_a_changed_file_is_replaced_only_after_a_new_search(downstream, tmp_path, screen, mode):
    server = on_disk(downstream, tmp_path, screen, mode, {"id": 5})
    movie_page(server, screen)
    found = search_services(screen)
    replace = found.get_by_role("button", name="Replace from Disney+")
    expect(replace).to_be_enabled()
    radarr_takes(server, screen, {"id": 6}, synced=False)
    with screen.expect_response("**/api/movies?refresh=1"), screen.expect_response("**/download") as refused:
        confirm_download(screen, replace)
    assert refused.value.status == 409
    expect(found.get_by_role("alert")).to_have_text(
        "Radarr changed the file on disk. Search again before replacing it."
    )
    expect(replace).to_be_disabled()  # the second click
    assert replace_directly(server, screen, 6) == 409 and not started(server)

    screen.reload()
    expect(found.get_by_text(UNSEARCHED)).to_be_visible()
    expect(replace).to_be_disabled()
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    assert replace_directly(server, screen, 6) == 409 and not started(server)

    found.get_by_role("button", name="Check Again").click()
    expect(replace).to_be_enabled()
    expect(found.get_by_text(UNSEARCHED)).to_have_count(0)
    with screen.expect_response("**/download") as queued:
        confirm_download(screen, replace)
    assert queued.value.ok and queued.value.request.post_data_json["movieFileId"] == 6
    wait_until(lambda: started(server) == ["DSNP"])


@pytest.mark.parametrize("mode", ["legacy", "off"])
def test_a_file_that_arrived_after_the_search_needs_a_new_one(downstream, tmp_path, page: Page, mode):
    server = on_disk(downstream, tmp_path, page, mode, None)
    movie_page(server, page)
    found = search_services(page)
    expect(found.get_by_role("button", name="Download from Disney+")).to_be_enabled()
    expect(found.get_by_text(UNSEARCHED)).to_have_count(0)
    radarr_takes(server, page, {"id": 6})
    page.reload()
    replace = found.get_by_role("button", name="Replace from Disney+")
    expect(replace).to_be_disabled()
    expect(found.get_by_text(UNSEARCHED)).to_be_visible()
    assert replace_directly(server, page, 6) == 409 and not started(server)
    found.get_by_role("button", name="Check Again").click()
    expect(replace).to_be_enabled()
    confirm_download(page, replace)
    wait_until(lambda: started(server) == ["DSNP"])


def test_a_new_search_shows_the_file_it_was_made_for(downstream, tmp_path, page: Page):
    """Radarr changed the file since DownStream last read the library: the search sees the new one first."""
    server = on_disk(downstream, tmp_path, page, "off", {"id": 5, "mediaInfo": {"width": 1920, "height": 1080}})
    movie_page(server, page)
    found = search_services(page)
    replace = found.get_by_role("button", name="Replace from Disney+")
    expect(replace).to_be_enabled()
    radarr_takes(server, page, {"id": 6, "mediaInfo": {"width": 1280, "height": 720}}, synced=False)
    found.get_by_role("button", name="Check Again").click()
    expect(page.locator(".detail-pills")).to_contain_text("720p")
    expect(replace).to_be_enabled()
    with page.expect_response("**/download") as queued:
        confirm_download(page, replace)
    assert queued.value.ok and queued.value.request.post_data_json["movieFileId"] == 6
    wait_until(lambda: started(server) == ["DSNP"])


@pytest.mark.parametrize("mode", ["legacy", "off"])
def test_a_tab_left_on_the_old_file_queues_nothing_after_another_searches(downstream, tmp_path, page: Page, mode):
    server = on_disk(downstream, tmp_path, page, mode, {"id": 5})
    movie_page(server, page)
    old = search_services(page).get_by_role("button", name="Replace from Disney+")
    expect(old).to_be_enabled()
    radarr_takes(server, page, {"id": 6})
    other = page.context.new_page()
    movie_page(server, other)
    found = other.get_by_role("region", name="Available On")
    new = found.get_by_role("button", name="Replace from Disney+")
    expect(new).to_be_disabled()
    with page.expect_response("**/download") as refused:
        confirm_download(page, old)
    assert refused.value.status == 409
    found.get_by_role("button", name="Check Again").click()
    expect(new).to_be_enabled()
    assert replace_directly(server, page, 5) == 409 and not started(server)
    confirm_download(other, new)
    wait_until(lambda: started(server) == ["DSNP"])


@pytest.mark.parametrize("mode", ["legacy", "off"])
def test_the_quick_picker_replaces_a_changed_file_only_after_a_new_search(downstream, tmp_path, screen, mode):
    server = on_disk(downstream, tmp_path, screen, mode, {"id": 5})
    movie_page(server, screen)
    search_services(screen)
    picker = screen.get_by_role("dialog", name="The Long Harbor")
    replace = picker.locator(".lib-offer").filter(has_text="Disney+").get_by_role("button", name="Replace")

    def open_picker():
        screen.goto(f"{server.url}/#/movies")
        screen.reload()
        screen.get_by_role("button", name="Choose download options for The Long Harbor").click()

    open_picker()
    expect(replace).to_be_enabled()
    expect(picker.get_by_text(UNSEARCHED)).to_have_count(0)
    radarr_takes(server, screen, {"id": 6}, synced=False)
    for _ in range(2):  # a second click asks no more than the first
        with screen.expect_response("**/download") as refused:
            replace.click()
        assert refused.value.status == 409 and refused.value.request.post_data_json["movieFileId"] == 5
        expect(picker.get_by_role("alert")).to_have_text(
            "Radarr changed the file on disk. Search again before replacing it."
        )

    radarr_takes(server, screen, {"id": 6})
    open_picker()
    expect(picker.get_by_text(UNSEARCHED)).to_be_visible()
    expect(replace).to_be_disabled()
    assert not started(server)

    radarr_takes(server, screen, {"id": 7}, synced=False)
    picker.get_by_role("button", name="Check availability").click()
    expect(replace).to_be_enabled()
    expect(picker.get_by_text(UNSEARCHED)).to_have_count(0)
    with screen.expect_response("**/download") as queued:
        replace.click()
    assert queued.value.ok and queued.value.request.post_data_json["movieFileId"] == 7
    wait_until(lambda: started(server) == ["DSNP"])


@pytest.mark.parametrize("mode", ["legacy", "off"])
def test_a_batch_leaves_out_a_movie_whose_file_changed_since_its_search(downstream, tmp_path, page: Page, mode):
    server = on_disk(downstream, tmp_path, page, mode, {"id": 5})
    movie_page(server, page)
    search_services(page)
    review = page.get_by_role("dialog", name=re.compile("^Review downloads"))

    def open_review():
        """The selection is kept across a reload."""
        page.goto(f"{server.url}/#/movies")
        page.reload()
        page.get_by_role("button", name="Review downloads").click()

    page.goto(f"{server.url}/#/movies")
    page.get_by_role("button", name="Select", exact=True).click()
    page.get_by_role("button", name="Select The Long Harbor").click()
    open_review()
    radarr_takes(server, page, {"id": 6}, synced=False)
    with page.expect_response("**/download") as refused:
        review.get_by_role("button", name="Queue 1 title").click()
    assert refused.value.status == 409 and refused.value.request.post_data_json["movieFileId"] == 5
    expect(review.get_by_role("alert")).to_contain_text("Search again before replacing it.")

    radarr_takes(server, page, {"id": 6})
    open_review()
    expect(review).to_contain_text("On Disk → Check availability for this file first")
    expect(review.get_by_role("button", name="Queue 1 title")).to_have_count(0)
    assert not started(server)

    movie_page(server, page)
    page.get_by_role("button", name="Check Again").click()
    expect(page.get_by_role("button", name="Replace from Disney+")).to_be_enabled()
    open_review()
    with page.expect_response("**/download") as queued:
        review.get_by_role("button", name="Queue 1 title").click()
    assert queued.value.ok and queued.value.request.post_data_json["movieFileId"] == 6
    wait_until(lambda: len(started(server)) == 1)

"""Where to Watch on a series' Set-Up (#489): what TMDB's page lists of the services installed, Use, the region.

TMDB is the harness's FakeTMDB: no test reaches it. The Long Field (TMDB 990002) is not managed, so it opens on Set-Up.
"""

import re

from playwright.sync_api import Page, Route, expect

from beta_harness import SERIES, assert_accessible, configured, on_screen, wait_until

TMDB = 990002  # The Long Field's TMDB id (beta_harness.series)
ADDRESS = SERIES[1][3]  # its page on Apple TV+, which the fake Unshackle lists
FOUND = [
    ("Stream", ADDRESS, "Apple TV Plus"),
    (
        "Stream",
        "https://www.primevideo.com/detail/the-long-field",
        "Disney Plus Amazon Channel",
    ),
]  # Disney+: a brand


def set_up(
    downstream, tmp_path, page: Page, rows=FOUND, held: list[Route] | None = None
):
    """The Long Field's Set-Up, TMDB listing rows; held, the page's lookup waits for the test."""
    server = downstream(configured(tmp_path))
    server.tmdb.rows[TMDB] = rows
    server.unshackle.unsearchable.add(
        "DSNP"
    )  # a Channel's brand its own service can't find: offered to find by hand
    server.log_in(page)
    if held is not None:
        page.route(re.compile(r"/api/suggest/"), lambda route: held.append(route))
    page.goto(f"{server.url}/#/series/900002")
    expect(page.get_by_role("heading", name="Where to Watch")).to_be_visible()
    return server


def region(page: Page):
    return page.get_by_role("region", name="Where to Watch")


def test_where_to_watch_fills_in_set_up_and_saves_nothing_by_itself(
    downstream, tmp_path, screen
):
    server = set_up(downstream, tmp_path, screen)
    where = region(screen)
    expect(where.get_by_text("tv.apple.com · Stream")).to_be_visible()
    expect(where.get_by_text("No link: find the series there")).to_be_visible()
    assert_accessible(screen)

    where.get_by_role("button", name="Use Apple TV+").click()
    expect(
        screen.get_by_role("button", name=re.compile("^Service")).get_by_text(
            "Apple TV+"
        )
    ).to_be_visible()
    expect(screen.get_by_label("Series", exact=True)).to_have_value(ADDRESS)
    expect(screen.get_by_label("Series", exact=True)).to_be_focused()
    assert 900002 not in server.config()["series"]  # picking saves nothing

    screen.get_by_role("button", name="Check").click()
    expect(
        on_screen(screen, re.compile(r"\d+ episodes"))
    ).to_be_visible()  # the probe found it there
    screen.get_by_role("button", name="Manage Series").click()
    managed = lambda: server.config()["series"].get(900002) or {}
    wait_until(
        lambda: (managed().get("service"), managed().get("title")) == ("ATVP", ADDRESS)
    )


def test_a_brand_without_a_link_takes_its_service_and_leaves_the_address_to_paste(
    downstream, tmp_path, screen
):
    set_up(downstream, tmp_path, screen)
    screen.get_by_label("Series", exact=True).fill("something typed")
    region(screen).get_by_role("button", name="Use Disney+").click()
    expect(
        screen.get_by_role("button", name=re.compile("^Service")).get_by_text("Disney+")
    ).to_be_visible()
    expect(screen.get_by_label("Series", exact=True)).to_have_value("")
    expect(screen.get_by_role("button", name="Check")).to_have_count(
        0
    )  # nothing to check until an address is pasted


def test_where_to_watch_loads_then_lists(downstream, tmp_path, screen):
    held: list[Route] = []
    set_up(downstream, tmp_path, screen, held=held)
    expect(region(screen).get_by_role("status")).to_have_text("Loading where to watch")
    assert_accessible(screen)
    wait_until(lambda: held, 5)
    held[0].continue_()
    expect(region(screen).get_by_role("button", name="Use Apple TV+")).to_be_visible()
    expect(region(screen).get_by_role("status")).to_have_count(0)


def test_where_to_watch_says_when_no_service_installed_is_listed(
    downstream, tmp_path, screen
):
    set_up(
        downstream,
        tmp_path,
        screen,
        rows=[("Stream", "https://www.netflix.com/title/1", "Netflix")],
    )  # not installed
    expect(region(screen).get_by_text("No Service in United States")).to_be_visible()
    expect(region(screen).get_by_role("button", name=re.compile("^Use"))).to_have_count(
        0
    )
    assert_accessible(screen)


def test_a_refused_lookup_shows_the_servers_words_and_tries_again(
    downstream, tmp_path, screen
):
    server = downstream(configured(tmp_path))
    server.tmdb.rows[TMDB], server.tmdb.refused[TMDB] = FOUND[:1], 503
    server.log_in(screen)
    with screen.expect_response(re.compile(r"/api/suggest/")) as refused:
        screen.goto(f"{server.url}/#/series/900002")
    assert refused.value.status == 502
    expect(
        region(screen).get_by_text(refused.value.text())
    ).to_be_visible()  # "TMDB answered 503", as the server words it
    expect(screen.locator("#live")).to_have_text(
        refused.value.text()
    )  # said too, as its Loading was
    assert_accessible(screen)
    del server.tmdb.refused[TMDB]
    region(screen).get_by_role("button", name="Try Again").click()
    expect(region(screen).get_by_role("button", name="Use Apple TV+")).to_be_visible()


def test_the_region_lists_every_country_chosen_first_and_looks_again_once_saved(
    downstream, tmp_path, screen
):
    server = set_up(downstream, tmp_path, screen)
    region(screen).get_by_role("button", name="Region: United States").click()
    sheet = screen.get_by_role("dialog", name="Region")
    expect(
        sheet.get_by_role("group", name="Chosen").get_by_role("checkbox")
    ).to_have_count(1)
    assert sheet.get_by_role("group").evaluate_all(
        "gs => gs.map(g => g.getAttribute('aria-labelledby'))"
    ) == ["rg-on", "rg-all"]
    names = (
        sheet.get_by_role("group", name="All Countries")
        .get_by_role("checkbox")
        .evaluate_all("ts => ts.map(t => t.labels[0].textContent)")
    )
    assert len(names) > 200 and len(set(names)) == len(
        names
    )  # each country once: not the UK beside the United Kingdom
    sheet.evaluate(
        "d => Promise.all(d.getAnimations({ subtree: true }).map(a => a.finished))"
    )  # scanned once in
    assert_accessible(screen)
    sheet.get_by_role("checkbox", name="United States").uncheck()
    expect(sheet.get_by_role("button", name="Save")).to_be_disabled()  # none chosen
    sheet.get_by_label("Find a Country").fill("austral")
    expect(
        sheet.get_by_role("group", name="All Countries").get_by_role("checkbox")
    ).to_have_count(1)
    sheet.get_by_role("checkbox", name="Australia").check()
    sheet.get_by_role("button", name="Save").click()
    expect(
        region(screen).get_by_role("button", name="Region: Australia")
    ).to_be_focused()
    wait_until(lambda: server.config()["tmdb_countries"] == ["AU"])
    wait_until(
        lambda: (TMDB, "AU") in server.tmdb.asked
    )  # asked again, for the new country
    expect(region(screen).get_by_role("button", name="Use Apple TV+")).to_be_visible()


def test_a_series_shows_its_network_and_the_lookup_takes_it(downstream, tmp_path, page):
    server = downstream(configured(tmp_path))
    server.log_in(page)

    def networked(route: Route):  # the fake Sonarr names no network
        answer = route.fetch()
        state = answer.json()
        next(s for s in state["series"] if s["tvdbId"] == 900002)["network"] = (
            "Apple TV+"
        )
        route.fulfill(response=answer, json=state)

    page.route(re.compile(r"/api/state$"), networked)
    with page.expect_request(
        re.compile(r"/api/suggest/990002\?network=Apple%20TV%2B$")
    ):
        page.goto(f"{server.url}/#/series/900002")
    expect(region(page).get_by_text("Network")).to_be_visible()
    expect(region(page).get_by_text("Apple TV+")).to_be_visible()


def test_a_saved_retired_code_stays_chosen_as_the_country_it_became(
    downstream, tmp_path, screen
):
    server = downstream(
        {**configured(tmp_path), "tmdb_countries": ["UK"]}
    )  # the server takes any two capitals
    server.tmdb.rows[TMDB] = FOUND
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900002")
    region(screen).get_by_role("button", name="Region: United Kingdom").click()
    sheet = screen.get_by_role("dialog", name="Region")
    expect(
        sheet.get_by_role("group", name="Chosen").get_by_role(
            "checkbox", name="United Kingdom"
        )
    ).to_be_checked()
    sheet.get_by_role("checkbox", name="Australia").check()
    sheet.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["tmdb_countries"] == ["GB", "AU"])


def answered(links: list[dict]):
    """GET /api/suggest answered with these links, as the server shapes them: for what the fake TMDB page cannot list."""
    return lambda route: route.fulfill(
        json={"links": links, "brands": [], "checked": "2026-12-06T00:00:00+00:00"}
    )


def test_an_episode_link_takes_its_service_and_leaves_the_series_address_to_paste(
    downstream, tmp_path, screen
):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.route(
        re.compile(r"/api/suggest/"),
        answered(
            [
                {
                    "service": "ATVP",
                    "url": "https://tv.apple.com/episode/1",
                    "site": "tv.apple.com",
                    "section": "stream",
                    "needs_series_url": True,
                }
            ]
        ),
    )
    screen.goto(f"{server.url}/#/series/900002")
    region(screen).get_by_role("button", name="Use Apple TV+").click()
    expect(
        screen.get_by_role("button", name=re.compile("^Service")).get_by_text(
            "Apple TV+"
        )
    ).to_be_visible()
    expect(screen.get_by_label("Series", exact=True)).to_have_value("")


def test_a_service_listing_several_titles_names_each(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    titles = [
        ("The Long Field", ADDRESS),
        ("The Long Field: Specials", "https://tv.apple.com/show/specials"),
    ]
    screen.route(
        re.compile(r"/api/suggest/"),
        answered(
            [
                {
                    "service": "ATVP",
                    "url": url,
                    "site": "tv.apple.com",
                    "section": "stream",
                    "name": name,
                }
                for name, url in titles
            ]
        ),
    )
    screen.goto(f"{server.url}/#/series/900002")
    expect(
        region(screen).get_by_text("The Long Field: Specials · tv.apple.com · Stream")
    ).to_be_visible()
    region(screen).get_by_role(
        "button", name="Use Apple TV+: The Long Field: Specials"
    ).click()
    expect(screen.get_by_label("Series", exact=True)).to_have_value(titles[1][1])


def test_enter_in_the_country_search_finds_and_saves_nothing(
    downstream, tmp_path, screen
):
    server = set_up(downstream, tmp_path, screen)
    region(screen).get_by_role("button", name="Region: United States").click()
    sheet = screen.get_by_role("dialog", name="Region")
    sheet.get_by_label("Find a Country").fill("austral")
    sheet.get_by_label("Find a Country").press("Enter")
    expect(
        sheet.get_by_role("checkbox", name="Australia")
    ).to_be_visible()  # the sheet stays open on what was found
    assert server.config().get("tmdb_countries") is None

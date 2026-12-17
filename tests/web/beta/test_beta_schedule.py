"""The Schedule (#460), each at 390px and 1280px: its core path against the fakes, and the states the fakes do not reach
(a Sonarr that can't be reached, a refused hide, a week with nothing or with only one episode) with some answers replaced."""

import re
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import Page, expect

from beta_harness import (
    FILM,
    NOW,
    airing,
    airing_this_week,
    assert_accessible,
    configured,
    on_screen,
    wait_until,
    with_radarr,
)

DOWN = "Can't reach Sonarr. Check its address in Settings › Sonarr and that Sonarr is running, then try again. (Connection refused)"


def schedule(downstream, tmp_path, page: Page, series: dict | None = None, more=()):
    config = configured(tmp_path)
    config["series"][900001].update(series or {})
    server = downstream(config)
    airing_this_week(server.sonarr)
    for row in more:
        airing(server.sonarr, *row)
    server.log_in(page)
    page.goto(f"{server.url}/#/schedule")
    return server


def refuse(page: Page, path: str, words: str, status: int = 502) -> None:
    page.route(
        re.compile(rf"/api/{path}(\?.*)?$"),
        lambda route: route.fulfill(status=status, body=words, content_type="text/plain"),
    )


def change(page: Page, path: str, edit) -> None:
    """The server's answer to GET /api/<path>, edited on its way to the page."""

    def answer(route):
        response = route.fetch()
        route.fulfill(response=response, json=edit(response.json()))

    page.route(re.compile(rf"/api/{path}(\?.*)?$"), answer)


def day(page: Page, name: str):
    return page.get_by_role("region", name=re.compile(rf"^{name}\b"))


def test_schedule_core_path(downstream, tmp_path, screen):
    server = schedule(downstream, tmp_path, screen)
    # Defaults to Day view with 7-day horizontal date strip and daily counts
    expect(screen.get_by_role("button", name="Day", exact=True)).to_have_attribute("aria-pressed", "true")
    expect(screen.locator("[data-day]")).to_have_count(7)
    expect(screen.locator("footer.sched-meta")).to_be_visible()

    # Expandable issue summary + Next sync button opening the Bell
    issues_toggle = screen.locator(".sched-issues-toggle")
    expect(issues_toggle).to_contain_text("1 late episode")
    issues_toggle.click()
    expect(issues_toggle).to_have_attribute("aria-expanded", "true")
    expect(screen.locator(".sched-issues")).to_contain_text("Harbor Lights · S01E04")
    expect(screen.locator(".sched-issues")).to_contain_text("Late since")
    expect(screen.locator(".sched-issues").get_by_role("link", name="Run log")).to_be_visible()
    expect(screen.locator(".sched-issues").get_by_role("button", name="Download Harbor Lights S01E04")).to_be_visible()

    # Switching Day -> Week preserves issue expansion and shows all releases for the week
    screen.get_by_role("button", name="Week", exact=True).click()
    expect(screen.get_by_role("button", name="Week", exact=True)).to_have_attribute("aria-pressed", "true")
    expect(issues_toggle).to_have_attribute("aria-expanded", "true")
    expect(screen.get_by_role("link", name=re.compile(r"Harbor Lights S01E06 · Episode 6 Managed"))).to_be_visible()
    expect(
        screen.get_by_role("link", name=re.compile(r"The Long Field S01E06 · Episode 6 Available to manage"))
    ).to_be_visible()
    expect(
        screen.get_by_role("link", name=re.compile(r"Harbor Lights S01E07 · Episode 7 Managed Season finale"))
    ).to_be_visible()
    assert_accessible(screen)

    # Next sync button opens Notification Bell on Sync and app updates
    screen.locator(".sched-next-btn").click()
    bell = screen.locator("dialog.bell-panel[open]")
    expect(bell.get_by_role("heading", name="Sync and app updates")).to_be_visible()
    bell.get_by_role("button", name="Close").click()
    expect(bell).to_have_count(0)

    # Week navigation: Next week, Previous week, Today
    initial_span = screen.locator("[data-span]").inner_text()
    screen.get_by_role("button", name="Next week").click()
    expect(screen.locator("[data-span]")).not_to_have_text(initial_span)
    screen.get_by_role("button", name="Today", exact=True).click()
    expect(screen.locator("[data-span]")).to_have_text(initial_span)
    expect(screen.get_by_role("link", name=re.compile(r"Harbor Lights S01E06"))).to_be_visible()

    # Hidden series sheet
    screen.get_by_role("button", name=re.compile(r"^Hidden series")).click()
    shown = screen.get_by_role("dialog", name="Shown in Schedule")
    shown.get_by_role("switch", name="The Long Field").click()
    wait_until(lambda: server.config().get("hidden_series") == [900002])  # saved at once
    shown.get_by_role("button", name="Done").click()
    expect(screen.get_by_role("link", name=re.compile(r"The Long Field S01E06"))).to_have_count(0)
    expect(screen.get_by_role("button", name="Hidden series · 1")).to_be_focused()
    screen.get_by_role("button", name="Hidden series · 1").click()
    expect(shown.get_by_role("switch", name="The Long Field")).not_to_be_checked()
    shown.get_by_role("switch", name="The Long Field").click()
    wait_until(lambda: server.config().get("hidden_series") == [])
    shown.get_by_role("button", name="Done").click()
    expect(screen.get_by_role("link", name=re.compile(r"The Long Field S01E06"))).to_be_visible()


@pytest.mark.browser_context_args(timezone_id="America/Phoenix")
def test_digital_releases_share_days_with_episodes_and_follow_the_week(downstream, tmp_path, screen):
    screen.clock.set_fixed_time(NOW)
    today = NOW.astimezone(ZoneInfo("America/Phoenix")).date()
    mixed = today + timedelta(days=2)
    later = today + timedelta(days=7)
    server = downstream(with_radarr(tmp_path))
    airing_this_week(server.sonarr)
    server.sonarr.radarr = [
        {**FILM, "digitalRelease": f"{mixed}T00:00:00Z", "monitored": False, "hasFile": True},
        {**FILM, "id": 2, "tmdbId": 700002, "title": "Next Film", "digitalRelease": str(later)},
        {**FILM, "id": 3, "tmdbId": 700003, "title": "Undated", "inCinemas": str(today), "physicalRelease": str(mixed)},
        {**FILM, "id": 4, "tmdbId": 700004, "title": "Another Film", "digitalRelease": str(mixed)},
    ]
    held = []
    screen.route("**/api/movies", lambda route: held.append(route))
    server.log_in(screen)
    screen.goto(f"{server.url}/#/schedule")
    expect(screen.locator("[data-day='0']")).to_be_visible()
    screen.get_by_role("button", name="Week", exact=True).click()
    expect(screen.get_by_role("link", name=re.compile("Harbor Lights S01E06"))).to_be_visible()
    assert len(held) == 1
    episode = screen.get_by_role("link", name=re.compile("The Long Field S01E06"))
    episode.focus()
    held[0].continue_()

    shared = day(screen, mixed.strftime("%A"))
    film = shared.get_by_role("link", name=re.compile(r"The Long Harbor Digital release"))
    expect(film).to_have_attribute("href", "#/movies/700001")
    expect(episode).to_be_focused()
    expect(shared.get_by_role("link", name=re.compile(r"Another Film Digital release"))).to_be_visible()
    expect(shared.get_by_role("link", name=re.compile("The Long Field S01E06"))).to_be_visible()
    expect(screen.get_by_role("link", name=re.compile("Undated|Next Film"))).to_have_count(0)
    assert_accessible(screen)

    # Filter releases preserves Week view and filters cleanly
    filter_select = screen.get_by_label("Filter releases")
    filter_select.select_option("movies")
    expect(film).to_be_visible()
    expect(shared.get_by_role("link", name=re.compile("The Long Field S01E06"))).to_have_count(0)
    filter_select.select_option("all")
    expect(shared.get_by_role("link", name=re.compile("The Long Field S01E06"))).to_be_visible()

    screen.route(re.compile(r"/api/calendar\?"), lambda route: route.fulfill(json=[]), times=1)
    screen.get_by_role("button", name="Next week").click()
    expect(
        day(screen, later.strftime("%A")).get_by_role("link", name=re.compile(r"Next Film Digital release"))
    ).to_be_visible()
    expect(screen.get_by_text("No releases scheduled")).to_have_count(0)
    expect(film).to_have_count(0)
    screen.get_by_role("button", name="Today", exact=True).click()
    expect(film).to_be_visible()
    assert len(held) == 1
    screen.unroute("**/api/movies")
    film.click()
    expect(screen.get_by_role("heading", name="The Long Harbor", level=1)).to_be_visible()


def test_radarr_failure_leaves_the_tv_schedule_available(downstream, tmp_path, page):
    refuse(page, "movies", "Can't reach Radarr")
    with page.expect_response("**/api/movies") as response:
        schedule(downstream, tmp_path, page)
    assert response.value.status == 502
    toggle = page.locator(".sched-issues-toggle")
    expect(toggle).to_contain_text("Movies unavailable")
    expect(toggle).to_contain_text("1 late episode")
    toggle.click()
    alert = page.get_by_role("alert")
    expect(alert).to_contain_text("Movie releases unavailable")
    expect(alert).to_contain_text("Can’t reach Radarr. TV is up to date.")
    page.get_by_role("button", name="Week", exact=True).click()
    expect(page.get_by_role("link", name=re.compile(r"Harbor Lights S01E06"))).to_be_visible()
    # In-place Retry recovers movies without disturbing TV
    page.unroute(re.compile(r"/api/movies(\?.*)?$"))
    page.route(re.compile(r"/api/movies(\?.*)?$"), lambda route: route.fulfill(json={"radarr": True, "movies": []}))
    alert.get_by_role("button", name="Retry").click()
    expect(page.get_by_role("alert")).to_have_count(0)
    expect(toggle).not_to_contain_text("Movies unavailable")


def test_a_late_episode_that_ran_opens_its_log(downstream, tmp_path, screen):
    change(
        screen,
        "schedule",
        lambda body: {**body, "missing": [{**body["missing"][0], "run": "run-1"}]},
    )
    schedule(downstream, tmp_path, screen)
    screen.locator(".sched-issues-toggle").click()
    expect(screen.locator(".sched-issues").get_by_role("link", name="Run log")).to_have_attribute(
        "href", "#/downloads/log/run-1"
    )


def test_loading_then_a_sonarr_that_cant_be_reached_then_try_again(downstream, tmp_path, screen):
    held = []
    screen.route(re.compile(r"/api/calendar\?"), lambda route: held.append(route))
    schedule(downstream, tmp_path, screen)
    expect(screen.get_by_role("status").filter(has_text="Loading the schedule")).to_be_attached()
    wait_until(lambda: held)
    held[0].fulfill(status=502, body=DOWN, content_type="text/plain")
    expect(screen.get_by_role("heading", name="Can’t Load the Schedule")).to_be_visible()
    expect(on_screen(screen, DOWN)).to_be_visible()  # the server's words, as written
    expect(screen.locator("#live")).to_have_text(DOWN)  # and said: the heading that takes the focus is the screen's own
    expect(screen.get_by_role("button", name="Next week")).to_be_disabled()
    assert_accessible(screen)
    screen.unroute(re.compile(r"/api/calendar\?"))
    screen.get_by_role("button", name="Try Again").click()
    expect(screen.locator("[data-day='0']")).to_be_visible()
    expect(screen.get_by_role("button", name="Next week")).to_be_enabled()


def test_a_week_with_nothing_airing_and_nothing_late(downstream, tmp_path, screen):
    change(screen, "schedule", lambda body: {**body, "missing": []})
    change(screen, "calendar", lambda body: [])
    schedule(downstream, tmp_path, screen)
    expect(screen.locator(".sched-issues-toggle")).to_contain_text("All clear")
    expect(screen.get_by_text("No releases scheduled")).to_be_visible()
    screen.locator(".sched-issues-toggle").click()
    expect(screen.get_by_text("No outages or late episodes.")).to_be_visible()
    screen.get_by_role("button", name="Week", exact=True).click()
    expect(screen.get_by_text("No releases scheduled")).to_be_visible()
    initial_span = screen.locator("[data-span]").inner_text()
    screen.get_by_role("button", name="Next week").click()
    expect(screen.locator("[data-span]")).not_to_have_text(initial_span)
    expect(screen.get_by_text("No releases scheduled")).to_be_visible()
    assert_accessible(screen)


@pytest.mark.parametrize("width", [768, 1024, 1280, 1440])
def test_next_sync_is_beside_the_days_once_both_have_room(downstream, tmp_path, page, width):
    page.set_viewport_size({"width": width, "height": 800})
    schedule(downstream, tmp_path, page)
    toggle = page.locator(".sched-issues-toggle")
    next_btn = page.locator(".sched-next-btn")
    expect(toggle).to_contain_text("1 late episode")
    expect(next_btn).to_be_visible()
    toggle.click()
    expect(page.locator(".sched-issues").get_by_role("button", name="Download Harbor Lights S01E04")).to_be_visible()
    # Summary bar keeps issues toggle and next sync side-by-side without horizontal overflow
    metrics = page.evaluate(
        """() => {
            const toggle = document.querySelector('.sched-issues-toggle')?.getBoundingClientRect();
            const next = document.querySelector('.sched-next-btn')?.getBoundingClientRect();
            const strip = document.querySelector('.sched-strip')?.getBoundingClientRect();
            const scroll = document.querySelector('.scroll');
            return {
                toggle: toggle?.toJSON(),
                next: next?.toJSON(),
                strip: strip?.toJSON(),
                overflow: scroll ? scroll.scrollWidth > scroll.clientWidth : false,
            };
        }"""
    )
    assert not metrics["overflow"]
    assert metrics["next"]["left"] >= metrics["toggle"]["right"] - 1
    assert abs(metrics["next"]["top"] - metrics["toggle"]["top"]) < 20
    assert metrics["strip"]["width"] > 0


def test_up_next_alone_this_week(downstream, tmp_path, screen):
    change(screen, "calendar", lambda body: body[:1])
    schedule(downstream, tmp_path, screen)
    expect(screen.locator("[data-day]")).to_have_count(7)
    counts = [int(screen.locator(f"[data-day='{i}'] small").inner_text()) for i in range(7)]
    assert sum(counts) == 1
    screen.get_by_role("button", name="Week", exact=True).click()
    expect(screen.locator(".sched-block")).to_have_count(1)
    expect(screen.locator(".sched-item")).to_have_count(1)
    assert_accessible(screen)


def test_a_refused_hide_turns_its_switch_back(downstream, tmp_path, screen):
    refuse(screen, "hidden", "config.yaml can't be written", 500)
    server = schedule(downstream, tmp_path, screen)
    expect(screen.locator("[data-day='0']")).to_be_visible()
    screen.get_by_role("button", name=re.compile(r"^Hidden series")).click()
    shown = screen.get_by_role("dialog", name="Shown in Schedule")
    shown.get_by_role("switch", name="The Long Field").click()
    expect(shown.get_by_role("alert")).to_have_text("config.yaml can't be written")
    expect(shown.get_by_role("switch", name="The Long Field")).to_be_checked()
    assert server.config().get("hidden_series", []) == []
    shown.evaluate(
        "d => Promise.all(d.getAnimations({ subtree: true }).map(a => a.finished))"
    )  # faded in: axe reads it opaque
    assert_accessible(screen)


def test_an_episode_out_days_before_it_airs_is_in_the_week_it_comes_out(downstream, tmp_path, screen):
    # airs ten days from now, after the week shown; its service has it four days before, within it
    schedule(
        downstream,
        tmp_path,
        screen,
        {"release_day": -4, "release_time": "06:00"},
        [(1, 8, 10)],
    )
    expect(screen.locator("[data-day='0']")).to_be_visible()
    screen.get_by_role("button", name="Week", exact=True).click()
    screen.get_by_label("Filter releases").select_option("changes")
    expect(on_screen(screen, "S01E08 · Episode 8")).to_be_visible()
    expect(screen.locator(".change-tag").first).to_contain_text("Moved from")


def test_an_episode_waiting_to_import_is_not_up_next(downstream, tmp_path, screen):
    change(
        screen,
        "calendar",
        lambda body: [{**e, "waitingImport": e["sxxeyy"] == "S01E06"} for e in body],
    )
    schedule(downstream, tmp_path, screen)
    expect(screen.locator("[data-day='0']")).to_be_visible()
    screen.get_by_role("button", name="Week", exact=True).click()
    expect(
        screen.get_by_role(
            "link",
            name=re.compile(r"Harbor Lights S01E06 · Episode 6 Ready to Import"),
        )
    ).to_be_visible()
    expect(
        screen.get_by_role(
            "link",
            name=re.compile(r"Harbor Lights S01E07 · Episode 7 Managed"),
        )
    ).to_be_visible()


def test_a_hide_refused_after_later_ones_were_asked_leaves_the_switch_as_saved(downstream, tmp_path, screen):
    first, answers = [], []
    screen.route(
        re.compile(r"/api/hidden$"),
        lambda route: route.continue_() if first else first.append(route),
    )
    screen.on("response", lambda r: r.url.endswith("/api/hidden") and answers.append(r.status))
    server = schedule(downstream, tmp_path, screen)
    expect(screen.locator("[data-day='0']")).to_be_visible()
    screen.get_by_role("button", name=re.compile(r"^Hidden series")).click()
    switch = screen.get_by_role("dialog", name="Shown in Schedule").get_by_role("switch", name="The Long Field")
    for _ in range(3):  # hidden, shown, hidden
        switch.click()
    screen.wait_for_timeout(300)  # saves sent at once would both be answered by now
    first[0].fulfill(status=500, body="config.yaml can't be written", content_type="text/plain")
    for _ in range(150):  # the page's own waits: the later saves pass through this test's route
        if len(answers) == 3:
            break
        screen.wait_for_timeout(20)
    assert answers == [500, 200, 200]  # one at a time, in the order asked
    assert server.config().get("hidden_series") == [900002]
    expect(switch).not_to_be_checked()


def held_saves(page: Page) -> list:
    """Every POST /api/hidden, held until the test lets it through."""
    held = []
    page.route(re.compile(r"/api/hidden$"), lambda route: held.append(route))
    return held


def sent(page: Page, held: list, n: int) -> None:
    for _ in range(150):
        if len(held) >= n:
            return
        page.wait_for_timeout(20)
    raise AssertionError(f"{len(held)} of {n} saves sent")


def test_a_click_while_an_earlier_save_answers_still_toggles_the_switch(downstream, tmp_path, screen):
    held = held_saves(screen)
    server = schedule(downstream, tmp_path, screen)
    expect(screen.locator("[data-day='0']")).to_be_visible()
    screen.get_by_role("button", name=re.compile(r"^Hidden series")).click()
    switch = screen.get_by_role("dialog", name="Shown in Schedule").get_by_role("switch", name="The Long Field")
    switch.click()  # hidden
    switch.click()  # shown, waiting behind the first save
    sent(screen, held, 1)
    held[0].continue_()
    sent(screen, held, 2)
    expect(switch).to_be_checked()  # as last asked, not as the first save left it
    switch.click()  # hidden
    held[1].continue_()
    sent(screen, held, 3)
    held[2].continue_()
    wait_until(lambda: server.config().get("hidden_series") == [900002])
    expect(switch).not_to_be_checked()


def test_a_save_answered_after_the_sheet_is_opened_again_shows_in_it(downstream, tmp_path, screen):
    held = held_saves(screen)
    server = schedule(downstream, tmp_path, screen)
    expect(screen.locator("[data-day='0']")).to_be_visible()
    hidden = screen.get_by_role("button", name=re.compile(r"^Hidden series"))
    hidden.click()
    shown = screen.get_by_role("dialog", name="Shown in Schedule")
    shown.get_by_role("switch", name="The Long Field").click()
    sent(screen, held, 1)
    shown.get_by_role("button", name="Done").click()
    hidden.click()
    held[0].continue_()
    wait_until(lambda: server.config().get("hidden_series") == [900002])
    expect(shown.get_by_role("switch", name="The Long Field")).not_to_be_checked()
    shown.get_by_role("switch", name="Harbor Lights").click()
    sent(screen, held, 2)
    held[1].fulfill(status=500, body="config.yaml can't be written", content_type="text/plain")
    expect(shown.get_by_role("alert")).to_have_text("config.yaml can't be written")

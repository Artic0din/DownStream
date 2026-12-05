"""The beta navigation (#488): the tab bar's five, the sidebar's groups, the current place for every route, the counts
and badges, and a phone's ways to the places inside Downloads, Services and Settings. Each runs at 390px and 1280px.

A place whose screen is not built yet opens the shell's own Can't Load state: the tests that follow it expect that.
"""
import re

from playwright.sync_api import Page, expect

import unshacklarr.sync
from beta_harness import ask_audio, assert_accessible, configured, rich

FIVE = ["Series", "Schedule", "Downloads", "Services", "Settings"]
UNDER = {"Downloads": ["Catch-Up", "Upgrades", "Stats"], "Services": ["Devices"]}  # the sidebar's only
# a route, the place the sidebar marks for it and the one the tab bar marks (not Catch-Up: on a phone its selection bar stands in for the tab bar)
PLACES = [("#/series", "Series", "Series"), ("#/series/900001/episodes", "Series", "Series"), ("#/schedule", "Schedule", "Schedule"),
          ("#/downloads/stats", "Stats", "Downloads"), ("#/downloads/languages", "Downloads", "Downloads"),
          ("#/services/devices", "Devices", "Services"), ("#/settings/quality/new", "Settings", "Settings"),
          ("#/settings/unshackle/yaml", "Settings", "Settings")]


def wide(page: Page) -> bool:
    return page.viewport_size["width"] >= 800


def nav(page: Page):
    """The navigation shown: the sidebar when wide, else the tab bar."""
    return page.get_by_role("navigation", name="DownStream")


def place(page: Page, name: str):
    return nav(page).get_by_role("link", name=re.compile(rf"^{name}\b"))  # a count or a badge may follow


def go(page: Page, hash: str) -> None:
    page.evaluate("hash => { location.hash = hash; }", hash)


def test_the_navigation_lists_every_place_and_marks_where_you_are(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series")
    under = [name for names in UNDER.values() for name in names] if wide(screen) else []
    expect(nav(screen).get_by_role("link")).to_have_count(len(FIVE) + len(under))
    for name in FIVE + under:
        expect(place(screen, name)).to_be_visible()
    for group, names in UNDER.items():
        expect(nav(screen).get_by_role("group", name=group).get_by_role("link")).to_have_count(len(names) if wide(screen) else 0)
    for hash, side, tab in PLACES:
        go(screen, hash)
        expect(nav(screen).locator('[aria-current="page"]')).to_have_accessible_name(re.compile(rf"^{side if wide(screen) else tab}\b"))
        expect(nav(screen).locator("[aria-current]")).to_have_count(1)
        expect(screen).to_have_title(re.compile(r" – DownStream$"))
    go(screen, "#/downloads/upgrades")
    expect(screen.get_by_role("heading", name="Can’t Load Upgrades")).to_be_visible()  # until its build lands
    assert_accessible(screen)


def test_the_navigation_counts_what_waits_on_you(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    answer = ask_audio()

    # Apple TV+, which Harbor Lights downloads from, waits on a sign-in. Answered here, not fetched: a call after the
    # test's server stopped would fail inside Playwright's route
    state = screen.request.get(f"{server.url}/api/state").json()
    state["authentication"]["ATVP"] = {**state["authentication"].get("ATVP", {}), "needs_user_action": True}
    screen.route(re.compile(r"/api/state$"), lambda route: route.fulfill(json=state))
    screen.goto(f"{server.url}/#/downloads")  # a screen with links of its own beside the navigation's
    expect(place(screen, "Downloads")).to_have_accessible_name("Downloads, 1 needs you")  # the audio question
    expect(place(screen, "Downloads").get_by_text("1", exact=True)).to_be_visible()
    expect(place(screen, "Services")).to_have_accessible_name("Services, 1 needs you")
    expect(place(screen, "Series")).to_have_accessible_name("Series, 2" if wide(screen) else "Series")  # a count: the sidebar's only
    assert_accessible(screen)

    unshacklarr.sync.close_question(answer)  # answered: gone from the next view on
    place(screen, "Settings").click()
    expect(place(screen, "Downloads")).to_have_accessible_name("Downloads")
    expect(place(screen, "Downloads").locator(".dot")).to_have_count(0)
    screen.route(re.compile(r"/api/busy$"), lambda route: route.fulfill(json={
        "running": 1, "queued": 2, "approvals": [], "authentication": [], "authentication_setups": [], "audio_questions": 0}))
    place(screen, "Series").click()
    expect(place(screen, "Downloads")).to_have_accessible_name("Downloads, 3" if wide(screen) else "Downloads")  # running and queued


def test_a_phone_reaches_the_places_inside_each_section(downstream, tmp_path, screen):
    server = downstream(rich(tmp_path))
    server.log_in(screen)
    ask_audio()
    screen.goto(f"{server.url}/#/downloads")
    rows = screen.get_by_role("navigation", name="More downloads")
    if wide(screen):  # the sidebar lists them
        expect(screen.get_by_role("heading", name="Downloads", exact=True)).to_be_visible()
        expect(rows).to_be_hidden()
    else:
        for name, href in [("Catch-Up", "catchup"), ("Upgrades", "upgrades"), ("Languages, 1 needs you", "languages"), ("Stats", "stats")]:
            expect(rows.get_by_role("link", name=re.compile(rf"^{name}"))).to_have_attribute("href", f"#/downloads/{href}")
        assert_accessible(screen)
        rows.get_by_role("link", name=re.compile("^Languages")).click()
        expect(screen.get_by_role("heading", name="Can’t Load Languages")).to_be_visible()
        expect(nav(screen).locator('[aria-current="page"]')).to_have_accessible_name("Downloads, 1 needs you")

    place(screen, "Services").click()
    devices = screen.get_by_role("navigation", name="More services").get_by_role("link", name="Devices")
    expect(devices).to_be_hidden() if wide(screen) else expect(devices).to_have_attribute("href", "#/services/devices")

    place(screen, "Settings").click()
    main = screen.get_by_role("main")
    for name, href, shows in [("Tools and Log", "unshackle", ""), ("Quality", "quality", "Off"), ("Audio", "audio", "English, French"),
                              ("Automatic Backups", "backups", "Every 1 Day")]:
        row = main.get_by_role("link", name=re.compile(rf"^{name}\b"))
        expect(row).to_have_attribute("href", f"#/settings/{href}")
        expect(row).to_have_text(re.compile(rf"^\s*{name}\s*{shows}\s*$"))
    assert_accessible(screen)
    main.get_by_role("link", name=re.compile("^Quality")).click()
    expect(screen.get_by_role("heading", name="Can’t Load Quality")).to_be_visible()
    expect(nav(screen).locator('[aria-current="page"]')).to_have_accessible_name("Settings")

"""The beta navigation (#488): the tab bar's five, the sidebar's groups, the current place for every route, the counts
and badges, and a phone's ways to the places inside Downloads, Services and Settings. Each runs at 390px and 1280px.

A place whose screen is not built yet opens the shell's own Can't Load state: the tests that follow it expect that.
"""

import json
import re

import pytest
from playwright.sync_api import Locator, Page, Route, expect

import downstream.web.sync as web_sync
from beta_harness import (
    FILM,
    PASSWORD,
    airing,
    ask_audio,
    assert_accessible,
    configured,
    rich,
    series,
    tab_key,
    with_radarr,
)

FIVE = ["Home", "Library", "Schedule", "Downloads", "Settings"]
FIVE_TITLES = {
    "Home": "Home",
    "Library": "Series",
    "Schedule": "Schedule",
    "Downloads": "Downloads",
    "Settings": "Settings",
}
# a route, the primary nav item marked for it, and the tab title
PLACES = [
    ("#/", "Home", "Home"),
    ("#/series", "Library", "Series"),
    ("#/series/900001/episodes", "Library", "Series"),
    ("#/schedule", "Schedule", "Schedule"),
    ("#/downloads/languages", "Settings", "Languages"),
    ("#/services/devices", "Settings", "Devices"),
    ("#/settings/quality/new", "Settings", "Quality"),
    ("#/settings/downloader", "Settings", "Downloader"),
    ("#/downloads", "Downloads", "Downloads"),
    ("#/downloads/upgrades", "Downloads", "Upgrades"),
    ("#/downloads/stats", "Settings", "Stats"),
    ("#/services", "Settings", "Services"),
    ("#/settings", "Settings", "Settings"),
    ("#/settings/audio", "Settings", "Audio"),
    ("#/settings/backups", "Settings", "Backups"),
    ("#/settings/connections", "Settings", "Connections"),
    ("#/settings/account", "Settings", "Account & Security"),
    ("#/settings/display", "Settings", "Display"),
]


def wide(page: Page) -> bool:
    return page.viewport_size["width"] >= 701


def nav(page: Page):
    """The navigation shown: the sidebar when wide, else the tab bar."""
    return page.get_by_role("navigation", name="DownStream")


def place(page: Page, name: str):
    return nav(page).get_by_role("link", name=re.compile(rf"^{name}\b"))  # a count or a badge may follow


def go(page: Page, hash: str) -> None:
    page.evaluate("hash => { location.hash = hash; }", hash)


def until(page: Page, check) -> None:
    """Waits for check, letting the page's requests and routes go on meanwhile."""
    for _ in range(100):
        if check():
            return
        page.wait_for_timeout(50)
    raise AssertionError("still not true after 5 s")


def test_the_navigation_lists_every_place_and_marks_where_you_are(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series")
    expect(nav(screen).get_by_role("link")).to_have_count(len(FIVE))
    for name in FIVE:
        expect(place(screen, name)).to_be_visible()
    expect(screen.get_by_role("button", name="Search everything")).to_be_visible()
    expect(screen.get_by_role("button", name=re.compile(r"^Notifications\b"))).to_be_visible()
    for hash_path, current_nav, title in PLACES:
        go(screen, hash_path)
        if wide(screen) or hash_path != "#/series/900001/episodes":
            expect(nav(screen).locator('[aria-current="page"]')).to_have_accessible_name(
                re.compile(rf"^{current_nav}\b")
            )
            expect(nav(screen).locator("[aria-current]")).to_have_count(1)
        else:
            expect(screen.get_by_role("toolbar", name="Selection")).to_be_visible()
        expect(screen).to_have_title(f"{title} – DownStream")
    go(screen, "#/services/devices")
    expect(
        screen.get_by_role("heading", name="No Decryption Devices")
    ).to_be_visible()  # built (#462): the harness has none
    screen.locator("main").evaluate("m => Promise.all(m.getAnimations().map(a => a.finished))")
    assert_accessible(screen)


def assert_phone_tabs(page: Page):
    links = nav(page).get_by_role("link")
    problems = links.evaluate_all("""links => {
        const overlaps = (a, b) => a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
        const boxes = links.map(link => link.getBoundingClientRect());
        const backgrounds = links.map(link => getComputedStyle(link).backgroundColor);
        return links.filter((link, i) => {
            const box = boxes[i];
            const children = [...link.children].map(el => ({
                el,
                rect: el.getBoundingClientRect(),
                isBadge: el.classList.contains('dot'),
                isIcon: el.tagName.toLowerCase() === 'svg',
            }));
            return (link.ariaCurrent === 'page' && backgrounds.filter(c => c === backgrounds[i]).length !== 1)
                || Math.min(box.width, box.height) < 44 || box.left < 0 || box.right > innerWidth
                || link.scrollWidth > link.clientWidth || link.scrollHeight > link.clientHeight
                || box.top < 0 || box.bottom > innerHeight || boxes.some(b => b !== box && overlaps(box, b))
                || children.some(p => p.rect.left < box.left || p.rect.right > box.right
                    || p.rect.top < box.top || p.rect.bottom > box.bottom
                    || children.some(q => p !== q && !(p.isBadge && q.isIcon) && !(p.isIcon && q.isBadge)
                        && overlaps(p.rect, q.rect)));
        }).map(link => link.innerText);
    }""")
    assert not problems, (page.viewport_size, problems)


@pytest.mark.browser_context_args(has_touch=True)
@pytest.mark.parametrize("movies", [True, False], ids=["movies", "series"])
@pytest.mark.parametrize("size", [100, 200])
def test_phone_navigation_keeps_each_destination_readable(downstream, tmp_path, page: Page, movies, size):
    # S01E04 aired three days ago and is missing. The hourly sweep would download it, and the fake
    # downloader would ask a second question beside the audio one. The badge stays the one question.
    server = downstream(with_radarr(tmp_path) if movies else configured(tmp_path), sweep=False)
    server.log_in(page)
    ask_audio()
    page.goto(f"{server.url}/#/settings")
    page.evaluate("size => document.documentElement.style.fontSize = size + '%'", size)
    for width in (320, 390, 430, 800):
        page.set_viewport_size({"width": width, "height": 640})
        expect(nav(page).get_by_role("link")).to_have_count(len(FIVE))
        settings = place(page, "Settings")
        expect(settings).to_have_accessible_name("Settings, 1 needs you")
        expect(settings.get_by_text("1", exact=True)).to_be_visible()
        for name in FIVE:
            link = place(page, name)
            link.tap()
            expect(page).to_have_title(f"{FIVE_TITLES[name]} – DownStream")
            expect(link).to_have_attribute("aria-current", "page")
            expect(nav(page).locator("[aria-current]")).to_have_count(1)
            if name == "Library":
                expect(page.get_by_role("button", name="Movies", exact=True)).to_have_count(int(movies))
            if wide(page):
                continue
            assert_phone_tabs(page)
            label = link.get_by_text(name, exact=True)
            expect(label).to_be_visible()
            lines = label.evaluate("""el => {
                const text = new Range();
                text.selectNodeContents(el);
                return text.getClientRects().length;
            }""")
            assert lines == 1, (width, name)
        if not wide(page):
            last = page.get_by_role("main").get_by_role("link", name=re.compile(r"^Statistics\b"))
            last.evaluate("el => el.scrollIntoView({block: 'end'})")
            box = last.bounding_box()
            assert box["y"] + box["height"] <= nav(page).bounding_box()["y"], width


def test_visible_sidebar_links_keep_their_position_independently_of_the_screen(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 240})
    server = downstream(with_radarr(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/settings")
    expect(place(page, "Home")).to_be_visible()
    sidebar, content = nav(page), page.locator(".scroll")
    content.evaluate("el => el.scrollTop = el.scrollHeight")
    main_offset = content.evaluate("el => el.scrollTop")
    assert main_offset > 0
    sidebar.evaluate("el => el.scrollTop = el.scrollHeight")
    offset = sidebar.evaluate("el => el.scrollTop")
    assert offset > 0
    assert content.evaluate("el => el.scrollTop") == main_offset
    content.evaluate("el => el.scrollTop = 0")
    assert sidebar.evaluate("el => el.scrollTop") == offset

    settings = place(page, "Settings")
    expect(settings).to_be_in_viewport(ratio=1)
    settings.click()
    expect(settings).to_have_attribute("aria-current", "page")
    assert sidebar.evaluate("el => el.scrollTop") == offset
    expect(settings).to_be_in_viewport(ratio=1)

    downloads = place(page, "Downloads")
    expect(downloads).to_be_in_viewport(ratio=1)
    downloads.press("Enter")
    expect(downloads).to_have_attribute("aria-current", "page")
    assert sidebar.evaluate("el => el.scrollTop") == offset
    expect(downloads).to_be_in_viewport(ratio=1)


def test_sidebar_reveals_nested_destinations_and_back_at_the_nearest_edge(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 480})
    server = downstream(with_radarr(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/series")
    expect(place(page, "Library")).to_have_attribute("aria-current", "page")
    go(page, "#/services/devices")
    settings = place(page, "Settings")
    expect(settings).to_have_attribute("aria-current", "page")
    expect(settings).to_be_in_viewport(ratio=1)
    page.go_back()
    library = place(page, "Library")
    expect(library).to_have_attribute("aria-current", "page")
    expect(library).to_be_in_viewport(ratio=1)


def test_sidebar_keeps_the_current_place_visible_across_resizes_and_phone_tabs(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 800})
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/inbox")
    bell = page.get_by_role("dialog", name="Notifications")
    expect(bell).to_be_visible()
    bell.get_by_role("button", name="Close", exact=True).click()
    expect(bell).to_be_hidden()
    home = place(page, "Home")
    expect(home).to_have_attribute("aria-current", "page")
    expect(home).to_be_in_viewport(ratio=1)
    assert nav(page).evaluate("el => el.scrollTop") == 0
    page.set_viewport_size({"width": 1280, "height": 480})
    expect(home).to_be_in_viewport(ratio=1)

    page.set_viewport_size({"width": 390, "height": 844})
    expect(nav(page).get_by_role("link")).to_have_count(len(FIVE))
    settings = place(page, "Settings")
    settings.click()
    expect(settings).to_have_attribute("aria-current", "page")
    expect(page.get_by_role("heading", name="Settings", exact=True)).to_be_visible()
    page.set_viewport_size({"width": 1280, "height": 480})
    expect(settings).to_have_attribute("aria-current", "page")
    expect(settings).to_be_in_viewport(ratio=1)


def test_the_navigation_counts_what_waits_on_you(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path), sweep=False)  # the missing S01E04 must not add a second question
    server.log_in(screen)
    answer = ask_audio()

    # Apple TV+, which Harbor Lights downloads from, waits on a sign-in. Answered here, not fetched: a call after the
    # test's server stopped would fail inside Playwright's route
    state = screen.request.get(f"{server.url}/api/state").json()
    state["authentication"]["ATVP"] = {
        **state["authentication"].get("ATVP", {}),
        "needs_user_action": True,
    }
    screen.route(re.compile(r"/api/state$"), lambda route: route.fulfill(json=state))
    screen.goto(f"{server.url}/#/downloads")  # a screen with links of its own beside the navigation's
    expect(place(screen, "Settings")).to_have_accessible_name("Settings, 2 need you")  # 1 service + 1 audio question
    expect(place(screen, "Settings").get_by_text("2", exact=True)).to_be_visible()
    expect(screen.get_by_role("button", name="Notifications, 1 unread")).to_be_visible()
    screen.locator("main").evaluate("m => Promise.all(m.getAnimations().map(a => a.finished))")
    assert_accessible(screen)

    web_sync.close_question(answer)  # answered: audio question clears from Settings while unread inbox note stays
    place(screen, "Settings").click()
    expect(place(screen, "Settings")).to_have_accessible_name("Settings, 1 needs you")
    expect(screen.get_by_role("button", name="Notifications, 1 unread")).to_be_visible()

    screen.get_by_role("main").get_by_role("link", name=re.compile(r"^Services\b")).click()
    expect(screen.get_by_role("heading", name="Services", exact=True)).to_be_visible()
    expect(place(screen, "Settings")).to_have_accessible_name("Settings")
    expect(place(screen, "Settings").locator(".dot")).to_have_count(0)


def test_the_downloads_waiting_on_a_question_or_an_approval_count(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    cards = [
        {
            "id": "r1",
            "prompt": {
                "id": "p1",
                "text": "Enter the code",
                "service": "ATVP",
                "run": "r1",
            },
        },
        {"id": "r2"},
        {"id": "r3"},
    ]
    screen.route(
        re.compile(r"/api/runs/live$"),
        lambda route: route.fulfill(body=f"data: {json.dumps(cards)}\n\n", content_type="text/event-stream"),
    )
    approval = {
        "run": "r2",
        "service": "ATVP",
        "message": "Approve the sign-in on your phone",
    }
    screen.route(
        re.compile(r"/api/counts$"),
        lambda route: route.fulfill(
            json={
                "running": 3,
                "queued": 0,
                "approvals": [approval],
                "audio_questions": 0,
            }
        ),
    )
    screen.goto(f"{server.url}/#/settings")  # a screen that draws no downloads of its own
    expect(place(screen, "Downloads")).to_have_accessible_name(
        "Downloads, 2 need you"
    )  # r1's question, r2's approval; r3 waits on nothing


def test_the_counts_show_on_a_screen_opened_straight(downstream, tmp_path, screen):
    """Opened on a screen that reads no state of its own: the navigation asks for the counts it draws from."""
    server = downstream(configured(tmp_path), sweep=False)  # a swept S01E04 must not add a second question
    server.log_in(screen)
    state = screen.request.get(f"{server.url}/api/state").json()
    state["authentication"]["ATVP"] = {
        **state["authentication"].get("ATVP", {}),
        "needs_user_action": True,
    }
    screen.route(re.compile(r"/api/state$"), lambda route: route.fulfill(json=state))
    screen.goto(f"{server.url}/#/settings")
    expect(screen.get_by_role("heading", name="Settings", exact=True)).to_be_visible()
    expect(place(screen, "Settings")).to_have_accessible_name("Settings, 1 needs you")


def test_a_count_asked_for_while_one_is_out_is_asked_again(downstream, tmp_path, screen):
    """The answer on its way may be older than what asked again: it is not the last word."""
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    seen, counts = (
        [],
        {"running": 0, "queued": 0, "approvals": [], "audio_questions": 2},
    )  # as it is when asked again
    screen.route(
        re.compile(r"/api/counts$"),
        lambda route: seen.append(route) if not seen else route.fulfill(json=counts),
    )
    screen.goto(f"{server.url}/#/series")
    expect(screen.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    place(screen, "Settings").click()  # asks again while the first is out
    expect(screen.get_by_role("heading", name="Settings", exact=True)).to_be_visible()
    screen.wait_for_timeout(300)  # the run stream's first message has asked too
    seen[0].fulfill(json={**counts, "audio_questions": 1})  # as it was when first asked
    expect(place(screen, "Settings")).to_have_accessible_name("Settings, 2 need you")


def test_an_episode_queued_elsewhere_is_counted_at_once(downstream, tmp_path, page: Page):
    """The live stream's mark of the queue changed alone, within 5 s of the last count: counted again all the same."""
    page.set_viewport_size({"width": 1280, "height": 800})
    server = downstream(configured(tmp_path))
    server.log_in(page)
    live, counts = (
        [],
        {"running": 0, "queued": 0, "approvals": [], "audio_questions": 0},
    )
    page.route(re.compile(r"/api/runs/live$"), lambda route: live.append(route))
    page.route(re.compile(r"/api/counts$"), lambda route: route.fulfill(json=counts))
    page.goto(f"{server.url}/#/settings")
    until(page, lambda: live)
    live[0].fulfill(status=200, content_type="text/event-stream", body="retry: 100\n\ndata: []\n\n")  # back 0.1 s on
    until(page, lambda: len(live) > 1)
    counts["queued"] = 1  # queued in another tab
    counts["audio_questions"] = 1
    live[1].fulfill(
        status=200,
        content_type="text/event-stream",
        body="retry: 600000\n\nid: 1\ndata: []\n\n",
    )
    expect(place(page, "Settings")).to_have_accessible_name("Settings, 1 needs you")


def test_a_count_answered_after_signing_out_leaves_the_counts_to_the_next_sign_in(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    held, asked = [], []
    screen.route(
        re.compile(r"/api/counts$"),
        lambda route: held.append(route) if not held else route.continue_(),
    )
    screen.on(
        "request",
        lambda request: asked.append(request.url.split("?")[0].rsplit("/api/", 1)[-1]),
    )
    screen.goto(f"{server.url}/#/series")
    expect(screen.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    place(screen, "Settings").click()  # asks again once the first is answered
    screen.get_by_role("main").get_by_role("link", name=re.compile(r"^Account\b")).click()
    screen.get_by_role("main").get_by_role("button", name="Sign Out", exact=True).click()
    screen.get_by_role("alertdialog", name="Sign out of this browser?").get_by_role(
        "button", name="Sign out", exact=True
    ).click()
    expect(screen.get_by_label("Password")).to_be_visible()
    held[0].fulfill(json={"running": 0, "queued": 0, "approvals": [], "audio_questions": 0})
    screen.get_by_label("Password").fill(PASSWORD)
    screen.get_by_role("button", name="Sign in", exact=True).click()
    expect(screen.get_by_role("heading", name="Account & Security", exact=True)).to_be_visible()
    until(
        screen,
        lambda: "counts" in asked[max(i for i, name in enumerate(asked) if name == "login") :],
    )  # asked anew once signed in


def test_a_screens_fresh_sign_ins_outlast_an_older_state(downstream, tmp_path, screen):
    """Services reads the sign-ins afresh while the state Series asked for is still out: that older answer keeps them."""
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    state = screen.request.get(f"{server.url}/api/state").json()
    stale = {
        **state,
        "series": state["series"][:1],
        "authentication": {
            **state["authentication"],
            "ATVP": {
                **state["authentication"].get("ATVP", {}),
                "needs_user_action": True,
            },
        },
    }
    held, hold = [], []
    screen.route(
        re.compile(r"/api/state$"),
        lambda route: held.append(route) if hold and not held else route.continue_(),
    )
    screen.goto(f"{server.url}/#/series")
    expect(screen.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    expect(screen.locator('[data-item-key="900001"]')).to_be_visible()  # else its answer serves the next visit
    hold.append(True)
    place(screen, "Settings").click()
    place(screen, "Library").click()  # its state, held
    until(screen, lambda: held)
    go(screen, "#/services")
    expect(screen.get_by_role("heading", name="Services", exact=True)).to_be_visible()
    with screen.expect_response("**/api/state"):
        held[0].fulfill(json=stale)
    screen.wait_for_timeout(200)  # the older answer is in
    expect(place(screen, "Settings")).to_have_accessible_name("Settings")


def test_settings_opens_with_no_audio_languages_saved(downstream, tmp_path, screen):
    config = configured(tmp_path)
    config["settings"]["audio_accept"] = False  # as a restored backup can hold it
    server = downstream(config)
    server.log_in(screen)
    screen.goto(f"{server.url}/#/settings/downloads")
    expect(screen.get_by_role("main").get_by_role("link", name=re.compile(r"^Audio\b"))).to_be_visible()


def test_tab_from_the_last_episode_picked_goes_to_download(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900001/episodes")
    screen.get_by_role("checkbox").last.focus()
    screen.keyboard.press("Space")
    screen.keyboard.press(tab_key(screen))
    bar = screen.get_by_role("toolbar", name="Selection")
    get = bar.get_by_role("button", name="Download")
    expect(get).to_be_focused()
    if wide(screen):  # beside the heading, as before it moved after the list
        box, title = get.bounding_box(), screen.get_by_role("heading", name="Episodes", level=1).bounding_box()
        assert title["y"] <= box["y"] + box["height"] / 2 <= title["y"] + title["height"]
    else:  # at the foot of the screen, in the tab bar's place
        box = bar.bounding_box()
        assert box["y"] + box["height"] == screen.viewport_size["height"] - 12


def test_a_phone_reaches_the_places_inside_each_section(downstream, tmp_path, screen):
    server = downstream(rich(tmp_path), sweep=False)  # the missing S01E04 must not add a second question
    server.log_in(screen)
    ask_audio()
    screen.goto(f"{server.url}/#/downloads")
    rows = screen.get_by_role("navigation", name="More downloads")
    expect(screen.get_by_role("heading", name="Downloads", exact=True)).to_be_visible()
    if wide(screen):
        expect(rows).to_be_hidden()
        expect(place(screen, "Settings")).to_have_accessible_name("Settings, 1 needs you")
        screen.locator("main").evaluate("m => Promise.all(m.getAnimations().map(a => a.finished))")
        assert_accessible(screen)
    else:  # the same places in the same order
        expect(rows.get_by_role("link")).to_have_count(4)
        for i, (name, href) in enumerate(
            [
                ("Catch-Up", "catchup"),
                ("Upgrades", "upgrades"),
                ("Languages, 1 needs you", "languages"),
                ("Stats", "stats"),
            ]
        ):
            expect(rows.get_by_role("link").nth(i)).to_have_accessible_name(name)
            expect(rows.get_by_role("link").nth(i)).to_have_attribute("href", f"#/downloads/{href}")
        expect(rows.get_by_role("link", name=re.compile("^Languages")).get_by_text("1", exact=True)).to_be_visible()
        screen.locator("main").evaluate("m => Promise.all(m.getAnimations().map(a => a.finished))")
        assert_accessible(screen)
        rows.get_by_role("link", name="Upgrades").click()
        expect(screen.get_by_role("heading", name="Upgrades", level=1)).to_be_visible()
        expect(nav(screen).locator('[aria-current="page"]')).to_have_accessible_name("Downloads")

    place(screen, "Settings").click()  # alphabetical 15-item Settings hub on phone and desktop
    main = screen.get_by_role("main")
    hub_links = main.locator(".settings > .group > a.cell")
    expect(hub_links).to_have_count(15)
    expect(main.get_by_role("link", name=re.compile(r"^Languages\b")).get_by_text("1", exact=True)).to_be_visible()

    main.get_by_role("link", name=re.compile(r"^Services\b")).click()
    expect(screen.get_by_role("heading", name="Services", exact=True)).to_be_visible()
    devices = screen.get_by_role("navigation", name="More services").get_by_role("link", name="Devices")
    expect(devices).to_be_hidden() if wide(screen) else expect(devices).to_have_attribute("href", "#/services/devices")

    place(screen, "Settings").click()
    for part, name, href, shows in [
        ("Connections", "Tools and Log", "downloader", ""),
        ("Automation", "Notifications", "notifications", ""),
        ("Maintenance", "Automatic Backups", "backups", "Every 1 Day"),
    ]:
        main.get_by_role("link", name=re.compile(rf"^{part}\b")).click()
        row = main.get_by_role("link", name=re.compile(rf"^{name}\b"))
        expect(row).to_have_attribute("href", f"#/settings/{href}")
        expect(row).to_have_text(re.compile(rf"^\s*{name}\s*{shows}\s*$"))
        screen.locator("main").evaluate("m => Promise.all(m.getAnimations().map(a => a.finished))")
        assert_accessible(screen)
        main.get_by_role("link", name="Settings", exact=True).click()
    main.get_by_role("link", name=re.compile(r"^Audio preferences\b")).click()
    expect(screen.get_by_role("heading", name="Audio", level=1)).to_be_visible()
    expect(nav(screen).locator('[aria-current="page"]')).to_have_accessible_name("Settings, 1 needs you")
    place(screen, "Settings").click()
    main.get_by_role("link", name=re.compile(r"^Download Profiles\b")).click()
    expect(screen.get_by_role("heading", name="Download Profiles", level=1)).to_be_visible()
    expect(nav(screen).locator('[aria-current="page"]')).to_have_accessible_name("Settings, 1 needs you")
    expect(screen).to_have_url(re.compile(r"#/settings/profiles$"))


TITLES = {  # a search result: its name, its Library key, its path and its own back link
    "series": ("Harbor Lights", "900001", "/series", "TV Shows"),
    "movie": ("The Long Harbor", "700001", "/movies", "Back to Movies"),
}


def harbor(downstream, tmp_path, page: Page, monkeypatch) -> list[Route]:
    """Signed in at Home, with more titles named Harbor than the search dialog shows at once and more episodes of Harbor
    Lights than its page does. Each request for those episodes is held until episodes_arrive()."""
    server = downstream(with_radarr(tmp_path), sweep=False)
    show = server.web.series_entry(series(1))
    more = range(50, 70)
    shows = [show, *(dict(show, id=i, tvdbId=900000 + i, title=f"Harbor {i}") for i in more)]
    monkeypatch.setattr(server.web, "sonarr_series", lambda: shows)
    server.sonarr.radarr = [FILM, *(dict(FILM, id=i, tmdbId=700000 + i, title=f"Harbor {i}") for i in more)]
    for n in range(6, 30):
        airing(server.sonarr, 1, n, n)
    held: list[Route] = []
    page.route(re.compile(r"/api/series/1/episodes(\?.*)?$"), lambda route: held.append(route))
    server.log_in(page)
    page.goto(f"{server.url}/#/")
    expect(page.get_by_role("heading", name="Home", exact=True)).to_be_visible()
    return held


def episodes_arrive(page: Page, held: list[Route], shown: str = '[data-ep-link="1001"]') -> None:
    until(page, lambda: held)
    while held:
        held.pop().continue_()
    expect(page.locator(shown)).to_be_visible()


def click_scrolled_to(link: Locator, scroller: str) -> int:
    """Scrolls down to the link and clicks it: returns how far scroller was as the click landed, as a click may scroll."""
    landed = link.evaluate_handle(
        """(el, scroller) => {
            const landed = {};
            el.scrollIntoView({block: "center"});
            el.addEventListener("click", () => {
                landed.top = document.querySelector(scroller).scrollTop;
            }, {once: true});
            return landed;
        }""",
        scroller,
    )
    link.click()
    top = landed.json_value()["top"]
    assert top > 0
    return top


def open_from_search(page: Page, kind: str) -> int:
    """Opens the title from Search everything, scrolled down to it: returns how far."""
    title, key, _, _ = TITLES[kind]
    page.get_by_role("button", name="Search everything").click()
    dialog = page.get_by_role("dialog", name="Search everything")
    search = dialog.get_by_role("searchbox")
    expect(search).to_be_focused()  # WebKit can lose what is typed before this
    search.fill("Harbor")
    top = click_scrolled_to(dialog.locator(f'[data-gs-item="{kind}:{key}"]'), ".gs-body")
    expect(page.get_by_role("main").get_by_role("heading", name=title, exact=True)).to_be_visible()
    expect(dialog).to_have_count(0)
    return top


def expect_search_restored(page: Page, kind: str, top: int) -> None:
    dialog = page.get_by_role("dialog", name="Search everything")
    expect(dialog.get_by_role("searchbox")).to_have_value("Harbor")
    result = dialog.locator(f'[data-gs-item="{kind}:{TITLES[kind][1]}"]')
    expect(result).to_be_focused()
    expect(result).to_be_in_viewport()
    expect(dialog.locator(".gs-body")).to_have_js_property("scrollTop", top)


def back(page: Page, name: str) -> None:
    page.get_by_role("main").get_by_role("link", name=name, exact=True).click()


@pytest.mark.parametrize(
    "kind, loaded, origin",
    [("series", True, "Home"), ("series", False, "Home"), ("series", True, "Schedule"), ("movie", True, "Home")],
    ids=["series", "series-before-its-episodes", "series-from-schedule", "movie"],
)
def test_back_from_a_search_result_restores_the_search_where_it_was_opened(
    downstream, tmp_path, screen, monkeypatch, kind, loaded, origin
):
    held = harbor(downstream, tmp_path, screen, monkeypatch)
    place(screen, origin).click()
    expect(screen.get_by_role("heading", name=origin, exact=True)).to_be_visible()
    top = open_from_search(screen, kind)
    if kind == "series" and loaded:
        episodes_arrive(screen, held)
    back(screen, TITLES[kind][3])
    expect(screen).to_have_url(re.compile(r"#/$" if origin == "Home" else r"#/schedule$"))
    expect_search_restored(screen, kind, top)


@pytest.mark.parametrize("returned", [False, True], ids=["first-search", "after-back"])
def test_editing_a_scrolled_search_starts_again_at_the_top(downstream, tmp_path, screen, monkeypatch, returned):
    harbor(downstream, tmp_path, screen, monkeypatch)
    if returned:
        top = open_from_search(screen, "movie")
        back(screen, TITLES["movie"][3])
        expect_search_restored(screen, "movie", top)
    else:
        screen.get_by_role("button", name="Search everything").click()
    dialog = screen.get_by_role("dialog", name="Search everything")
    search, results = dialog.get_by_role("searchbox"), dialog.locator(".gs-body")
    if not returned:
        expect(search).to_be_focused()
        search.fill("Harbor")
        dialog.locator('[data-gs-item="series:900001"]').scroll_into_view_if_needed()
        expect(results).not_to_have_js_property("scrollTop", 0)
    search.fill("Harb")
    expect(results).to_have_js_property("scrollTop", 0)
    expect(search).to_be_focused()


def test_back_from_an_episode_then_its_series_restores_the_episode_then_the_search(
    downstream, tmp_path, screen, monkeypatch
):
    held = harbor(downstream, tmp_path, screen, monkeypatch)
    top = open_from_search(screen, "series")
    episodes_arrive(screen, held)
    scroll = screen.locator(".scroll")
    # Otherwise the browser moves the list itself when something above it loads late.
    scroll.evaluate("el => { el.style.overflowAnchor = 'none'; }")
    episode = screen.locator('[data-ep-link="1015"]')
    offset = click_scrolled_to(episode, ".scroll")
    episodes_arrive(screen, held, 'h1:text-is("Episode 15")')
    back(screen, "Back to Harbor Lights")
    expect(screen).to_have_url(re.compile(r"#/series/900001$"))
    episodes_arrive(screen, held)
    expect(episode).to_be_focused()
    expect(scroll).to_have_js_property("scrollTop", offset)
    back(screen, "TV Shows")
    expect(screen).to_have_url(re.compile(r"#/$"))
    expect_search_restored(screen, "series", top)


def test_back_from_a_series_opened_in_the_library_opens_no_search(downstream, tmp_path, screen, monkeypatch):
    held = harbor(downstream, tmp_path, screen, monkeypatch)
    place(screen, "Library").click()
    screen.locator('[data-item-key="900001"] .lib-open').click()
    episodes_arrive(screen, held)
    back(screen, "TV Shows")
    expect(screen).to_have_url(re.compile(r"#/series$"))
    expect(screen.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    expect(screen.get_by_role("dialog")).to_have_count(0)


@pytest.mark.parametrize(
    "kind, loaded",
    [("series", True), ("series", False), ("movie", True)],
    ids=["series", "series-before-its-episodes", "movie"],
)
def test_leaving_a_search_result_by_the_navigation_forgets_the_search(
    downstream, tmp_path, screen, monkeypatch, kind, loaded
):
    held = harbor(downstream, tmp_path, screen, monkeypatch)
    open_from_search(screen, kind)
    if kind == "series" and loaded:
        episodes_arrive(screen, held)
    title, key, library, link = TITLES[kind]
    place(screen, "Library").click()
    screen.locator(f'[data-item-key="{key}"] .lib-open').click()
    expect(screen.get_by_role("main").get_by_role("heading", name=title, exact=True)).to_be_visible()
    back(screen, link)
    expect(screen).to_have_url(re.compile(rf"#{library}$"))
    expect(screen.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    expect(screen.get_by_role("dialog")).to_have_count(0)

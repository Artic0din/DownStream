"""The beta navigation (#488): the tab bar's five, the sidebar's groups, the current place for every route, the counts
and badges, and a phone's ways to the places inside Downloads, Services and Settings. Each runs at 390px and 1280px.

A place whose screen is not built yet opens the shell's own Can't Load state: the tests that follow it expect that.
"""

import json
import re

import pytest
from playwright.sync_api import Page, expect

import downstream.web.sync as web_sync
from beta_harness import PASSWORD, ask_audio, assert_accessible, configured, rich, with_radarr

FIVE = ["Series", "Schedule", "Downloads", "Services", "Settings"]
UNDER = {
    "Downloads": ["Catch-Up", "Upgrades", "Languages", "Stats"],
    "Services": ["Devices"],
}  # the sidebar's; a phone lists the same inside each section (#196)
# a route, the place the sidebar marks for it and the one the tab bar marks (not Catch-Up: on a phone its selection bar stands in for the tab bar)
PLACES = [
    ("#/series", "Series", "Series"),
    ("#/series/900001/episodes", "Series", "Series"),
    ("#/schedule", "Schedule", "Schedule"),
    ("#/downloads/languages", "Languages", "Downloads"),
    ("#/services/devices", "Devices", "Services"),
    ("#/settings/quality/new", "Settings", "Settings"),
    ("#/settings/downloader/yaml", "Settings", "Settings"),
    ("#/downloads", "Downloads", "Downloads"),
    ("#/downloads/upgrades", "Upgrades", "Downloads"),
    ("#/downloads/stats", "Stats", "Downloads"),
    ("#/services", "Services", "Services"),
    ("#/settings", "Settings", "Settings"),
    ("#/settings/audio", "Settings", "Settings"),
    ("#/settings/backups", "Settings", "Settings"),
    ("#/settings/connections", "Settings", "Settings"),
    ("#/settings/account", "Settings", "Settings"),
]
TITLES = [
    "Series",
    "Series",
    "Schedule",
    "Languages",
    "Devices",
    "Quality",
    "Downloader",  # each route's own name, in the tab's title
    "Downloads",
    "Upgrades",
    "Stats",
    "Services",
    "Settings",
    "Audio",
    "Backups",
    "Connections",
    "Account & Security",
]


def wide(page: Page) -> bool:
    return page.viewport_size["width"] >= 800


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
    # Inbox: the sidebar's last place; a phone's is a button beside Sync Now, outside the tab bar's five
    under = [name for names in UNDER.values() for name in names] + ["Inbox"] if wide(screen) else []
    expect(nav(screen).get_by_role("link")).to_have_count(len(FIVE) + len(under))
    for name in FIVE + under:
        expect(place(screen, name)).to_be_visible()
    for group, names in UNDER.items():
        expect(nav(screen).get_by_role("group", name=group).get_by_role("link")).to_have_count(
            len(names) if wide(screen) else 0
        )
    for (hash, side, tab), title in zip(PLACES, TITLES, strict=True):
        go(screen, hash)
        if wide(screen) or hash != "#/series/900001/episodes":
            expect(nav(screen).locator('[aria-current="page"]')).to_have_accessible_name(
                re.compile(rf"^{side if wide(screen) else tab}\b")
            )
            expect(nav(screen).locator("[aria-current]")).to_have_count(1)
        else:
            expect(screen.get_by_role("toolbar", name="Selection")).to_be_visible()
        expect(screen).to_have_title(f"{title} – DownStream")
    go(screen, "#/services/devices")
    expect(
        screen.get_by_role("heading", name="No Decryption Devices")
    ).to_be_visible()  # built (#462): the harness has none
    assert_accessible(screen)


def assert_phone_tabs(page: Page):
    links = nav(page).get_by_role("link")
    problems = links.evaluate_all("""links => {
        const overlaps = (a, b) => a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
        const boxes = links.map(link => link.getBoundingClientRect());
        const backgrounds = links.map(link => getComputedStyle(link).backgroundColor);
        return links.filter((link, i) => {
            const box = boxes[i], parts = [...link.children].map(el => el.getBoundingClientRect());
            return (link.ariaCurrent === 'page' && backgrounds.filter(c => c === backgrounds[i]).length !== 1)
                || Math.min(box.width, box.height) < 44 || box.left < 0 || box.right > innerWidth
                || link.scrollWidth > link.clientWidth || link.scrollHeight > link.clientHeight
                || box.top < 0 || box.bottom > innerHeight || boxes.some(b => b !== box && overlaps(box, b))
                || parts.some(p => p.left < box.left || p.right > box.right || p.top < box.top || p.bottom > box.bottom
                    || parts.some(q => p !== q && overlaps(p, q)));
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
    names = ["Series", "Movies", *FIVE[1:]] if movies else FIVE
    page.evaluate("size => document.documentElement.style.fontSize = size + '%'", size)
    for width in (320, 390, 430, 800):
        page.set_viewport_size({"width": width, "height": 640})
        if wide(page):
            expect(place(page, "Inbox")).to_be_visible()
            expect(place(page, "Movies")).to_have_count(int(movies))
        else:
            expect(nav(page).get_by_role("link")).to_have_count(len(names))
        downloads = place(page, "Downloads")
        expect(downloads).to_have_accessible_name("Downloads, 1 needs you")
        expect(downloads.get_by_text("1", exact=True)).to_be_visible()
        for name in names:
            link = place(page, name)
            link.tap()
            expect(page).to_have_title(f"{name} – DownStream")
            expect(link).to_have_attribute("aria-current", "page")
            expect(nav(page).locator("[aria-current]")).to_have_count(1)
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
            last = page.get_by_role("button", name="Sign Out", exact=True)
            last.evaluate("el => el.scrollIntoView({block: 'end'})")
            box = last.bounding_box()
            assert box["y"] + box["height"] <= nav(page).bounding_box()["y"], width


def test_visible_sidebar_links_keep_their_position_independently_of_the_screen(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 480})
    server = downstream(with_radarr(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/settings")
    expect(place(page, "Movies")).to_be_visible()
    expect(place(page, "Settings")).to_be_in_viewport(ratio=1)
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

    inbox = place(page, "Inbox")
    expect(inbox).to_be_in_viewport(ratio=1)
    inbox.click()
    expect(inbox).to_have_attribute("aria-current", "page")
    assert sidebar.evaluate("el => el.scrollTop") == offset
    expect(inbox).to_be_in_viewport(ratio=1)

    devices = place(page, "Devices")
    expect(devices).to_be_in_viewport(ratio=1)
    devices.press("Enter")
    expect(devices).to_have_attribute("aria-current", "page")
    assert sidebar.evaluate("el => el.scrollTop") == offset
    expect(devices).to_be_in_viewport(ratio=1)


def test_sidebar_reveals_nested_destinations_and_back_at_the_nearest_edge(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 480})
    server = downstream(with_radarr(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/series")
    expect(place(page, "Movies")).to_be_visible()
    sidebar = nav(page)
    devices = place(page, "Devices")
    expect(devices).not_to_be_in_viewport(ratio=1)
    go(page, "#/services/devices")
    expect(devices).to_have_attribute("aria-current", "page")
    expect(devices).to_be_in_viewport(ratio=1)
    side, link = sidebar.bounding_box(), devices.bounding_box()
    assert abs(side["y"] + side["height"] - link["y"] - link["height"]) < 2

    sidebar.evaluate("el => el.scrollTop = el.scrollHeight")
    series = place(page, "Series")
    expect(series).not_to_be_in_viewport()
    page.go_back()
    expect(series).to_have_attribute("aria-current", "page")
    expect(series).to_be_in_viewport(ratio=1)
    assert abs(series.bounding_box()["y"] - sidebar.bounding_box()["y"]) < 2


def test_sidebar_keeps_the_current_place_visible_across_resizes_and_phone_tabs(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 800})
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/inbox")
    inbox = place(page, "Inbox")
    expect(inbox).to_have_attribute("aria-current", "page")
    expect(inbox).to_be_in_viewport(ratio=1)
    assert nav(page).evaluate("el => el.scrollTop") == 0
    page.set_viewport_size({"width": 1280, "height": 480})
    expect(inbox).to_be_in_viewport(ratio=1)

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
    expect(place(screen, "Downloads")).to_have_accessible_name("Downloads, 1 needs you")  # the audio question
    expect(place(screen, "Downloads").get_by_text("1", exact=True)).to_be_visible()
    expect(place(screen, "Services")).to_have_accessible_name("Services, 1 needs you")
    expect(place(screen, "Series")).to_have_accessible_name(
        "Series, 2" if wide(screen) else "Series"
    )  # a count: the sidebar's only
    assert_accessible(screen)

    web_sync.close_question(answer)  # answered: gone from the next view on
    place(screen, "Settings").click()
    expect(place(screen, "Downloads")).to_have_accessible_name("Downloads")
    expect(place(screen, "Downloads").locator(".dot")).to_have_count(0)
    screen.route(
        re.compile(r"/api/counts$"),
        lambda route: route.fulfill(json={"running": 1, "queued": 2, "approvals": [], "audio_questions": 0}),
    )
    place(screen, "Series").click()
    expect(place(screen, "Downloads")).to_have_accessible_name(
        "Downloads, 3" if wide(screen) else "Downloads"
    )  # running and queued

    place(screen, "Services").click()  # which reads the sign-ins afresh: Apple TV+ is signed in after all
    expect(screen.get_by_role("heading", name="Services", exact=True)).to_be_visible()
    expect(place(screen, "Services")).to_have_accessible_name("Services")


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
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    state = screen.request.get(f"{server.url}/api/state").json()
    state["authentication"]["ATVP"] = {
        **state["authentication"].get("ATVP", {}),
        "needs_user_action": True,
    }
    screen.route(re.compile(r"/api/state$"), lambda route: route.fulfill(json=state))
    screen.goto(f"{server.url}/#/settings")
    expect(screen.get_by_role("heading", name="Settings", exact=True)).to_be_visible()
    expect(place(screen, "Services")).to_have_accessible_name("Services, 1 needs you")
    expect(place(screen, "Series")).to_have_accessible_name("Series, 2" if wide(screen) else "Series")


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
    expect(screen.get_by_role("heading", name="Series", exact=True)).to_be_visible()
    place(screen, "Settings").click()  # asks again while the first is out
    expect(screen.get_by_role("heading", name="Settings", exact=True)).to_be_visible()
    screen.wait_for_timeout(300)  # the run stream's first message has asked too
    seen[0].fulfill(json={**counts, "audio_questions": 1})  # as it was when first asked
    expect(place(screen, "Downloads")).to_have_accessible_name("Downloads, 2 need you")


def test_an_episode_queued_elsewhere_is_counted_at_once(downstream, tmp_path, page: Page):
    """The live stream's mark of the queue changed alone, within 5 s of the last count: counted again all the same."""
    page.set_viewport_size({"width": 1280, "height": 800})  # the sidebar: where a plain count shows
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
    live[1].fulfill(
        status=200,
        content_type="text/event-stream",
        body="retry: 600000\n\nid: 1\ndata: []\n\n",
    )
    expect(place(page, "Downloads")).to_have_accessible_name("Downloads, 1")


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
    expect(screen.get_by_role("heading", name="Series", exact=True)).to_be_visible()
    place(screen, "Settings").click()  # asks again once the first is answered
    screen.get_by_role("main").get_by_role("button", name="Sign Out", exact=True).click()
    expect(screen.get_by_label("Password")).to_be_visible()
    held[0].fulfill(json={"running": 0, "queued": 0, "approvals": [], "audio_questions": 0})
    screen.get_by_label("Password").fill(PASSWORD)
    screen.get_by_role("button", name="Sign In").click()
    expect(screen.get_by_role("heading", name="Settings", exact=True)).to_be_visible()  # back where it signed out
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
    expect(screen.get_by_role("heading", name="Series", exact=True)).to_be_visible()
    hold.append(True)
    place(screen, "Settings").click()
    place(screen, "Series").click()  # its state, held
    until(screen, lambda: held)
    place(screen, "Services").click()
    expect(screen.get_by_role("heading", name="Services", exact=True)).to_be_visible()
    with screen.expect_response("**/api/state"):
        held[0].fulfill(json=stale)
    screen.wait_for_timeout(200)  # the older answer is in
    expect(place(screen, "Services")).to_have_accessible_name("Services")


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
    screen.keyboard.press("Tab")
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
    if wide(screen):  # the sidebar lists them, Languages with what waits on the user
        expect(rows).to_be_hidden()
        languages = nav(screen).get_by_role("link", name="Languages, 1 needs you")
        expect(languages).to_have_attribute("href", "#/downloads/languages")
        expect(languages.get_by_text("1", exact=True)).to_be_visible()
        expect(screen.get_by_role("main").get_by_role("link", name=re.compile("^Languages"))).to_have_count(0)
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
        assert_accessible(screen)
        rows.get_by_role("link", name="Upgrades").click()
        expect(screen.get_by_role("heading", name="Upgrades", level=1)).to_be_visible()
        expect(nav(screen).locator('[aria-current="page"]')).to_have_accessible_name("Downloads, 1 needs you")

    place(screen, "Services").click()
    devices = screen.get_by_role("navigation", name="More services").get_by_role("link", name="Devices")
    expect(devices).to_be_hidden() if wide(screen) else expect(devices).to_have_attribute("href", "#/services/devices")

    place(screen, "Settings").click()  # an index of its places, on a phone as on a wide screen
    main = screen.get_by_role("main")
    places = main.get_by_role(
        "link", name=re.compile(r"^(Connections|Downloads|Automation|Maintenance|Account & Security)\b")
    )
    expect(places).to_have_count(5)
    for part, name, href, shows in [
        ("Connections", "Tools and Log", "downloader", ""),
        ("Downloads", "Quality", "quality", "Off"),
        ("Downloads", "Audio", "audio", "English, French"),
        ("Automation", "Notifications", "notifications", ""),
        ("Maintenance", "Automatic Backups", "backups", "Every 1 Day"),
    ]:
        main.get_by_role("link", name=re.compile(rf"^{part}\b")).click()
        row = main.get_by_role("link", name=re.compile(rf"^{name}\b"))
        expect(row).to_have_attribute("href", f"#/settings/{href}")
        expect(row).to_have_text(re.compile(rf"^\s*{name}\s*{shows}\s*$"))
        assert_accessible(screen)
        main.get_by_role("link", name="Settings", exact=True).click()
    main.get_by_role("link", name=re.compile(r"^Downloads\b")).click()
    main.get_by_role("link", name=re.compile("^Quality")).click()
    expect(screen.get_by_role("heading", name="Quality", level=1)).to_be_visible()  # built (#458)
    expect(nav(screen).locator('[aria-current="page"]')).to_have_accessible_name("Settings")
    main.get_by_role("link", name="Downloads", exact=True).click()  # back to the place it is in
    expect(screen.get_by_role("heading", name="Downloads", level=1)).to_be_visible()
    expect(screen).to_have_url(re.compile(r"#/settings/downloads$"))

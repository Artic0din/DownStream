"""The Series and Episodes screens (#451): each state of Shelf v6 and each refusal, at 390px and 1280px.

Against the real server and its fakes (Harbor Lights managed, The Long Field not). A state the fakes cannot reach (Sonarr
with no series, Sonarr down, an answer that never comes) is an API answer replaced in the page: what is tested is what
the screen makes of it, the server's words shown as written.
"""

import json
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import Page, Route, expect

from beta_harness import (
    HEADERS,
    NOW,
    PASTED_TITLE,
    SEEDED,
    SERIES,
    SIGN_IN_PROMPT,
    SONARR_KEY,
    SONARR_URL,
    assert_accessible,
    configured,
    edit_listing,
    searchable_services,
    jobs_for,
    on_screen,
    rich,
    save_config,
    wait_until,
)

DOWN = "Sonarr didn't answer: connection refused"  # a server's words for an answer the page shows as written
MELBOURNE = pytest.mark.browser_context_args(
    timezone_id="Australia/Melbourne"
)  # the one time zone DownStream is built for
MEL = ZoneInfo("Australia/Melbourne")
MARKUP = '"><b class="pwned">x</b>'  # a value drawn as markup, in text or in an attribute, leaves a .pwned on the page


def opened(downstream, tmp_path, page: Page, where: str = "", config: dict | None = None):
    server = signed_in(downstream, tmp_path, page, config)
    page.goto(f"{server.url}/#/series{where}")
    return server


def signed_in(downstream, tmp_path, page: Page, config: dict | None = None):
    """The server up and the page signed in, not yet opened: a route set now sees the page's first requests."""
    server = downstream(config or configured(tmp_path))
    server.log_in(page)
    return server


def replace(page: Page, path: str, status: int = 200, body: str | None = None) -> None:
    """The page's answer to path replaced: its body as text, or none at all (still loading)."""

    def answer(route: Route):
        if body is not None:
            route.fulfill(
                status=status,
                body=body,
                content_type="text/plain" if status >= 400 else "application/json",
            )

    page.route(re.compile(rf"/api/{path}$"), answer)


def heading(page: Page, name: str):
    return page.get_by_role("heading", name=name, exact=True)


def iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def changed(page: Page, path: str, change) -> None:
    """The server's own answer to path, change(answer) applied on its way to the page."""

    def answer(route: Route):
        response = route.fetch()
        route.fulfill(response=response, json=change(response.json()))

    page.route(re.compile(rf"/api/{path}(\?.*)?$"), answer)


def airing(when: str | None, tvdb: int = 900001, **more):
    """A change to /api/state: the series' next airing (the fake Sonarr sends none) and more of its fields."""

    def change(state: dict) -> dict:
        next(s for s in state["series"] if s["tvdbId"] == tvdb).update(nextAiring=when, **more)
        return state

    return change


def held(page: Page, path: str) -> list[Route]:
    """The first request to path held until the test answers it; the others go on to the server."""
    routes: list[Route] = []
    page.route(
        re.compile(rf"/api/{path}(\?.*)?$"),
        lambda route: route.fallback() if routes else routes.append(route),
    )
    return routes


def stream(page: Page) -> list[Route]:
    """The live stream held silent: the test sends what it carries with sse()."""
    routes: list[Route] = []
    page.route(re.compile(r"/api/runs/live$"), lambda route: routes.append(route))
    return routes


def sse(*sends: list) -> dict:
    """The stream's answer, a message for each send, then quiet: the page asks again only after ten minutes."""
    return {
        "status": 200,
        "content_type": "text/event-stream",
        "body": "retry: 600000\n\n" + "".join(f"data: {json.dumps(send)}\n\n" for send in sends),
    }


def until(page: Page, check) -> None:
    """For what the page's own routes see: Playwright hands a request to its route only while the test waits on the page."""
    for _ in range(100):
        if check():
            return
        page.wait_for_timeout(50)
    raise AssertionError("still not true after 5 s")


def card(episode: int = 1003, **more) -> dict:
    """A download of Harbor Lights going on, as the live stream carries it."""
    code = f"S01E{episode % 1000:02}"
    return {
        "id": f"{NOW:%Y%m%d-%H%M%S}-000009-900001-{code}",
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": code,
        "service": "ATVP",
        "episodeId": episode,
        "step": "downloading",
        "live": {"progress": 40},
        "outcome": "running",
        **more,
    }


def ran(data, outcome: str, n: int = 1, numbering: dict | None = None, after: int = 0) -> None:
    """n downloads of Harbor Lights S01E04 that ended so, a minute apart; numbering: the newest one's own."""
    from downstream.web.state_db import StateDB

    cards: list[tuple[str, dict]] = []
    for i in range(n):
        started = SEEDED + timedelta(minutes=after + i)
        run = f"{started:%Y%m%d-%H%M%S}-00000{i}-900001-S01E04"
        cards.append(
            (
                run,
                {
                    "id": run,
                    "series": "Harbor Lights",
                    "tvdbId": 900001,
                    "sxxeyy": "S01E04",
                    "service": "ATVP",
                    "kind": "manual",
                    "episodeId": 1004,
                    "started": started.isoformat(),
                    "ended": (started + timedelta(seconds=30)).isoformat(),
                    "outcome": outcome,
                    "step": "done",
                    "tracks": [],
                    "cause": "session expired" if outcome == "failed" else "",
                    "detail": "",
                    "attempts": 1,
                    **({"numbering": numbering} if numbering and i == n - 1 else {}),
                },
            )
        )
    StateDB.for_path(data / "state.db").upsert_runs(cards)


def ep(season: int, number: int, airs: str, has_file: bool = False, **more) -> dict:
    """An episode as /api/series/<id>/episodes answers it."""
    return {
        "id": 5000 + season * 100 + number,
        "seasonNumber": season,
        "episodeNumber": number,
        "title": f"Episode {number}",
        "airDateUtc": airs,
        "hasFile": has_file,
        "monitored": True,
        "runtime": 45,
        "still": None,
        "file": {"height": 1080, "size": 2e9} if has_file else None,
        **more,
    }


SETTLED = "() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"


def start_and_edit(page: Page, server):
    searchable_services(server)
    page.get_by_role("button", name="Start Managing").click()
    return edit_listing(page)


def switch_listing(page: Page, service: str):
    dialog = page.locator("dialog.match-panel[open]")
    dialog.get_by_role("button", name="Close").click()
    discard = dialog.get_by_role("button", name="Discard")
    if discard.count():
        discard.click()
    return edit_listing(page, service)


def save_match(page: Page) -> None:
    dialog = page.locator("dialog.match-panel[open]")
    dialog.locator("[data-match-review]").click()
    dialog.locator("[data-match-confirm-save]").click()


def open_sort_filter(page: Page):
    page.get_by_role("button", name=re.compile(r"^Sort & filter")).click()
    dialog = page.get_by_role("dialog", name="Sort and filter")
    expect(dialog).to_be_visible()
    return dialog


def set_series_filter(page: Page, *, status: str | None = None, service: str | None = None) -> None:
    dialog = open_sort_filter(page)
    if status is not None:
        dialog.get_by_role("combobox", name="Status").select_option(status)
    if service is not None:
        dialog.get_by_role("combobox", name="Service").select_option(service)
    dialog.locator("button.primary").click()
    expect(dialog).to_be_hidden()


def download_episode(page: Page, episode_id: int) -> None:
    page.locator(f'[data-ep-pick="{episode_id}"]').click()
    dialog = page.locator("dialog.detail-dialog[open]")
    expect(dialog).to_be_visible()
    dialog.locator("[data-offer-action]").first.click()
    dialog.locator("[data-quick-confirm]").click()


def download_missing_batch(page: Page) -> None:
    missing_btn = page.locator("[data-batch-missing]")
    if missing_btn.get_attribute("aria-pressed") != "true":
        missing_btn.click()
    page.locator("[data-batch-review]").click()
    dialog = page.locator("dialog.detail-dialog[open]")
    expect(dialog).to_be_visible()
    dialog.locator("[data-batch-confirm]").click()


def test_the_library_searches_and_jumps_to_the_series_not_managed(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen)
    expect(heading(screen, "Library")).to_be_visible()
    set_series_filter(screen, status="off")
    expect(screen.locator('.lib-tile[data-item-key="900002"]')).to_be_visible()
    expect(screen.locator('.lib-tile[data-item-key="900001"]')).to_have_count(0)
    box = screen.get_by_role("searchbox", name="Filter TV Shows")
    box.fill("long")
    expect(screen.locator('.lib-tile[data-item-key="900002"]')).to_be_visible()
    expect(screen.locator('.lib-tile[data-item-key="900001"]')).to_have_count(0)
    box.fill("nothing like it")
    expect(heading(screen, "No Results for “nothing like it”")).to_be_visible()
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    screen.get_by_role("button", name="Clear filters").click()
    expect(screen.locator('.lib-tile[data-item-key="900001"]')).to_be_visible()
    expect(box).to_be_focused()  # focus goes back to the search, not lost with the button
    expect(box).to_have_value("")


def test_the_library_says_when_sonarr_has_none_is_down_or_is_still_answering(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    replace(screen, "state")
    screen.goto(f"{server.url}/#/series")
    expect(screen.locator("main .sk").first).to_be_visible()
    screen.unroute(re.compile(r"/api/state$"))
    state = screen.request.get(f"{server.url}/api/state").json()
    replace(screen, "state", body=json.dumps({**state, "series": []}))
    screen.reload()
    expect(heading(screen, "No Series in Sonarr")).to_be_visible()
    screen.unroute(re.compile(r"/api/state$"))
    replace(screen, "state", 502, DOWN)
    screen.reload()
    expect(heading(screen, "Can’t Reach Sonarr")).to_be_visible()
    expect(on_screen(screen, DOWN)).to_be_visible()
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)


def test_a_series_shows_what_is_missing_and_downloads_one(downstream, tmp_path, screen):
    server = opened(downstream, tmp_path, screen, "/900001")
    expect(heading(screen, "Harbor Lights")).to_be_visible()
    expect(screen.locator("[data-batch-missing]")).to_have_text("Missing (2)")
    expect(screen.locator('[data-episode-row="1003"]')).to_contain_text("Missing")
    expect(screen.locator('[data-episode-row="1004"]')).to_contain_text("Missing")
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    download_episode(screen, 1004)
    wait_until(lambda: jobs_for(server, "S01E04"), 15)
    expect(screen.locator('[data-ep-pick="1004"]')).to_have_count(0)  # its row follows the run
    expect(screen.locator("[data-batch-missing]")).to_have_text("Missing (1)")


def test_a_series_checks_its_service_and_says_why_a_check_failed(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "/900001")
    screen.locator("[data-check]").click()
    expect(screen.locator("[data-listing]")).to_have_text("Service listing · Season 1 · 4 episodes")
    replace(screen, "probe", 502, "Apple TV+ didn't answer")
    screen.locator("[data-check]").click()
    expect(on_screen(screen, "Check Failed")).to_be_visible()
    expect(on_screen(screen, "Apple TV+ didn't answer")).to_be_visible()


def test_a_series_whose_episodes_fail_to_load_tries_again(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    replace(screen, r"series/1/episodes", 502, DOWN)
    screen.goto(f"{server.url}/#/series/900001")
    expect(on_screen(screen, DOWN)).to_be_visible()
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    screen.unroute(re.compile(r"/api/series/1/episodes$"))
    screen.get_by_role("button", name="Try Again").click()
    expect(screen.locator("[data-batch-missing]")).to_have_text("Missing (2)")


def test_stop_managing_asks_first(downstream, tmp_path, screen):
    server = opened(downstream, tmp_path, screen, "/900001")
    screen.get_by_role("button", name="Stop Managing").click()
    dialog = screen.get_by_role("alertdialog", name="Stop Managing Harbor Lights?")
    dialog.get_by_role("button", name="Cancel").click()
    expect(screen.get_by_role("button", name="Stop Managing")).to_be_visible()
    assert 900001 in server.config()["series"]


def test_set_up_shows_each_refusal_where_it_happened(downstream, tmp_path, screen):
    server = opened(downstream, tmp_path, screen, "/900002")
    expect(heading(screen, "The Long Field")).to_be_visible()
    dialog = start_and_edit(screen, server)
    refusal = "Apple TV+ didn't answer"
    replace(screen, "series/search", 502, refusal)
    dialog.locator("[data-match-search]").click()
    expect(dialog.get_by_role("alert")).to_contain_text(refusal)
    screen.unroute(re.compile(r"/api/series/search$"))
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    dialog.get_by_label("Listing URL or ID", exact=True).fill("https://tv.apple.com/show/no-such-series")
    expect(dialog.get_by_role("alert")).to_have_count(0)  # typing takes it back
    with screen.expect_response(re.compile(r"/api/probe$")) as checked:
        dialog.locator("[data-match-check]").click()
    assert not checked.value.ok
    expect(dialog.get_by_role("alert")).to_contain_text(checked.value.text())
    assert not server.config()["series"][900002].get("sources")


def test_set_up_results_are_picked_from_the_keyboard(downstream, tmp_path, screen):
    server = opened(downstream, tmp_path, screen, "/900002")
    dialog = start_and_edit(screen, server)
    dialog.get_by_label("Listing URL or ID", exact=True).fill("h")  # the fake finds both series
    dialog.locator("[data-match-search]").click()
    results = dialog.locator(".m31-result-btn")
    expect(results).to_have_count(2)
    results.first.focus()
    screen.keyboard.press("Tab")
    screen.keyboard.press("Enter")
    expect(results.nth(1)).to_be_focused()  # focus stays on the one picked
    expect(results.nth(1)).to_have_attribute("aria-pressed", "true")
    expect(dialog.get_by_label("Listing URL or ID", exact=True)).to_have_value(SERIES[1][3])


def test_a_save_refused_is_shown_under_save(downstream, tmp_path, screen):
    server = opened(downstream, tmp_path, screen, "/900001/setup")
    dialog = edit_listing(screen)
    dialog.get_by_label("Listing URL or ID", exact=True).fill(PASTED_TITLE)
    dialog.locator("[data-match-check]").click()
    expect(dialog.locator(".m31-good")).to_be_visible()
    unit = server.config()["series"][900001]
    save_config(
        screen,
        server.url,
        {"series:900001": {**unit, "title": "https://tv.apple.com/show/elsewhere"}},
    )  # another tab
    dialog.locator("[data-match-review]").click()
    with screen.expect_response(re.compile(r"/api/ui/config$")) as saved:
        dialog.locator("[data-match-confirm-save]").click()
    assert saved.value.status == 409  # the same key changed both ways
    expect(dialog.get_by_role("alert")).to_contain_text(saved.value.text())


def test_episodes_select_a_season_missing_and_say_how_many(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "/900001/episodes")
    expect(heading(screen, "Season 1")).to_be_visible()
    get = screen.get_by_role("toolbar", name="Selection").get_by_role("button", name="Download")
    expect(get).to_be_disabled()
    screen.get_by_role("button", name="Select Missing, Season 1").click()
    expect(screen.get_by_role("toolbar", name="Selection").get_by_role("status")).to_have_text(
        "2 Selected"
    )  # said as it changes
    expect(screen.get_by_role("checkbox", checked=True)).to_have_count(
        2
    )  # E03 and E04; E05 has not aired, E01 and E02 are on disk
    expect(screen.get_by_role("checkbox", name=re.compile("S01E03"))).to_be_checked()
    expect(screen.get_by_role("checkbox", name=re.compile("S01E04"))).to_be_checked()
    expect(get).to_be_enabled()
    screen.wait_for_function("() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)")
    assert_accessible(screen)
    screen.get_by_role("button", name="Deselect Missing, Season 1").click()
    expect(on_screen(screen, "Select Episodes")).to_be_visible()


def test_episodes_say_when_sonarr_lists_none_or_fails(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    replace(screen, r"series/1/episodes", body="[]")
    screen.goto(f"{server.url}/#/series/900001/episodes")
    expect(heading(screen, "No Episodes in Sonarr")).to_be_visible()
    screen.unroute(re.compile(r"/api/series/1/episodes$"))
    replace(screen, r"series/1/episodes", 502, DOWN)
    screen.reload()
    expect(heading(screen, "Can’t Load Episodes")).to_be_visible()
    expect(on_screen(screen, DOWN)).to_be_visible()
    assert_accessible(screen)


def test_a_series_only_in_another_sonarr_opens_checks_and_downloads_there(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["settings"]["sonarrs"] = [
        {
            "name": "sonarr-4k",
            "url": SONARR_URL,
            "api_key": SONARR_KEY,
            "quality_ladder": "1080p",
        }
    ]  # the fake Sonarr answers it too
    server = signed_in(downstream, tmp_path, page, config)

    def only_there(
        state: dict,
    ) -> dict:  # as /api/state lists a series the main Sonarr lacks
        next(s for s in state["series"] if s["tvdbId"] == 900001)["id"] = None
        state["sonarrs_of"]["900001"] = [
            {
                "name": "sonarr-4k",
                "url": SONARR_URL,
                "slug": "harbor-lights",
                "missing": 2,
                "id": 1,
                "monitored": True,
            }
        ]
        return state

    changed(page, "state", only_there)
    replace(
        page,
        "probe/900001",
        body=json.dumps(
            {
                "titles": [{"key": "S01E01"}],
                "checked": NOW.isoformat(),
                "available": {"1001": {"source": "DSNP"}},
                "qualities": {"1": {"service": "DSNP", "video": "2160p HEVC DV"}},
            }
        ),
    )
    page.goto(f"{server.url}/#/series/900001")
    expect(page.locator("[data-batch-missing]")).to_have_text("Missing (2)")
    expect(page.locator("[data-listing]")).to_have_count(0)
    page.locator("[data-check]").click()
    expect(page.locator("[data-listing]")).to_have_text("Service listing · Season 1 · 4 episodes")
    assert "900001" not in server.web._read_service_lists()
    download_episode(page, 1004)
    wait_until(
        lambda: any(c.get("instance") == "sonarr-4k" for c in server.web.live_run_cards()),
        10,
    )
    page.goto(f"{server.url}/#/series/900001/episodes")
    page.get_by_role("checkbox").first.check()  # on disk: replaced once confirmed
    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Replace 1 Episode").click()
    with page.expect_request(re.compile(r"/api/ui/download$")) as sent:
        page.get_by_role("alertdialog").get_by_role("button", name="Replace").click()
    assert sent.value.post_data_json["sonarr"] == "sonarr-4k"
    page.goto(f"{server.url}/#/series/900001/setup")
    dialog = edit_listing(page)
    with page.expect_request(re.compile(r"/api/probe$")) as check:
        dialog.locator("[data-match-check]").click()
    assert check.value.post_data_json["sonarr"] == "sonarr-4k"


def test_editing_a_listing_does_not_silently_lift_a_numbering_hold(downstream, tmp_path, page):
    config = configured(tmp_path)  # numbered for Sonarr's DVD order; Sonarr numbers it in the aired order now
    config["series"][900002] = {
        "service": "ATVP",
        "title": SERIES[1][3],
        "season_map": {1: 3},
        "sonarr_order": "dvd",
        "since": (NOW - timedelta(days=60)).isoformat(),
    }
    server = opened(downstream, tmp_path, page, "/900002/setup", config)
    dialog = edit_listing(page)
    dialog.locator("[data-match-check]").click()
    expect(dialog.locator(".m31-good")).to_be_visible()
    dialog.locator("[data-match-suggest]").click()
    save_match(page)
    wait_until(lambda: server.config()["series"][900002].get("sources"))
    assert server.config()["series"][900002]["sources"][0]["season_map"] == {1: 2}
    assert server.web.sonarr_sync.order_changed(server.config()["series"][900002], server.sonarr.series(2))
    page.get_by_role("button", name="Check numbering").click()
    page.get_by_role("alertdialog").get_by_role("button", name="Keep and resume").click()
    expect(page.locator("[data-match-banner]")).to_have_count(0)
    assert server.web.sonarr_sync.order_changed(server.config()["series"][900002], server.sonarr.series(2)) == ""


def test_episodes_name_what_the_selection_does_and_confirm_a_file_replaced(downstream, tmp_path, page):
    opened(downstream, tmp_path, page, "/900001/episodes")
    sent = []
    page.on("request", lambda r: r.url.endswith("/api/ui/download") and sent.append(r))
    bar = page.get_by_role("toolbar", name="Selection")
    miss, disk = page.locator('.tick[data-kind="miss"]').first, page.locator('.tick[data-kind="disk"]').first
    miss.check()
    expect(bar.get_by_role("button", name="Download 1 Episode")).to_be_enabled()
    disk.check()
    bar.get_by_role("button", name="Review 2 Episodes").click()  # a mix: each kind listed before anything is sent
    confirm = page.get_by_role("alertdialog", name="Download 2 Episodes?")
    expect(confirm).to_contain_text("Downloads S01E03 Episode 3.")  # the very episodes picked, each by its kind
    expect(confirm).to_contain_text("Replaces the file on disk of S01E01 Episode 1.")
    confirm.get_by_role("button", name="Cancel").click()
    miss.uncheck()
    bar.get_by_role("button", name="Replace 1 Episode").click()
    page.get_by_role("alertdialog").get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(300)
    assert not sent  # cancelled: no file replaced, nothing downloaded


def test_a_replacement_sends_the_file_it_was_confirmed_against(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    live, moved = stream(page), []

    def episodes(route: Route):  # once moved: Sonarr has imported another file for S01E01
        response = route.fetch()
        listed = response.json()
        route.fulfill(
            response=response, json=[{**e, "episodeFileId": 9999} if moved and e["id"] == 1001 else e for e in listed]
        )

    page.route(re.compile(r"/api/series/1/episodes$"), episodes)
    page.goto(f"{server.url}/#/series/900001/episodes")
    until(page, lambda: live)
    page.locator('.tick[data-kind="disk"][value="1001"]').check()
    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Replace 1 Episode").click()
    confirm = page.get_by_role("alertdialog", name="Replace 1 Episode?")
    expect(confirm).to_contain_text("Replaces the file on disk of S01E01 Episode 1.")
    moved.append(True)
    with page.expect_response(re.compile(r"/api/series/1/episodes$")):
        live[0].fulfill(**sse([card()], []))  # a run ends while it asks: the list is read again
    with page.expect_request(re.compile(r"/api/ui/download$")) as sent:
        confirm.get_by_role("button", name="Replace").click()
    assert sent.value.post_data_json["episodeFileIds"] == {
        "1001": 1501
    }  # the file seen, which the server checks is still there


def test_a_redownload_on_detail_asks_before_replacing_its_file(downstream, tmp_path, page):
    opened(downstream, tmp_path, page, "/900001")
    sent = []
    page.on("request", lambda r: r.url.endswith("/api/ui/download") and sent.append(r))
    page.locator('[data-ep-pick="1001"]').click()
    dialog = page.locator("dialog.detail-dialog[open]")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Replace").click()
    expect(dialog).to_contain_text("Replace preview")
    expect(dialog).to_contain_text("Replace")
    dialog.get_by_role("button", name="Close").click()
    expect(dialog).to_be_hidden()
    page.wait_for_timeout(300)
    assert not sent


def test_numbering_a_check_suggests_is_chosen_before_saving(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["series"][900002] = {
        "service": "ATVP",
        "title": SERIES[1][3],
        "since": (NOW - timedelta(days=60)).isoformat(),
    }
    server = opened(downstream, tmp_path, page, "/900002/setup", config)
    saves = []
    page.on("request", lambda r: r.url.endswith("/api/ui/config") and r.method != "GET" and saves.append(r))
    dialog = edit_listing(page)
    dialog.locator("[data-match-check]").click()
    expect(dialog.locator(".m31-good")).to_be_visible()
    s1 = dialog.get_by_label("Season map")
    s1.fill("1: 3\n1: 4")
    dialog.locator("[data-match-review]").click()
    expect(dialog.get_by_role("alert")).to_contain_text("Enter one distinct mapping per line.")
    page.wait_for_timeout(300)
    assert not saves  # duplicates must not overwrite a previous mapping
    s1.fill("")
    dialog.locator("[data-match-suggest]").click()
    expect(s1).to_have_value("1: 2")
    expect(dialog).to_contain_text("S1 → S2")
    save_match(page)
    wait_until(lambda: server.config()["series"][900002].get("sources"))
    assert server.config()["series"][900002]["sources"][0]["season_map"] == {1: 2}


def test_a_result_picked_after_a_check_drops_that_check(downstream, tmp_path, page):
    server = opened(downstream, tmp_path, page, "/900002")
    errors = []
    page.on("pageerror", lambda e: errors.append(e))
    dialog = start_and_edit(page, server)
    dialog.get_by_label("Listing URL or ID", exact=True).fill("h")  # the fake finds both series
    dialog.locator("[data-match-search]").click()
    results = dialog.locator(".m31-result-btn")
    expect(results).to_have_count(2)
    results.first.click()
    dialog.locator("[data-match-check]").click()
    expect(dialog.locator(".m31-good")).to_be_visible()
    results.nth(1).click()  # another result, once the first is checked
    expect(dialog.locator(".m31-good")).to_have_count(0)  # its check was of the first: dropped
    expect(results.nth(1)).to_be_focused()
    expect(dialog.locator("[data-match-check]")).to_be_in_viewport()
    assert not errors
    with page.expect_request(re.compile(r"/api/probe$")) as check:
        dialog.locator("[data-match-check]").click()
    assert check.value.post_data_json["show"]["title"] == SERIES[1][3]


def test_editing_numbering_keeps_the_seasons_a_check_leaves_alone(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["series"][900002] = {
        "service": "ATVP",
        "title": SERIES[1][3],
        "since": (NOW - timedelta(days=60)).isoformat(),
        "season_map": {3: 4},
    }
    server = opened(downstream, tmp_path, page, "/900002/setup", config)
    dialog = edit_listing(page)
    dialog.locator("[data-match-check]").click()
    expect(dialog.locator(".m31-good")).to_be_visible()
    dialog.locator("[data-match-suggest]").click()
    expect(dialog.get_by_label("Season map")).to_have_value("1: 2\n3: 4")
    save_match(page)
    wait_until(lambda: server.config()["series"][900002].get("sources"))
    assert server.config()["series"][900002]["sources"][0]["season_map"] == {1: 2, 3: 4}


def test_a_service_changed_while_a_search_is_out_is_searched_for(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["service_defaults"] = {"DSNP": {"service_options": {"--region": "us"}}}
    server = opened(downstream, tmp_path, page, "/900002", config)
    searches = held(page, r"series/search")
    dialog = start_and_edit(page, server)
    dialog.get_by_label("Listing URL or ID").fill("The Long Field")
    dialog.locator("[data-match-search]").click()
    until(page, lambda: searches)
    dialog = switch_listing(page, "Disney+")
    with page.expect_request(re.compile(r"/api/series/search$")) as again:
        dialog.locator("[data-match-search]").click()
    assert again.value.post_data_json["show"]["service"] == "DSNP"
    searches[0].fulfill(response=searches[0].fetch())


def test_a_worker_waiting_on_sign_in_leaves_set_up_here_open(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["series"][900002] = {"managed": True}
    server = signed_in(downstream, tmp_path, page, config)
    searchable_services(server)
    state = page.request.get(f"{server.url}/api/state").json()
    state["authentication"]["ATVP"] = {**state["authentication"].get("ATVP", {}), "needs_user_action": False}
    state["authentication"]["ATVP@gpu"] = {
        "state": "needs_user_action",
        "needs_user_action": True,
        "service": "ATVP",
        "backend": "gpu",
    }
    page.route(re.compile(r"/api/state$"), lambda route: route.fulfill(json=state))
    page.goto(f"{server.url}/#/series/900002")
    dialog = edit_listing(page)
    expect(dialog.locator('[data-match-signin="ATVP"]')).to_have_count(0)  # the worker signs in on its machine
    dialog.get_by_label("Listing URL or ID").fill("The Long Field")
    dialog.locator("[data-match-search]").click()
    expect(dialog.locator(".m31-result-btn")).not_to_have_count(0)


def test_set_up_guides_each_step_with_one_action_and_signs_in_on_the_way(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["series"][900002] = {"managed": True}
    server = signed_in(downstream, tmp_path, page, config)
    searchable_services(server)
    state = page.request.get(f"{server.url}/api/state").json()
    state["authentication"]["ATVP"] = {**state["authentication"].get("ATVP", {}), "needs_user_action": True}
    page.route(re.compile(r"/api/state$"), lambda route: route.fulfill(json=state))
    page.goto(f"{server.url}/#/series/900002")
    dialog = edit_listing(page)
    sign_in = dialog.locator('[data-match-signin="ATVP"]')
    expect(sign_in).to_be_visible()
    expect(dialog.locator("[data-match-search]")).to_be_disabled()
    expect(dialog.locator("[data-match-check]")).to_be_disabled()
    sign_in.click()
    sheet = page.get_by_role("dialog")
    sheet.get_by_label(SIGN_IN_PROMPT).fill("654321")
    state["authentication"]["ATVP"]["needs_user_action"] = False  # signed in, as the server then says
    sheet.get_by_role("button", name="Send").click()
    expect(page).to_have_url(re.compile(r"#/series/900002/setup$"), timeout=5_000)
    dialog = page.locator("dialog.match-panel[open]")
    expect(dialog.get_by_role("heading", name=re.compile("Apple TV"))).to_be_visible()
    dialog.get_by_label("Listing URL or ID", exact=True).fill(SERIES[1][3])
    dialog.locator("[data-match-check]").click()
    expect(dialog.locator(".m31-good")).to_be_visible()
    dialog.locator("[data-match-suggest]").click()
    expect(dialog).to_contain_text("S1 → S2")
    save_match(page)
    wait_until(lambda: server.config()["series"][900002].get("sources"))
    assert server.config()["series"][900002]["sources"][0]["season_map"] == {1: 2}


def test_an_answer_to_a_form_edited_since_is_dropped(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    checks, searches = held(page, "probe"), held(page, r"series/search")
    page.goto(f"{server.url}/#/series/900001/setup")
    dialog = edit_listing(page)
    dialog.locator("[data-match-check]").click()  # the page as saved
    dialog.get_by_label("Listing URL or ID", exact=True).fill(PASTED_TITLE)  # then another page
    until(page, lambda: checks)
    checks[0].fulfill(response=checks[0].fetch())
    expect(dialog.locator("[data-match-check]:not([aria-busy])")).to_be_visible()
    expect(dialog.locator(".m31-good")).to_have_count(0)  # stale check answer dropped
    dialog.get_by_label("Listing URL or ID", exact=True).fill("h")
    dialog.locator("[data-match-search]").click()
    dialog.get_by_label("Listing URL or ID", exact=True).fill("harbor")
    until(page, lambda: searches)
    searches[0].fulfill(response=searches[0].fetch())
    expect(dialog.locator("[data-match-search]:not([aria-busy])")).to_be_visible()
    expect(dialog.locator(".m31-result-btn")).to_have_count(0)


def test_a_form_changed_while_it_is_checked_or_searched_can_be_asked_about_again(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    checks, searches = held(page, "probe"), held(page, r"series/search")
    page.goto(f"{server.url}/#/series/900001/setup")
    dialog = edit_listing(page)
    dialog.locator("[data-match-check]").click()
    until(page, lambda: checks)
    dialog.get_by_label("Listing URL or ID", exact=True).fill("harbor")  # the check not yet answered
    dialog.locator("[data-match-search]").click()
    until(page, lambda: searches)  # asked: the check given up does not hold it back
    dialog.get_by_label("Listing URL or ID", exact=True).fill(PASTED_TITLE)  # nor the search given up, the next check
    dialog.locator("[data-match-check]").click()
    expect(dialog.locator(".m31-good")).to_be_visible()
    for route in (*checks, *searches):
        route.fulfill(response=route.fetch())


def test_a_check_answered_after_its_series_was_left_says_nothing(downstream, tmp_path, page):
    server = opened(downstream, tmp_path, page, "/900001")
    checks = held(page, "probe")
    page.locator("[data-check]").click()
    until(page, lambda: checks)
    page.goto(f"{server.url}/#/series/900001/episodes")
    expect(heading(page, "Episodes")).to_be_visible()
    with page.expect_response(re.compile(r"/api/probe$")):
        checks[0].fulfill(status=502, body="Apple TV+ didn't answer", content_type="text/plain")
    page.wait_for_timeout(200)
    expect(page.locator("#live")).not_to_contain_text("Check Failed")


def press_episodes_download(page: Page) -> None:
    page.get_by_role("checkbox").first.check()  # on disk: replaced once confirmed
    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Replace 1 Episode").click()
    page.get_by_role("alertdialog").get_by_role("button", name="Replace").click()


@pytest.mark.parametrize(
    "status, body",
    [
        (429, "Too many downloads requested at once: wait for some to finish"),
        (200, json.dumps({"running": True, "outcome": "queued", "job_id": "late"})),
    ],
    ids=["refused", "queued"],
)
@pytest.mark.parametrize(
    "view, failing, press",
    [  # each way Detail and Episodes download, all through download() (#500)
        pytest.param("", False, download_missing_batch, id="detail"),
        pytest.param("", False, lambda page: download_episode(page, 1004), id="detail-row"),
        pytest.param("", True, lambda page: page.locator("[data-retry-all]").click(), id="retry"),
        pytest.param("/episodes", False, press_episodes_download, id="episodes"),
    ],
)
def test_a_download_answered_after_its_series_was_left_says_nothing(
    downstream, tmp_path, page, view, failing, press, status, body
):
    if failing:
        ran(tmp_path, "failed", 3)
    opened(downstream, tmp_path, page, f"/900001{view}")
    answer = {
        "status": status,
        "body": body,
        "content_type": "text/plain" if status >= 400 else "application/json",
    }
    asked: list[Route] = []  # the first held until the screen is left; any next ones answered alike
    page.route(
        re.compile(r"/api/ui/download$"),
        lambda route: route.fulfill(**answer) if asked else asked.append(route),
    )
    press(page)
    until(page, lambda: asked)
    page.evaluate("location.hash = '#/downloads'")  # left before the server answers
    expect(heading(page, "Downloads")).to_be_visible()
    expect(page.locator("main .sk")).to_have_count(0)
    page.wait_for_timeout(200)  # anything the new screen says of itself, said
    shown, said = (
        page.locator("main").inner_html(),
        page.locator("#live").text_content(),
    )
    with page.expect_response(re.compile(r"/api/ui/download$")):
        asked[0].fulfill(**answer)
    page.wait_for_timeout(300)
    assert page.locator("#live").text_content() == said
    assert page.locator("main").inner_html() == shown


# say()'s 50 ms timers held until release() runs them, so the screen can change between a say and its words being read
HOLD_SAY = """() => {
  const held = window.held = new Map(), set = window.setTimeout, clear = window.clearTimeout;
  let n = 0;
  window.setTimeout = (fn, ms, ...args) => ms === 50 ? (held.set(--n, () => fn(...args)), n) : set(fn, ms, ...args);
  window.clearTimeout = id => held.delete(id) || clear(id);
  window.release = () => { held.forEach(fn => fn()); held.clear(); };
}"""


@pytest.mark.parametrize(
    "status, body, words",
    [
        (
            429,
            "Too many downloads requested at once: wait for some to finish",
            "Too many",
        ),
        (
            200,
            json.dumps({"running": True, "outcome": "queued", "job_id": "late"}),
            "queued",
        ),
    ],
    ids=["refused", "queued"],
)
def test_a_download_answered_as_its_series_is_left_says_nothing_on_the_next(
    downstream, tmp_path, page, status, body, words
):
    opened(downstream, tmp_path, page, "/900001")
    asked: list[Route] = []
    page.route(re.compile(r"/api/ui/download$"), lambda route: asked.append(route))
    download_missing_batch(page)
    until(page, lambda: asked)
    page.evaluate(HOLD_SAY)
    asked[0].fulfill(
        status=status,
        body=body,
        content_type="text/plain" if status >= 400 else "application/json",
    )
    page.wait_for_function("() => window.held.size")  # answered on its own screen: its words wait their 50 ms
    page.evaluate("location.hash = '#/downloads'")  # left within them
    expect(heading(page, "Downloads")).to_be_visible()
    expect(page.locator("main .sk")).to_have_count(0)
    page.evaluate("release()")
    assert words not in page.locator("#live").text_content()


def test_search_and_check_take_turns(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    checks, searches = held(page, "probe"), held(page, r"series/search")
    page.goto(f"{server.url}/#/series/900001/setup")
    dialog = edit_listing(page)
    dialog.locator("[data-match-check]").click()
    expect(dialog.locator("[data-match-search]")).to_be_disabled()
    expect(dialog.locator("[data-match-search]")).not_to_have_attribute("aria-busy", "true")  # not while it checks
    until(page, lambda: checks)
    checks[0].fulfill(response=checks[0].fetch())
    expect(dialog.locator(".m31-good")).to_be_visible()
    dialog.get_by_label("Listing URL or ID", exact=True).fill(PASTED_TITLE)
    dialog.locator("[data-match-search]").click()
    expect(dialog.locator("[data-match-check]")).to_be_disabled()
    expect(dialog.locator("[data-match-check]")).not_to_have_attribute(
        "aria-busy", "true"
    )  # nor checks while it searches
    until(page, lambda: searches)
    searches[0].fulfill(response=searches[0].fetch())


def retry_series(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    # The last attempt mapped S01E04 to S02E04. Both must actually be listed.
    server.downloader.titles_by_source[("ATVP", SERIES[0][3])] = [
        {
            "type": "episode",
            "season": season,
            "number": number,
            "name": f"Episode {number}",
            "series_title": SERIES[0][2],
            "availability": {"access": "granted"},
        }
        for season, number in [(1, 1), (1, 2), (1, 3), (1, 4), (2, 4)]
    ]
    page.goto(f"{server.url}/#/series/900001")
    return server


def test_retry_repeats_the_numbering_of_the_attempt_it_retries(downstream, tmp_path, page):
    ran(tmp_path, "failed", 3, numbering={"season_map": {"1": 2}})  # the last attempt was given the service's numbering
    server = retry_series(downstream, tmp_path, page)
    expect(on_screen(page, "Last 3 Downloads Failed")).to_be_visible()
    head, banner = (
        page.locator(".detail-head").bounding_box(),
        page.locator(".banner").bounding_box(),
    )
    assert banner["y"] >= head["y"] + head["height"]  # below the compact detail header
    download_episode(page, 1004)
    wait_until(lambda: jobs_for(server, "S02E04"), 10)


def test_retrying_every_missing_episode_retries_each_as_it_was_asked(downstream, tmp_path, page):
    ran(tmp_path, "failed", 3, numbering={"season_map": {"1": 2}})  # S01E04's own numbering; S01E03 was never tried
    server = retry_series(downstream, tmp_path, page)
    with page.expect_request(re.compile(r"/api/ui/download$")) as asked:
        page.locator("[data-retry-all]").click()
    assert asked.value.post_data_json["episodeIds"] == [1003, 1004]  # one request, not one per episode (#108)
    wait_until(lambda: server.downloader.jobs, 15)
    for job in list(server.downloader.jobs.values()):  # one job: its episodes go one after the other
        job["status"] = "cancelled"
    wait_until(lambda: jobs_for(server, "S02E04") and jobs_for(server, "S01E03"), 15)
    assert not jobs_for(server, "S02E03")


def test_a_refused_retry_queues_none_of_its_episodes_and_says_why(downstream, tmp_path, page):
    ran(tmp_path, "failed", 3)
    opened(downstream, tmp_path, page, "/900001")
    asked = []

    def answer(route: Route):  # the server has no room: the one request for every episode is refused whole
        asked.append(route.request.post_data_json)
        route.fulfill(status=429, body="Too many downloads requested at once", content_type="text/plain")

    page.route(re.compile(r"/api/ui/download$"), answer)
    page.locator("[data-retry-all]").click()
    expect(on_screen(page, "Too many downloads requested at once")).to_be_visible()
    expect(page.locator("#live")).to_have_text("Too many downloads requested at once")
    assert [body["episodeIds"] for body in asked] == [[1003, 1004]]


def test_what_the_server_sends_is_drawn_as_text(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)

    def marked(state: dict) -> dict:
        airing(iso(NOW + timedelta(days=2)), year=MARKUP)(state)
        state["config"]["series"]["900001"]["release_time"] = MARKUP
        return state

    changed(page, "state", marked)
    changed(page, r"series/1/episodes", lambda eps: [{**e, "runtime": MARKUP} for e in eps])
    page.route(
        re.compile(r"/api/probe$"),
        lambda route: route.fulfill(
            json={
                "titles": [{"key": "S01E01", "part": 1, "name": "Episode 1"}],
                "series": "Harbor Lights",
                "count": 1,
                "seasons": [1],
                "season_map": {MARKUP: MARKUP},
                "checked": iso(NOW),
            }
        ),
    )
    live = stream(page)
    page.goto(f"{server.url}/#/")
    expect(page.locator("[data-home-hero]")).to_contain_text("Upcoming")  # its release time
    expect(page.locator(".pwned")).to_have_count(0)
    until(page, lambda: live)
    live[0].fulfill(**sse([card(live={"progress": MARKUP})]))
    expect(page.locator("[data-home-hero]")).to_contain_text("Downloading")  # its progress
    expect(page.locator(".pwned")).to_have_count(0)
    page.goto(f"{server.url}/#/series/900001")
    expect(
        page.locator('[data-episode-row="1003"] .ring')
    ).to_be_attached()  # the year, the runtimes, the ring, the next release
    expect(page.locator('[data-episode-row="1005"]')).to_contain_text("S01E05")
    expect(page.locator(".pwned")).to_have_count(0)
    page.goto(f"{server.url}/#/series/900001/setup")
    dialog = edit_listing(page)
    dialog.locator("[data-match-check]").click()
    expect(dialog.locator(".m31-good")).to_be_visible()
    expect(page.locator(".pwned")).to_have_count(0)


def test_new_listing_has_its_own_numbering_and_keeps_series_overrides(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["series"][900001].update(
        season_map={1: 3}, release_day=-1, release_time="21:00", release_zone="Europe/Paris"
    )
    server = opened(downstream, tmp_path, page, "/900001/setup", config)
    dialog = edit_listing(page)
    dialog.get_by_label("Listing URL or ID", exact=True).fill(PASTED_TITLE)
    with page.expect_request(
        re.compile(r"/api/probe$")
    ) as check:  # checked as it will be saved: a map it needs is then suggested
        dialog.locator("[data-match-check]").click()
    assert check.value.post_data_json["show"]["season_map"] == {}
    expect(dialog.locator(".m31-good")).to_have_text("Season 1 · 4 episodes")
    save_match(page)
    wait_until(lambda: server.config()["series"][900001].get("sources"))
    saved = server.config()["series"][900001]
    assert not saved["sources"][0].get("season_map")
    assert saved["sources"][0]["title"] == PASTED_TITLE
    assert (saved["release_day"], saved["release_time"], saved["release_zone"]) == (-1, "21:00", "Europe/Paris")


def test_accepting_numbering_keeps_the_order_of_episode_numbering_it_did_not_show(downstream, tmp_path, page):
    config = configured(
        tmp_path
    )  # an episode set by hand for the DVD order stays as it is: its order stays the one to check
    config["series"][900002] = {
        "service": "ATVP",
        "title": SERIES[1][3],
        "season_map": {1: 3},
        "episode_map": {"S01E03": "S01E07"},
        "sonarr_order": "dvd",
        "since": (NOW - timedelta(days=60)).isoformat(),
    }
    server = opened(downstream, tmp_path, page, "/900002/setup", config)
    dialog = edit_listing(page)
    dialog.locator("[data-match-check]").click()
    expect(dialog.locator(".m31-good")).to_be_visible()
    dialog.locator("[data-match-suggest]").click()
    save_match(page)
    wait_until(lambda: server.config()["series"][900002].get("sources"))
    assert server.config()["series"][900002]["sources"][0]["season_map"] == {1: 2}
    assert server.config()["series"][900002]["sonarr_order"] == "dvd"
    assert server.web.sonarr_sync.order_changed(
        server.config()["series"][900002], server.sonarr.series(2)
    )  # still held


def test_an_older_state_never_replaces_a_newer_one(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    older = held(page, "state")
    page.goto(f"{server.url}/#/series")
    until(page, lambda: older)
    page.goto(f"{server.url}/#/series/900001")
    expect(page.locator("[data-batch-missing]")).to_be_visible()  # drawn from the newer answer
    response = older[0].fetch()
    with page.expect_response(re.compile(r"/api/state$")):
        older[0].fulfill(response=response, json=airing(None, title="Stale Lights")(response.json()))
    page.wait_for_timeout(200)
    page.unroute(re.compile(r"/api/state(\?.*)?$"))
    page.route(re.compile(r"/api/state$"), lambda route: None)  # from now on the screens draw from what they have
    page.goto(f"{server.url}/#/series/900001/episodes")
    expect(page.locator(".eptop .back")).to_have_text("Harbor Lights")


@pytest.mark.parametrize(
    "where, missing",
    [
        (
            "",
            lambda page: expect(page.locator("[data-batch-missing]")).to_have_text("Missing (2)"),
        ),
        (
            "/episodes",
            lambda page: expect(page.locator('input[data-kind="miss"]')).to_have_count(2),
        ),
    ],
    ids=["series", "episodes"],
)
def test_an_older_episode_list_never_replaces_a_newer_one(downstream, tmp_path, page, where, missing):
    server = signed_in(downstream, tmp_path, page)
    live, first = stream(page), held(page, r"series/1/episodes")
    page.goto(f"{server.url}/#/series/900001{where}")
    until(page, lambda: live and first)
    live[0].fulfill(**sse([card()], []))  # a run of the series ends: its list is read again
    missing(page)
    response = first[0].fetch()
    with page.expect_response(re.compile(r"/api/series/1/episodes$")):
        first[0].fulfill(
            response=response, json=[{**e, "hasFile": True} for e in response.json()]
        )  # the first list, answered last
    page.wait_for_timeout(200)
    missing(page)


def test_the_feature_shows_the_next_episode_of_its_own_series(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["series"][900002] = {
        "service": "ATVP",
        "title": SERIES[1][3],
        "since": (NOW - timedelta(days=60)).isoformat(),
    }
    server = signed_in(downstream, tmp_path, page, config)
    page.clock.install(time=NOW)
    changed(
        page,
        "state",
        lambda state: airing(iso(NOW + timedelta(days=2)), 900002)(airing(iso(NOW + timedelta(minutes=30)))(state)),
    )
    live, harbor = stream(page), held(page, r"series/1/episodes")
    page.goto(f"{server.url}/#/")
    expect(page.locator("[data-home-hero]")).to_contain_text("Harbor Lights")
    until(page, lambda: live and harbor)
    page.clock.fast_forward("01:00:00")  # Harbor Lights' episode is out: The Long Field's comes next
    live[0].fulfill(**sse([]))
    expect(page.locator("[data-home-hero]")).to_contain_text("The Long Field")
    expect(page.locator("[data-home-hero]")).to_contain_text("S01E05 · Episode 5")
    response = harbor[0].fetch()
    with page.expect_response(re.compile(r"/api/series/1/episodes$")):
        harbor[0].fulfill(
            response=response,
            json=[{**e, "title": "Harbor Lights' Own"} for e in response.json()],
        )
    page.wait_for_timeout(200)
    expect(page.locator("[data-home-hero]")).not_to_contain_text("Harbor Lights' Own")


def test_the_feature_asks_for_its_next_episode_once(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    changed(page, "state", airing(iso(NOW + timedelta(days=7))))
    asked = []
    page.on(
        "request",
        lambda request: re.search(r"/api/series/1/episodes$", request.url) and asked.append(request.url),
    )
    page.goto(f"{server.url}/#/")
    expect(page.locator("[data-home-hero]")).to_contain_text("S01E05 · Episode 5")
    page.goto(f"{server.url}/#/series/900002")
    expect(heading(page, "The Long Field")).to_be_visible()
    page.goto(f"{server.url}/#/")
    expect(page.locator("[data-home-hero]")).to_contain_text("S01E05 · Episode 5")
    assert len(asked) == 1


def test_the_library_finds_a_series_by_its_other_titles_and_says_when_none_match(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    changed(page, "state", airing(None, altTitles=["Les Phares"]))
    page.goto(f"{server.url}/#/series")
    box = page.get_by_role("searchbox", name="Filter TV Shows")
    box.fill("phares")
    expect(page.locator('.lib-tile[data-item-key="900001"]')).to_be_visible()
    box.fill("nothing like it")
    expect(page.locator("#live")).to_have_text("No Results for “nothing like it”")


def test_a_failure_shown_goes_once_a_download_of_the_series_succeeds(downstream, tmp_path, page):
    ran(tmp_path, "failed", 3)
    server = signed_in(downstream, tmp_path, page)
    live = stream(page)
    page.goto(f"{server.url}/#/series")
    expect(page.locator('.lib-tile[data-item-key="900001"]')).to_contain_text("Failing")
    page.goto(f"{server.url}/#/series/900001")
    expect(on_screen(page, "Last 3 Downloads Failed")).to_be_visible()
    ran(tmp_path, "downloaded", after=10)  # then a download of it succeeds
    until(page, lambda: live)
    live[0].fulfill(**sse([card(1004)], []))
    expect(on_screen(page, "Last 3 Downloads Failed")).to_have_count(0)
    expect(page.locator("[data-retry-all]")).to_have_count(0)
    expect(page.locator("[data-batch-missing]")).to_have_text("Missing (2)")


@MELBOURNE
def test_next_is_the_earliest_episode_to_come_of_season_1_and_up(downstream, tmp_path, page):
    year = NOW.year
    page.clock.set_fixed_time(datetime(year, 12, 20, 10, tzinfo=MEL))
    eps = [
        ep(0, 1, f"{year}-12-25T09:00:00Z"),
        ep(1, 1, f"{year}-12-01T09:00:00Z", True),
        ep(1, 2, f"{year + 1}-02-01T09:00:00Z"),
        ep(1, 3, f"{year + 1}-01-05T09:00:00Z"),
    ]  # Sonarr lists them by number: the special and S01E02 come first
    server = signed_in(downstream, tmp_path, page)
    changed(page, "state", airing(f"{year}-12-25T09:00:00Z"))
    page.route(re.compile(r"/api/series/1/episodes$"), lambda route: route.fulfill(json=eps))
    page.goto(f"{server.url}/#/")
    expect(page.locator("[data-home-hero]")).to_contain_text("S01E03 · Episode 3")
    page.goto(f"{server.url}/#/series/900001")
    weekday = datetime(year + 1, 1, 5).strftime("%a")
    expect(page.locator('[data-episode-row="5103"]')).to_contain_text(f"{weekday} 5 Jan {year + 1} · 20:00")


def test_a_save_that_ends_after_leaving_does_not_bring_its_screen_back(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    saves = held(page, "ui/config")
    page.goto(f"{server.url}/#/series/900001/setup")
    edit_listing(page)
    save_match(page)
    until(page, lambda: saves)
    page.goto(f"{server.url}/#/series")
    expect(heading(page, "Library")).to_be_visible()
    with page.expect_response(re.compile(r"/api/ui/config$")):
        saves[0].fulfill(response=saves[0].fetch())
    page.wait_for_timeout(300)
    assert page.evaluate("location.hash") == "#/series"


def test_a_paused_download_shows_paused_on_every_screen(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    batch = page.request.post(
        f"{server.url}/api/ui/download", data={"episodeIds": [1003, 1004]}, headers=HEADERS
    ).json()["job_id"]
    wait_until(lambda: server.downloader.jobs, 10)
    assert page.request.post(f"{server.url}/api/jobs/{batch}/pause", headers=HEADERS).ok
    for job in server.downloader.jobs.values():  # S01E03 fails; S01E04 waits behind the pause
        job.update(input_prompt=None, status="failed")
    wait_until(lambda: not server.web.sonarr_sync.EpisodeRun.active, 10)
    page.goto(f"{server.url}/#/series")
    expect(page.locator('.lib-tile[data-item-key="900001"]')).to_contain_text("Paused")
    page.goto(f"{server.url}/#/series/900001")
    expect(page.locator('[data-episode-row="1004"] .ep-state')).to_have_text("Paused")
    expect(page.locator('[data-ep-pick="1004"]')).to_have_count(0)
    page.goto(f"{server.url}/#/series/900001/episodes")
    expect(page.locator('input[data-kind="miss"]')).to_have_count(1)  # S01E03 alone


def test_a_download_shows_its_question_its_queue_and_its_progress(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    assert page.request.post(f"{server.url}/api/ui/download", data={"episodeIds": [1003, 1004]}, headers=HEADERS).ok
    page.goto(f"{server.url}/#/series")
    tile = page.locator('.lib-tile[data-item-key="900001"]')
    expect(tile).to_contain_text("Question")
    page.goto(f"{server.url}/#/")
    expect(page.locator("[data-home-hero]")).to_contain_text("Needs your answer")
    page.goto(f"{server.url}/#/series/900001")
    expect(page.locator('[data-episode-row="1003"]')).to_contain_text("Needs your answer")
    expect(page.locator('[data-episode-row="1004"] .ep-state')).to_have_text("Queued")  # behind S01E03
    run = next(c for c in page.request.get(f"{server.url}/api/runs?live=1").json() if c.get("prompt"))
    assert page.request.post(
        f"{server.url}/api/runs/{run['id']}/input",
        data={"response": "123456"},
        headers=HEADERS,
    ).ok
    expect(page.get_by_role("img", name="Downloading 10%")).to_be_visible()
    page.goto(f"{server.url}/#/series")
    expect(tile).to_contain_text("Downloading · 10%")
    page.goto(f"{server.url}/#/")
    expect(page.locator("[data-home-hero]")).to_contain_text("Downloading · 10%")


def test_a_download_just_started_is_queued_not_finishing(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    live = stream(page)
    page.goto(f"{server.url}/#/series")
    until(page, lambda: live)
    live[0].fulfill(**sse([card(step="queued", live={})]))
    expect(page.locator('.lib-tile[data-item-key="900001"]')).to_contain_text("Queued")
    page.goto(f"{server.url}/#/series/900001")
    expect(page.locator('[data-episode-row="1003"] .ep-state')).to_have_text("Queued")


def test_what_is_missing_is_what_the_server_counts(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    gone, coming = iso(NOW - timedelta(days=5)), iso(NOW + timedelta(days=5))
    eps = [
        ep(0, 1, gone),
        ep(1, 1, gone, True, file={"height": None, "size": 0}),
        ep(1, 2, gone),
        ep(1, 3, gone, monitored=False),
        ep(1, 4, coming),
    ]
    page.route(re.compile(r"/api/series/1/episodes$"), lambda route: route.fulfill(json=eps))
    page.goto(f"{server.url}/#/series/900001")
    expect(page.locator("[data-batch-missing]")).to_have_text(
        "Missing (1)"
    )  # S01E02: not the special, nor one not monitored
    page.goto(f"{server.url}/#/series/900001/episodes")
    expect(heading(page, "Specials")).to_be_visible()
    expect(page.locator('[data-ep="5101"]')).to_contain_text("On disk")  # a file Sonarr has not measured yet
    expect(page.locator('input[data-kind="miss"]')).to_have_count(
        3
    )  # the special, S01E02 and S01E03 can still be picked


def test_a_check_that_finds_no_episodes_says_so(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    replace(
        page,
        "probe",
        body=json.dumps(
            {
                "titles": [],
                "series": "Harbor Lights",
                "count": 0,
                "seasons": [],
                "season_map": {},
                "checked": iso(NOW),
            }
        ),
    )
    page.goto(f"{server.url}/#/series/900001/setup")
    dialog = edit_listing(page)
    dialog.locator("[data-match-check]").click()
    expect(dialog.locator(".m31-good")).to_have_text("No episodes found")
    expect(dialog.locator("[data-match-review]")).to_be_visible()


def test_the_service_sheet_says_why_downloader_lists_none(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    down = "Downloader didn't answer: connection refused"
    changed(page, "state", lambda state: {**state, "services": [], "downloader_error": down})
    page.goto(f"{server.url}/#/series/900002")
    available = page.get_by_role("region", name="Available Services")
    expect(available.get_by_role("alert")).to_contain_text(down)
    page.wait_for_function(SETTLED)
    assert_accessible(page)


def test_a_series_says_when_sonarr_lists_no_episodes_or_none_has_aired(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    answers = [[], [ep(1, 1, iso(NOW + timedelta(days=3)))]]
    page.route(
        re.compile(r"/api/series/1/episodes$"),
        lambda route: route.fulfill(json=answers.pop(0) if len(answers) > 1 else answers[0]),
    )
    page.goto(f"{server.url}/#/series/900001")
    expect(on_screen(page, "No Episodes in Sonarr")).to_be_visible()
    page.reload()
    expect(page.locator("[data-batch-missing]")).to_have_text("Missing (0)")
    expect(page.locator("[data-batch-missing]")).to_be_disabled()
    expect(page.locator('[data-episode-row="5101"]')).to_be_visible()
    expect(page.locator('[data-episode-row="5101"]')).not_to_contain_text("Missing")


@MELBOURNE
def test_a_release_time_already_gone_is_not_coming_up(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["series"][900001].update(release_day=-2, release_time="21:00")  # out two days before it airs
    server = signed_in(downstream, tmp_path, page, config)
    page.clock.set_fixed_time(NOW)
    changed(page, "state", airing(iso(NOW + timedelta(days=1))))  # it airs tomorrow: out yesterday
    page.goto(f"{server.url}/#/series")
    tile = page.locator('.lib-tile[data-item-key="900001"]')
    expect(tile).to_contain_text("Apple TV+")
    expect(tile).not_to_contain_text("Today")
    page.goto(f"{server.url}/#/")
    expect(page.locator("[data-home-hero]")).not_to_contain_text("Upcoming")


@MELBOURNE
def test_a_release_time_abroad_is_shown_on_this_browser_clock(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["series"][900001].update(release_time="06:00", release_zone="Europe/Paris")
    server = signed_in(downstream, tmp_path, page, config)
    page.clock.set_fixed_time(datetime(2026, 1, 13, 10, tzinfo=MEL))
    changed(page, "state", airing("2026-01-13T20:00:00Z"))  # 21:00 in Paris on the 13th, 07:00 the 14th here
    page.goto(f"{server.url}/#/series")
    # 06:00 in Paris on the 13th is 16:00 here that day, not 06:00 on the 14th
    expect(page.get_by_role("link", name=re.compile("^Harbor Lights"))).to_contain_text("Today 16:00")


@MELBOURNE
def test_a_release_zone_this_browser_cannot_read_is_shown_on_local_time(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["settings"]["timezone"] = "Australia/Melbourne"
    config["series"][900001].update(release_time="06:00", release_zone="Factory")  # typed into config.yaml by hand
    server = signed_in(downstream, tmp_path, page, config)
    page.clock.set_fixed_time(datetime(NOW.year, 12, 31, 10, tzinfo=MEL))
    changed(page, "state", airing(f"{NOW.year + 1}-01-01T09:00:00Z"))
    page.goto(f"{server.url}/#/series")
    expect(page.get_by_role("link", name=re.compile("^Harbor Lights"))).to_contain_text("Tomorrow 06:00")


def test_series_settings_actions_stay_in_reach_through_the_last_override(downstream, tmp_path, screen):
    title = "HarborLights" * 6
    changed(screen, "state", airing(None, title=title))
    opened(downstream, tmp_path, screen, "/900001")
    screen.get_by_role("button", name="Series Settings").click()
    sheet = screen.get_by_role("dialog", name=f"{title} Settings")
    save = sheet.get_by_role("button", name="Save")
    cancel = sheet.get_by_role("button", name="Cancel")
    expect(save).to_be_in_viewport(ratio=1)
    expect(cancel).to_be_in_viewport(ratio=1)
    overrides = sheet.get_by_text("Sonarr Overrides", exact=True)
    last = sheet.get_by_label("Per-Sonarr Overrides")
    expect(last).to_be_hidden()
    overrides.press("Enter")
    screen.keyboard.press("Tab")
    expect(sheet.get_by_role("switch", name="Skip Main Sonarr")).to_be_focused()
    screen.keyboard.press("Tab")
    expect(last).to_be_focused()
    expect(last).to_be_in_viewport(ratio=1)
    expect(save).to_be_in_viewport(ratio=1)
    expect(cancel).to_be_in_viewport(ratio=1)
    cancel.click()
    expect(sheet).not_to_be_visible()


def test_series_settings_keep_edits_when_changing_sections(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "/900001")
    screen.get_by_role("button", name="Series Settings").click()
    sheet = screen.get_by_role("dialog")
    quality = sheet.get_by_label("Quality Priority")
    expect(quality).to_be_in_viewport(ratio=1)
    quality.select_option("off")
    for section, label in (
        ("Release Schedule", "Release Time"),
        ("Broadcast Schedule", "First Episode Date"),
        ("Episode Numbering", "Parts per Episode"),
        ("Naming", "File Name Pattern"),
        ("Service Overrides", "Service Options (--flag value)"),
    ):
        toggle = sheet.get_by_text(section, exact=True)
        field = sheet.get_by_label(label, exact=True)
        expect(field).to_be_hidden()
        toggle.press("Space")
        expect(field).to_be_visible()
        toggle.press("Enter")
        expect(field).to_be_hidden()
    expect(quality).to_have_value("off")


def test_series_settings_save_common_and_sonarr_edits_without_rewriting_other_options(downstream, tmp_path, screen):
    config = rich(tmp_path)
    config["series"][900001].update(
        service_options={"--limit": 3, "--preview": False, "--label": "New  York"},
        sonarr_order="aired",
    )
    server = opened(downstream, tmp_path, screen, "/900001", config)

    def saved():
        return screen.request.get(f"{server.url}/api/ui/config", headers=HEADERS).json()["config"]["series"]["900001"]

    before = saved()
    settings = screen.get_by_role("button", name="Series Settings")
    settings.click()
    sheet = screen.get_by_role("dialog")
    skip = sheet.get_by_role("switch", name="Skip Quality Upgrades")
    skip.check()
    overrides = sheet.get_by_text("Sonarr Overrides", exact=True)
    overrides.click()
    per_sonarr = sheet.get_by_label("Per-Sonarr Overrides")
    changed = {"sonarr-4k": {"off": True, "options": {"--quality": "720"}}}
    per_sonarr.fill(json.dumps(changed))
    overrides.click()
    sheet.get_by_role("button", name="Save").click()
    expect(sheet).not_to_be_visible()
    screen.reload()
    settings.click()
    expect(skip).to_be_checked()
    overrides.click()
    assert json.loads(per_sonarr.input_value()) == changed
    assert saved() == {**before, "skip_upgrades": True, "sonarrs": changed}


def test_series_settings_prevent_edits_during_both_save_requests(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "/900001")
    settings = screen.get_by_role("button", name="Series Settings")
    settings.click()
    sheet = screen.get_by_role("dialog")
    hidden = sheet.get_by_label("Hide from Schedule")
    hidden.check()
    since = sheet.get_by_label("Download Since")
    since.fill("2026-10-01")
    held: list[Route] = []
    screen.route(re.compile(r"/api/(ui/config|hidden)$"), lambda route: held.append(route), times=2)
    since.press("Enter")
    for path in ("/api/ui/config", "/api/hidden"):
        wait_until(lambda: screen.evaluate("1") and held)
        route = held.pop()
        assert route.request.url.endswith(path)
        box = since.bounding_box()
        screen.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        screen.keyboard.type("9")
        expect(since).to_have_value("2026-10-01")
        route.continue_()
    expect(sheet).not_to_be_visible()
    screen.reload()
    settings.click()
    expect(since).to_have_value("2026-10-01")
    expect(hidden).to_be_checked()


def test_series_settings_allow_correction_after_hide_from_schedule_fails(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "/900001")
    settings = screen.get_by_role("button", name="Series Settings")
    settings.click()
    sheet = screen.get_by_role("dialog")
    hidden = sheet.get_by_label("Hide from Schedule")
    skip = sheet.get_by_label("Skip Quality Upgrades")
    hidden.check()
    skip.check()
    sheet.get_by_text("Service Overrides", exact=True).click()
    options = sheet.get_by_label("Service Options")
    options.fill("--region us")
    screen.route("**/api/hidden", lambda route: route.abort(), times=1)
    save = sheet.get_by_role("button", name="Save")
    save.click()
    expect(sheet.get_by_role("alert")).to_contain_text("Hide from Schedule failed")
    expect(hidden).to_be_focused()
    expect(hidden).to_be_checked()
    skip.uncheck()
    options.fill("--region us\n--limit 3")
    save.click()
    expect(sheet).not_to_be_visible()
    screen.reload()
    settings.click()
    expect(hidden).to_be_checked()
    expect(skip).not_to_be_checked()
    sheet.get_by_text("Service Overrides", exact=True).click()
    assert set(options.input_value().splitlines()) == {"--region us", "--limit 3"}


def test_editing_one_service_option_keeps_the_other_flags_intact(downstream, tmp_path, screen):
    config = configured(tmp_path)
    flags = {"--limit": 3, "--preview": False, "--label": "New  York", "--other": "Los  Angeles"}
    config["series"][900001]["service_options"] = flags
    server = opened(downstream, tmp_path, screen, "/900001", config)
    screen.get_by_role("button", name="Series Settings").click()
    sheet = screen.get_by_role("dialog")
    sheet.get_by_text("Service Overrides", exact=True).click()
    options = sheet.get_by_label("Service Options")
    options.fill(options.input_value().replace("New  York", "New York") + "\n--region us")
    sheet.get_by_role("button", name="Save").click()
    expect(sheet).not_to_be_visible()
    saved = screen.request.get(f"{server.url}/api/ui/config", headers=HEADERS).json()["config"]
    assert saved["series"]["900001"]["service_options"] == {**flags, "--label": "New York", "--region": "us"}


@pytest.mark.parametrize(
    ("section", "label", "invalid", "correction"),
    [
        ("Sonarr Overrides", "Per-Sonarr Overrides (JSON)", "{", "{}"),
        ("Sonarr Overrides", "Per-Sonarr Overrides (JSON)", "[]", "{}"),
        ("Release Schedule", "Release Day Offset", "-15", "-14"),
        ("Release Schedule", "Release Time Zone", "Mars/Olympus", "Europe/Paris"),
        pytest.param("Audio & Subtitles", "Accepted Audio Languages", "x-" * 1500, "fr", id="long-server-error"),
        ("Audio & Subtitles", "Preferred Audio Language", "all", "fr"),
        ("Audio & Subtitles", "Accepted Subtitles", "best", "en"),
        ("Service Overrides", "Service Options (--flag value)", "missing-dashes", "--region us"),
    ],
)
def test_series_settings_reveal_the_field_to_correct(downstream, tmp_path, screen, section, label, invalid, correction):
    opened(downstream, tmp_path, screen, "/900001")
    screen.get_by_role("button", name="Series Settings").click()
    sheet = screen.get_by_role("dialog")
    sheet.get_by_label("Quality Priority").select_option("off")
    sheet.get_by_label("Download Since").fill("2026-10-01")
    toggle = sheet.get_by_text(section, exact=True)
    field = sheet.get_by_label(label, exact=True)
    toggle.click()
    field.fill(invalid)
    toggle.click()
    save = sheet.get_by_role("button", name="Save")
    save.click()
    alert = sheet.get_by_role("alert")
    expect(alert).to_be_in_viewport(ratio=1)
    expect(field).to_have_accessible_description(alert.inner_text())
    expect(field).to_be_focused()
    expect(field).to_be_in_viewport(ratio=1)
    expect(field).to_have_value(invalid)
    expect(save).to_be_in_viewport(ratio=1)
    field.fill(correction)
    expect(alert).to_have_count(0)
    save.click()
    expect(sheet).not_to_be_visible()


@pytest.mark.parametrize(
    ("label", "value", "saved"),
    [
        ("First Episode Code", "S02E03", "S02E03"),
        ("Cadence", "daily", "daily"),
        ("Episodes per Evening", "2", "2"),
        ("Minutes Between Episodes", "45", "45"),
        ("Days (mon, tue...)", "MON, Thursday 6", "mon, thu, sun"),
    ],
)
def test_series_settings_keep_a_partial_broadcast_until_date_and_time_are_set(
    downstream, tmp_path, screen, label, value, saved
):
    opened(downstream, tmp_path, screen, "/900001")
    settings = screen.get_by_role("button", name="Series Settings")
    settings.click()
    sheet = screen.get_by_role("dialog")
    broadcast = sheet.get_by_text("Broadcast Schedule", exact=True)
    broadcast.click()
    field = sheet.get_by_label(label, exact=True)
    if label == "Cadence":
        field.select_option(value)
    else:
        field.fill(value)
    save = sheet.get_by_role("button", name="Save")
    for required, correction in (("First Episode Date", "2026-10-01"), ("Broadcast Time", "20:30")):
        broadcast.click()
        save.click()
        expect(sheet.get_by_label(required)).to_be_focused()
        expect(field).to_have_value(value)
        sheet.get_by_label(required).fill(correction)
    save.click()
    expect(sheet).not_to_be_visible()
    screen.reload()
    settings.click()
    broadcast.click()
    expect(field).to_have_value(saved)


def test_series_settings_reject_invalid_days_and_allow_clearing_a_broadcast(downstream, tmp_path, screen):
    config = configured(tmp_path)
    config["series"][900001]["broadcast"] = {
        "start": "2026-10-01",
        "time": "20:30",
        "days": [3],
        "from": "S02E03",
        "per_evening": 2,
        "gap": 45,
    }
    server = opened(downstream, tmp_path, screen, "/900001", config)
    screen.get_by_role("button", name="Series Settings").click()
    sheet = screen.get_by_role("dialog")
    broadcast = sheet.get_by_text("Broadcast Schedule", exact=True)
    broadcast.click()
    days = sheet.get_by_label("Days (mon, tue...)")
    save = sheet.get_by_role("button", name="Save")
    for invalid in ("mon, 7", "monkey"):
        days.fill(invalid)
        broadcast.click()
        save.click()
        expect(days).to_be_focused()
        expect(days).to_have_value(invalid)
    for label in ("First Episode Date", "Broadcast Time", "Days (mon, tue...)"):
        sheet.get_by_label(label).fill("")
    save.click()
    expect(sheet).not_to_be_visible()
    saved = screen.request.get(f"{server.url}/api/ui/config", headers=HEADERS).json()["config"]
    assert "broadcast" not in saved["series"]["900001"]


def test_series_settings_focus_the_missing_broadcast_time_instead_of_the_entered_date(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "/900001")
    screen.get_by_role("button", name="Series Settings").click()
    sheet = screen.get_by_role("dialog")
    broadcast = sheet.get_by_text("Broadcast Schedule", exact=True)
    broadcast.click()
    sheet.get_by_label("First Episode Date").fill("2026-10-01")
    broadcast.click()
    sheet.get_by_role("button", name="Save").click()
    expect(sheet.get_by_label("Broadcast Time")).to_be_focused()
    expect(sheet.get_by_label("First Episode Date")).to_have_value("2026-10-01")


@pytest.mark.parametrize(
    ("label", "invalid", "correction"),
    [
        ("Broadcast Time", "8pm", "20:39"),
        ("First Episode Date", "2026-02-30", "20261001"),
        ("First Episode Code", "1x2", "s2e3"),
    ],
)
def test_series_settings_reveal_a_rejected_broadcast_from_a_deep_override(
    downstream, tmp_path, screen, label, invalid, correction
):
    server = opened(downstream, tmp_path, screen, "/900001", rich(tmp_path))
    screen.get_by_role("button", name="Series Settings").click()
    sheet = screen.get_by_role("dialog")
    broadcast = sheet.get_by_text("Broadcast Schedule", exact=True)
    broadcast.click()
    sheet.get_by_label("First Episode Date").fill("2026-10-01")
    sheet.get_by_label("Broadcast Time").fill("20:39")
    field = sheet.get_by_label(label, exact=True)
    field.fill(invalid)
    broadcast.click()
    sheet.get_by_text("Episode Numbering", exact=True).click()
    sheet.get_by_text("Sonarr Overrides", exact=True).click()
    overrides = {"sonarr-4k": {"off": True}}
    sheet.get_by_label("Per-Sonarr Overrides").fill(json.dumps(overrides))
    save = sheet.get_by_role("button", name="Save")
    save.click()

    alert = sheet.get_by_role("alert")
    expect(alert).to_be_visible()
    expect(field).to_be_in_viewport(ratio=1)
    expect(field).to_be_focused()
    expect(field).to_have_value(invalid)
    expect(field).to_have_attribute("aria-invalid", "true")
    expect(field).to_have_accessible_description(alert.inner_text())
    expect(alert).to_be_in_viewport(ratio=1)
    field.fill(correction)
    expect(alert).to_have_count(0)
    expect(field).not_to_have_attribute("aria-invalid", "true")
    expect(field).to_have_accessible_description("")
    save.click()
    expect(sheet).not_to_be_visible()
    saved = screen.request.get(f"{server.url}/api/ui/config", headers=HEADERS).json()["config"]["series"]["900001"]
    assert saved["broadcast"]["start"] == "2026-10-01"
    assert saved["broadcast"]["time"] == "20:39"
    assert saved["broadcast"]["from"] == ("S2E3" if label == "First Episode Code" else "S01E01")
    assert saved["sonarrs"] == overrides


def test_series_settings_reveal_an_empty_custom_priority(downstream, tmp_path, screen):
    config = configured(tmp_path)
    flags = {"--quality": 720, "--tag": "New  York", "--sub-track-name-template": " {name} ", "--sub-format": ""}
    config["series"][900001]["options"] = flags
    server = opened(downstream, tmp_path, screen, "/900001", config)
    screen.get_by_role("button", name="Series Settings").click()
    sheet = screen.get_by_role("dialog")
    options = sheet.get_by_text("Download Options", exact=True)
    options.click()
    sheet.get_by_label("Range Priority", exact=True).select_option("custom")
    options.click()
    sheet.get_by_role("button", name="Save").click()
    expect(sheet.get_by_role("alert")).to_contain_text("Range Priority needs a value")
    expect(sheet.get_by_label("Range Priority value")).to_be_focused()
    sheet.get_by_label("Range Priority", exact=True).select_option("clear")
    sheet.get_by_role("button", name="Save").click()
    expect(sheet).not_to_be_visible()
    saved = screen.request.get(f"{server.url}/api/ui/config", headers=HEADERS).json()["config"]
    assert saved["series"]["900001"]["options"] == {**flags, "--range-priority": {"clear": True}}


def test_series_settings_do_not_shift_a_release_learned_while_editing_the_zone(downstream, tmp_path, screen):
    server = opened(downstream, tmp_path, screen, "/900001")
    screen.get_by_role("button", name="Series Settings").click()
    sheet = screen.get_by_role("dialog")
    sheet.get_by_text("Release Schedule", exact=True).click()
    sheet.get_by_label("Release Time Zone").fill("Europe/Paris")
    url = f"{server.url}/api/ui/config"
    series = screen.request.get(url, headers=HEADERS).json()["config"]["series"]["900001"]
    learned = save_config(screen, server.url, {"series:900001": {**series, "release_time": "14:00"}})
    assert learned.ok
    before = screen.request.get(url, headers=HEADERS).json()["config"]["series"]["900001"]
    assert before["release_time"] == "14:00" and "release_zone" not in before
    with screen.expect_response(url) as saved:
        sheet.get_by_role("button", name="Save").click()
    assert saved.value.status == 409
    expect(sheet.get_by_role("alert")).to_contain_text("changed elsewhere")
    assert screen.request.get(url, headers=HEADERS).json()["config"]["series"]["900001"] == before


def test_series_settings_reveals_invalid_overrides_and_clears_the_error_on_correction(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "/900001")
    screen.get_by_role("button", name="Series Settings").click()
    sheet = screen.get_by_role("dialog")
    overrides = sheet.get_by_label("Per-Sonarr Overrides")
    sheet.get_by_text("Sonarr Overrides", exact=True).click()
    overrides.fill("{oops")
    sheet.get_by_text("Sonarr Overrides", exact=True).click()
    sheet.get_by_role("button", name="Save").click()

    message = "Per-Sonarr Overrides must be valid JSON"
    expect(on_screen(sheet, message)).to_be_in_viewport(ratio=1)
    expect(overrides).to_be_in_viewport(ratio=1)
    expect(overrides).to_be_focused()
    expect(overrides).to_have_value("{oops")
    expect(overrides).to_have_attribute("aria-invalid", "true")
    expect(overrides).to_have_accessible_description(message)

    overrides.fill("{}")
    expect(on_screen(sheet, message)).to_have_count(0)
    expect(overrides).not_to_have_attribute("aria-invalid", "true")
    expect(overrides).to_have_accessible_description("")
    sheet.get_by_role("button", name="Save").click()
    expect(sheet).to_have_count(0)


def test_series_settings_focuses_invalid_options_before_overrides(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "/900001")
    screen.get_by_role("button", name="Series Settings").click()
    sheet = screen.get_by_role("dialog")
    save = sheet.get_by_role("button", name="Save")
    options = sheet.get_by_label("Download Options")
    priority = sheet.get_by_label("Range Priority", exact=True)
    value = sheet.get_by_label("Range Priority value")
    overrides = sheet.get_by_label("Per-Sonarr Overrides")
    broadcast = sheet.get_by_text("Broadcast Schedule", exact=True)
    broadcast.click()
    date = sheet.get_by_label("First Episode Date")
    date.fill("2026-10-01")
    broadcast.click()
    section = sheet.get_by_text("Download Options", exact=True)
    section.click()
    options.fill("--range-priority SDR")
    priority.select_option("custom")
    section.click()
    sheet.get_by_text("Sonarr Overrides", exact=True).click()
    overrides.fill("{oops")
    sheet.get_by_text("Sonarr Overrides", exact=True).click()
    save.click()

    time = sheet.get_by_label("Broadcast Time")
    expect(time).to_be_focused()
    expect(time).to_have_accessible_description("Enter the broadcast time.")
    expect(options).to_be_visible()
    expect(overrides).to_be_visible()
    date.fill("")
    section.click()
    save.click()
    expect(time).not_to_have_attribute("aria-invalid", "true")
    message = "Use the Range Priority control instead of typing --range-priority here"
    expect(options).to_be_focused()
    expect(options).to_have_accessible_description(message)
    expect(on_screen(sheet, message)).to_be_in_viewport(ratio=1)
    expect(value).to_have_accessible_description("Range Priority needs a value, or choose Clear (empty)")
    expect(overrides).to_have_accessible_description("Per-Sonarr Overrides must be valid JSON")
    options.fill("")
    expect(on_screen(sheet, message)).to_have_count(0)
    save.click()

    message = "Range Priority needs a value, or choose Clear (empty)"
    expect(value).to_be_focused()
    expect(value).to_have_accessible_description(message)
    expect(on_screen(sheet, message)).to_have_count(1)
    expect(on_screen(sheet, "Per-Sonarr Overrides must be valid JSON")).to_have_count(1)
    expect(on_screen(sheet, message)).to_be_in_viewport(ratio=1)
    priority.select_option("inherit")
    expect(on_screen(sheet, message)).to_have_count(0)
    save.click()
    expect(overrides).to_be_focused()
    expect(overrides).to_have_value("{oops")


def test_series_settings_keeps_edits_and_save_in_reach_after_a_server_failure(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "/900001")
    settings = screen.get_by_role("button", name="Series Settings")
    settings.click()
    sheet = screen.get_by_role("dialog")
    release = sheet.get_by_label("Release Time", exact=True)
    sheet.get_by_text("Release Schedule", exact=True).click()
    release.fill("23:30")
    overrides = sheet.get_by_label("Per-Sonarr Overrides")
    sheet.get_by_text("Sonarr Overrides", exact=True).click()
    overrides.fill("{}")
    sheet.get_by_text("Service Overrides", exact=True).click()
    save = sheet.get_by_role("button", name="Save")
    errors = iter(["DownStream is restarting", "Try again shortly"])
    screen.route(
        "**/api/ui/config",
        lambda route: route.fulfill(status=502, content_type="text/plain", body=next(errors)),
        times=2,
    )
    with screen.expect_response("**/api/ui/config") as failed:
        sheet.get_by_label("Fallback Profiles").press("Enter")
    assert failed.value.status == 502

    alert = sheet.get_by_role("alert")
    expect(alert).to_have_text("DownStream is restarting")
    expect(alert).to_be_in_viewport(ratio=1)
    expect(save).to_be_in_viewport(ratio=1)
    expect(save).to_be_focused()
    expect(release).to_have_value("23:30")
    expect(overrides).to_have_value("{}")

    save.click()
    expect(alert).to_have_text("Try again shortly")
    expect(alert).to_have_count(1)
    overrides.fill("")
    expect(alert).to_have_count(0)
    with screen.expect_response("**/api/ui/config") as retried:
        save.click()
    assert retried.value.ok
    expect(sheet).to_have_count(0)
    settings.click()
    sheet.get_by_text("Release Schedule", exact=True).click()
    expect(release).to_have_value("23:30")
    expect(alert).to_have_count(0)


def test_series_settings_escape_then_continue_keeps_the_draft_and_focus(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "/900001")
    screen.get_by_role("button", name="Series Settings").click()
    screen.get_by_text("Naming", exact=True).click()
    pattern = screen.get_by_label("File Name Pattern")
    pattern.fill("My draft")
    screen.keyboard.press("Escape")
    prompt = screen.get_by_role("dialog", name="Save Changes to Series Settings?")
    expect(prompt.get_by_role("button", name="Continue Editing")).to_be_focused()
    screen.keyboard.press("Enter")
    expect(pattern).to_have_value("My draft")
    expect(pattern).to_be_focused()
    naming = screen.get_by_text("Naming", exact=True)
    naming.click()
    expect(pattern).to_be_hidden()
    screen.get_by_role("button", name="Cancel", exact=True).click()
    prompt.get_by_role("button", name="Continue Editing").click()
    expect(naming).to_be_focused()
    naming.press("Enter")
    expect(pattern).to_have_value("My draft")


def test_series_settings_cancel_and_discard_leave_without_saving(downstream, tmp_path, page):
    opened(downstream, tmp_path, page, "/900001")
    writes = []
    page.on("request", lambda r: writes.append(r.url) if r.method == "PUT" or r.url.endswith("/api/hidden") else None)
    settings = page.get_by_role("button", name="Series Settings")
    settings.click()
    hide = page.get_by_role("switch", name="Hide from Schedule")
    hide.check()
    page.get_by_role("button", name="Cancel", exact=True).click()
    page.get_by_role("button", name="Continue Editing").click()
    expect(hide).to_be_focused()
    expect(hide).to_be_checked()
    page.get_by_role("button", name="Cancel", exact=True).click()
    page.get_by_role("button", name="Discard Changes").click()
    expect(settings).to_be_focused()
    settings.click()
    expect(hide).not_to_be_checked()
    assert writes == []


def series_settings_from_list(downstream, tmp_path, page: Page):
    opened(downstream, tmp_path, page)
    page.get_by_role("link", name=re.compile("^Harbor Lights")).click()
    settings = page.get_by_role("button", name="Series Settings")
    settings.click()
    return settings


def held_series_saves(page: Page) -> list[Route]:
    saves: list[Route] = []
    page.route("**/api/ui/config", lambda r: saves.append(r) if r.request.method == "PUT" else r.fallback())
    return saves


def test_series_settings_back_can_be_interrupted_and_retried(downstream, tmp_path, page):
    series_settings_from_list(downstream, tmp_path, page)
    page.get_by_text("Naming", exact=True).click()
    pattern = page.get_by_label("File Name Pattern")
    pattern.fill("Back draft")
    page.go_back()
    prompt = page.get_by_role("dialog", name="Save Changes to Series Settings?")
    expect(prompt).to_be_visible()
    page.keyboard.press("Escape")
    expect(page).to_have_url(re.compile(r"#/series/900001$"))
    expect(pattern).to_have_value("Back draft")
    expect(pattern).to_be_focused()
    page.go_back()
    prompt.get_by_role("button", name="Discard Changes").click()
    expect(page).to_have_url(re.compile(r"#/series$"))
    expect(heading(page, "Library")).to_be_visible()
    page.go_forward()
    page.get_by_role("button", name="Series Settings").click()
    expect(pattern).to_have_value("Harbor Lights")


def test_series_settings_save_before_back_writes_once_then_navigates(downstream, tmp_path, page):
    settings = series_settings_from_list(downstream, tmp_path, page)
    page.get_by_text("Naming", exact=True).click()
    pattern = page.get_by_label("File Name Pattern")
    pattern.fill("Saved pattern")
    saves = held_series_saves(page)
    page.go_back()
    page.get_by_role("button", name="Save Changes").click()
    until(page, lambda: saves)
    expect(pattern).to_have_value("Saved pattern")
    pattern.press("Enter")
    page.keyboard.press("Escape")
    expect(heading(page, "Library")).not_to_be_visible()
    assert saves[0].request.post_data_json["series"]["900001"]["file_name"] == "Saved pattern"
    with page.expect_response("**/api/ui/config"):
        saves[0].continue_()
    expect(heading(page, "Library")).to_be_visible()
    expect(page).to_have_url(re.compile(r"#/series$"))
    assert len(saves) == 1
    page.go_forward()
    settings.click()
    expect(pattern).to_have_value("Saved pattern")


def test_series_settings_validation_keeps_the_draft_on_the_series(downstream, tmp_path, page):
    opened(downstream, tmp_path, page, "/900001")
    page.get_by_role("button", name="Series Settings").click()
    page.get_by_text("Sonarr Overrides", exact=True).click()
    overrides = page.get_by_label("Per-Sonarr Overrides (JSON)")
    overrides.fill("{")
    page.get_by_text("Sonarr Overrides", exact=True).click()
    page.evaluate("location.hash = '#/schedule'")
    page.get_by_role("button", name="Save Changes").click()
    message = "Per-Sonarr Overrides must be valid JSON"
    expect(on_screen(page, message)).to_be_visible()
    expect(overrides).to_have_accessible_description(message)
    expect(overrides).to_be_focused()
    expect(page).to_have_url(re.compile(r"#/series/900001$"))
    expect(overrides).to_have_value("{")
    overrides.fill("")
    page.keyboard.press("Escape")
    expect(page.get_by_role("dialog")).to_have_count(0)


def test_series_settings_back_waits_for_an_existing_save_and_keeps_a_failed_draft(downstream, tmp_path, page):
    series_settings_from_list(downstream, tmp_path, page)
    page.get_by_text("Naming", exact=True).click()
    pattern = page.get_by_label("File Name Pattern")
    pattern.fill("Retry me")
    saves = held_series_saves(page)
    page.get_by_role("button", name="Save", exact=True).click()
    until(page, lambda: saves)
    page.go_back()
    saves[0].abort()
    expect(page.get_by_role("alert")).to_contain_text("DownStream stopped answering")
    expect(page).to_have_url(re.compile(r"#/series/900001$"))
    expect(pattern).to_have_value("Retry me")
    expect(pattern).to_be_editable()
    page.go_back()
    page.get_by_role("button", name="Save Changes").click()
    until(page, lambda: len(saves) == 2)
    with page.expect_response("**/api/ui/config"):
        saves[1].continue_()
    expect(heading(page, "Library")).to_be_visible()
    assert len(saves) == 2


def test_series_settings_only_warn_on_unload_or_close_while_changed(downstream, tmp_path, page):
    settings = series_settings_from_list(downstream, tmp_path, page)
    page.get_by_text("Broadcast Schedule", exact=True).click()
    cadence = page.get_by_label("Cadence")
    expect(cadence).to_have_value("weekly")
    warnings = []

    def stay(dialog):
        warnings.append(dialog.type)
        dialog.dismiss()

    page.on("dialog", stay)
    cadence.select_option("daily")
    with page.expect_event("dialog"):
        page.evaluate("location.reload()")
    expect(cadence).to_have_value("daily")
    cadence.select_option("weekly")
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(settings).to_be_focused()
    settings.click()
    expect(cadence).to_have_value("weekly")
    page.go_back()
    expect(heading(page, "Library")).to_be_visible()
    page.go_forward()
    settings.click()
    saves = held_series_saves(page)
    page.get_by_role("button", name="Save", exact=True).click()
    until(page, lambda: saves)
    page.evaluate("location.reload()")
    expect(page.get_by_role("dialog")).to_have_count(0)
    assert warnings == ["beforeunload"]


def test_series_settings_partial_save_preserves_the_unsaved_schedule_choice(downstream, tmp_path, page):
    opened(downstream, tmp_path, page, "/900001")
    page.get_by_role("button", name="Series Settings").click()
    page.get_by_text("Naming", exact=True).click()
    pattern = page.get_by_label("File Name Pattern")
    pattern.fill("Saved before the schedule update")
    hide = page.get_by_role("switch", name="Hide from Schedule")
    hide.check()
    page.route("**/api/hidden", lambda r: r.abort(), times=1)
    page.evaluate("location.hash = '#/series'")
    page.get_by_role("button", name="Save Changes").click()
    expect(page.get_by_role("alert")).to_contain_text("Hide from Schedule failed")
    expect(page).to_have_url(re.compile(r"#/series/900001$"))
    expect(hide).to_be_checked()
    hide.uncheck()
    pattern.fill("Harbor Lights")
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Continue Editing").click()
    hide.check()
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.get_by_role("dialog")).to_have_count(0)
    page.get_by_role("button", name="Series Settings").click()
    expect(hide).to_be_checked()


def test_series_settings_keeps_edits_made_while_the_save_is_pending(downstream, tmp_path, page):
    opened(downstream, tmp_path, page, "/900001")
    suggestion = {"time": "06:00", "day": 1, "episodes": 3, "between": [None, None]}
    learned = {"suggestion": suggestion, "seen": 3}
    page.route("**/api/series/900001/release", lambda r: r.fulfill(json=learned))
    pending = held(page, r"series/900001/release\?zone=Europe%2FParis")
    settings = page.get_by_role("button", name="Series Settings")
    settings.click()
    release = page.get_by_text("Release Schedule", exact=True)
    release.click()
    at = page.get_by_label("Release Time", exact=True)
    at.fill("12:00")
    page.get_by_label("Release Time Zone").fill("Europe/Paris")
    page.get_by_role("button", name="Apply", exact=True).click()
    until(page, lambda: pending)
    saves = held(page, "ui/config")
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Save Changes").click()
    until(page, lambda: saves)
    pending[0].fulfill(json=learned)
    expect(at).to_have_value("06:00")
    page.on("dialog", lambda dialog: dialog.dismiss())
    with page.expect_event("dialog", timeout=3000) as warning:
        page.evaluate("location.reload()")
    assert warning.value.type == "beforeunload"
    with page.expect_response("**/api/ui/config"):
        saves[0].continue_()
    expect(page.get_by_role("button", name="Cancel", exact=True)).to_be_enabled()
    expect(at).to_have_value("06:00")
    at.focus()
    expect(at).to_be_focused()
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Discard Changes").click()
    settings.click()
    release.click()
    expect(at).to_have_value("12:00")


def test_series_settings_continue_preserves_forward_without_navigation_api(downstream, tmp_path, page):
    page.add_init_script("Object.defineProperty(window, 'navigation', {value: undefined})")
    opened(downstream, tmp_path, page, "/900001")
    page.get_by_role("navigation").get_by_role("link", name="Schedule").click()
    expect(heading(page, "Schedule")).to_be_visible()
    page.go_back()
    page.get_by_role("button", name="Series Settings").click()
    page.get_by_text("Naming", exact=True).click()
    pattern = page.get_by_label("File Name Pattern")
    pattern.fill("Forward draft")
    page.go_forward()
    page.get_by_role("button", name="Continue Editing").click()
    expect(page).to_have_url(re.compile(r"#/series/900001$"))
    expect(pattern).to_have_value("Forward draft")
    page.go_forward()
    page.get_by_role("button", name="Discard Changes").click()
    expect(heading(page, "Schedule")).to_be_visible()


@pytest.mark.parametrize("start", ["#/services?return=%23%2Fseries", "#/series/900001"])
def test_series_settings_repeated_back_still_asks_once_and_restores_the_original_entry(
    downstream, tmp_path, page, start
):
    page.add_init_script("Object.defineProperty(window, 'navigation', {value: undefined})")
    server = signed_in(downstream, tmp_path, page)
    page.goto(f"{server.url}/{start}")
    first = f"{server.url}/{start.split('?')[0]}"
    expect(page).to_have_url(first)
    page.evaluate("location.hash = '#/settings/quality/9999'")
    expect(page).to_have_url(re.compile(r"#/settings/quality$"))
    page.evaluate("location.hash = '#/series/900001'")
    page.get_by_role("button", name="Series Settings").click()
    page.get_by_text("Naming", exact=True).click()
    pattern = page.get_by_label("File Name Pattern")
    pattern.fill("Keep editing")
    page.go_back()
    prompt = page.get_by_role("dialog", name="Save Changes to Series Settings?")
    expect(prompt).to_be_visible()
    page.go_back()
    expect(page).to_have_url(first)
    with page.expect_event("framenavigated", timeout=3000):
        prompt.get_by_role("button", name="Continue Editing").click()
    page.evaluate("location.hash = '#/schedule'")
    prompt.get_by_role("button", name="Continue Editing").click()
    expect(page).to_have_url(re.compile(r"#/series/900001$"))
    expect(pattern).to_have_value("Keep editing")
    expect(pattern).to_be_focused()
    page.go_back()
    prompt.get_by_role("button", name="Discard Changes").click()
    expect(heading(page, "Quality")).to_be_visible()


def test_a_learned_release_time_applied_after_typing_a_zone_is_on_that_zone_clock(downstream, tmp_path, page):
    opened(downstream, tmp_path, page, "/900001")
    asked = []

    def learned(route: Route):
        asked.append(route.request.url)
        paris = "zone=Europe%2FParis" in route.request.url  # 06:00 in Paris; 14:00 on this server's clock
        suggestion = {"time": "06:00" if paris else "14:00", "day": 1, "episodes": 3, "between": [None, None]}
        route.fulfill(json={"suggestion": suggestion, "seen": 3})

    page.route(re.compile(r"/api/series/900001/release(\?.*)?$"), learned)
    page.get_by_role("button", name="Series Settings").click()
    page.get_by_text("Release Schedule", exact=True).click()
    apply, at = page.get_by_role("button", name="Apply", exact=True), page.get_by_label("Release Time", exact=True)
    apply.click()
    expect(at).to_have_value("14:00")
    page.get_by_label("Release Time Zone").fill(" Europe/Paris ")
    apply.click()
    expect(at).to_have_value("06:00")  # not the 14:00 learnt on the saved zone's clock, read as Paris time
    expect(page.get_by_label("Release Day Offset")).to_have_value("1")
    assert len(asked) == 2 and asked[1].endswith("?zone=Europe%2FParis")


def test_a_learned_release_time_answered_after_its_zone_changed_is_not_applied(downstream, tmp_path, page):
    opened(downstream, tmp_path, page, "/900001")
    held: list[Route] = []
    learned = lambda time: {"suggestion": {"time": time, "day": 1, "episodes": 3, "between": [None, None]}, "seen": 3}
    page.route(  # the saved zone's answered now, one typed held
        re.compile(r"/api/series/900001/release(\?.*)?$"),
        lambda r: held.append(r) if "zone=" in r.request.url else r.fulfill(json=learned("14:00")),
    )
    page.get_by_role("button", name="Series Settings").click()
    page.get_by_text("Release Schedule", exact=True).click()
    apply, zone = page.get_by_role("button", name="Apply", exact=True), page.get_by_label("Release Time Zone")
    at = page.get_by_label("Release Time", exact=True)
    zone.fill("Europe/Paris")
    apply.click()
    zone.fill("America/New_York")
    apply.click()
    wait_until(lambda: page.evaluate("1") and len(held) == 2)
    held[1].fulfill(json=learned("15:00"))
    expect(at).to_have_value("15:00")
    with page.expect_response(lambda r: "Paris" in r.url):
        held[0].fulfill(json=learned("06:00"))  # Paris's answer, late: New York's field and time stay
    page.wait_for_timeout(300)
    expect(at).to_have_value("15:00")


@MELBOURNE
def test_tomorrow_is_tomorrow_across_the_new_year(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    page.clock.set_fixed_time(datetime(NOW.year, 12, 31, 10, tzinfo=MEL))
    changed(page, "state", airing(f"{NOW.year + 1}-01-01T09:00:00Z"))
    page.goto(f"{server.url}/#/series")
    expect(page.get_by_role("link", name=re.compile("^Harbor Lights"))).to_contain_text("Tomorrow 20:00")


def test_set_up_checks_without_saving_and_the_series_is_checked_once_managed(downstream, tmp_path, page):
    server = opened(downstream, tmp_path, page, "/900002")
    dialog = start_and_edit(page, server)
    dialog.get_by_label("Listing URL or ID", exact=True).fill(SERIES[1][3])
    dialog.locator("[data-match-check]").click()
    expect(dialog.locator(".m31-good")).to_be_visible()
    dialog.locator("[data-match-suggest]").click()
    assert "900002" not in server.web._read_service_lists()  # a preview
    save_match(page)
    expect(page.locator("[data-batch-missing]")).to_be_visible()
    expect(page.locator("[data-listing]")).to_contain_text(
        re.compile(r"· 4 episodes")
    )  # Detail checks it as now numbered


def test_an_error_goes_once_the_form_changes_or_its_action_succeeds(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["service_defaults"] = {"DSNP": {"service_options": {"--region": "us"}}}
    server = opened(downstream, tmp_path, page, "/900002", config)
    dialog = start_and_edit(page, server)
    dialog.get_by_label("Listing URL or ID", exact=True).fill("https://tv.apple.com/show/no-such-series")
    with page.expect_response(re.compile(r"/api/probe$")) as checked:
        dialog.locator("[data-match-check]").click()
    refusal = checked.value.text()
    expect(dialog.get_by_role("alert")).to_contain_text(refusal)
    dialog = switch_listing(page, "Disney+")
    expect(dialog.get_by_role("alert")).to_have_count(0)  # a refusal of the other service
    page.goto(f"{server.url}/#/series/900001")
    replace(page, "ui/download", 400, DOWN)
    download_missing_batch(page)
    expect(on_screen(page, DOWN)).to_be_visible()
    page.unroute(re.compile(r"/api/ui/download$"))
    download_missing_batch(page)
    expect(on_screen(page, DOWN)).to_have_count(0)


def test_a_poster_is_named_by_what_it_shows(downstream, tmp_path, page):
    opened(downstream, tmp_path, page)
    harbor = page.locator('.lib-tile[data-item-key="900001"]')
    expect(harbor).to_contain_text("Harbor Lights")
    expect(harbor.locator(".lib-status-pill")).to_have_text("2 missing")
    expect(harbor.get_by_role("img", name="Apple TV+")).to_be_visible()
    long_field = page.locator('.lib-tile[data-item-key="900002"]')
    expect(long_field).to_contain_text("The Long Field")
    expect(long_field.locator(".lib-status-pill")).to_have_text("Available")


ILLEGIBLE_TILE_LABELS = """tile => {
  const bounds = tile.getBoundingClientRect();
  const labels = [...tile.querySelectorAll('.lib-tile-title, .lib-tile-sub, .lib-status-pill')];
  return labels.filter(el => {
    if (!el.checkVisibility({opacityProperty: true})) return true;
    const box = el.getBoundingClientRect();
    if (box.left < bounds.left - 1 || box.right > bounds.right + 1 || box.top < bounds.top - 1 || box.bottom > bounds.bottom + 1)
      return true;
    return labels.some(other => {
      const b = other.getBoundingClientRect();
      return other !== el && box.left < b.right - 1 && box.right > b.left + 1 && box.top < b.bottom - 1 && box.bottom > b.top + 1;
    });
  }).map(el => el.innerText);
}"""


@pytest.mark.parametrize("missing, badge", [(0, "Unmonitored"), (2, ""), (123, "Needs sign-in")])
def test_fallback_poster_keeps_the_year_title_and_badges_legible(downstream, tmp_path, page, missing, badge):
    config = configured(tmp_path)
    config["series"][900002] = {"service": "ATVP", "title": SERIES[1][3], "file_name": SERIES[1][2]}
    server = signed_in(downstream, tmp_path, page, config)

    title = (
        "Harbor Lights Beyond the Midnight Horizon and the Search for the Last Lighthouse on the Forgotten Coast"
        if badge == "Needs sign-in"
        else "Harbor Lights"
    )

    def posters(state):
        for series in state["series"]:
            series.update(missing=missing, year=2026, monitored=badge != "Unmonitored")
            if series["tvdbId"] == 900001:
                series.update(title=title, network="Australian Broadcasting Corporation" if badge else "")
            if series["tvdbId"] == 900002:
                series["poster"] = "/apple-touch-icon.png"
        if badge == "Needs sign-in":
            state["authentication"]["ATVP"] = {"needs_user_action": True}

    _with_state(page, server, posters)
    page.goto(f"{server.url}/#/series")
    fallback = page.locator('.lib-tile[data-item-key="900001"]')
    artwork = page.locator('.lib-tile[data-item-key="900002"]')
    image = artwork.locator(".lib-poster img")
    expect(image).to_have_js_property("complete", True)
    assert image.evaluate("img => img.naturalWidth > 0")
    expected_pill = badge or (f"{missing} missing" if missing else "Managed")

    for width in (390, 320, 1280):
        page.set_viewport_size({"width": width, "height": 844})
        for size in ("100%", "150%", "200%"):
            page.evaluate("size => document.documentElement.style.fontSize = size", size)
            expect(fallback.get_by_text(re.compile(r"\b2026\b"))).to_be_visible()
            expect(fallback.locator(".lib-tile-title")).to_have_text(title)
            expect(image).to_be_visible()
            expect(artwork.locator(".lib-tile-title")).to_have_text("The Long Field")
            for tile in (fallback, artwork):
                expect(tile.locator(".lib-status-pill")).to_have_text(expected_pill)
                assert tile.evaluate(ILLEGIBLE_TILE_LABELS) == [], (width, size, tile)
            fallback.scroll_into_view_if_needed()
            assert_accessible(page)


def test_a_check_is_said_in_one_sentence(downstream, tmp_path, page):
    opened(downstream, tmp_path, page, "/900001")
    page.locator("[data-check]").click()
    expect(page.locator("#live")).to_have_text("Season 1 · 4 episodes")
    replace(page, "probe", 502, "Apple TV+ didn't answer")
    page.locator("[data-check]").click()
    expect(page.locator("#live")).to_have_text("Check Failed: Apple TV+ didn't answer")


def test_a_check_counts_each_season_of_a_page_of_its_own(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    titles = [
        {"key": "S01E01", "part": 1, "name": "Episode 1"},
        {"key": "S01E01", "part": 1, "name": "Episode 1", "page": 2},
    ]
    replace(
        page,
        "probe",
        body=json.dumps(
            {
                "titles": titles,
                "series": "Harbor Lights",
                "count": 2,
                "seasons": [1],
                "season_map": {},
                "checked": iso(NOW),
            }
        ),
    )
    page.goto(f"{server.url}/#/series/900001")
    page.locator("[data-check]").click()
    expect(page.locator("[data-listing]")).to_have_text("Service listing · Seasons 1–2 · 2 episodes")


@pytest.mark.parametrize(
    ("title", "action"), [("The Long Field", "Start Managing"), ("Harbor Lights", "Stop Managing")]
)
def test_library_opens_the_same_available_services_section(downstream, tmp_path, screen, title, action):
    opened(downstream, tmp_path, screen)
    screen.get_by_role("button", name=f"Choose download options for {title}").click()
    picker = screen.get_by_role("dialog", name=title)
    picker.get_by_role("link", name="Available Services").click()
    services = screen.get_by_role("region", name="Available Services")
    expect(services.get_by_role("heading", name="Available Services")).to_be_in_viewport()
    expect(screen.get_by_role("button", name=action, exact=True)).to_have_count(1)
    expect(services.get_by_role("button", name=action)).to_be_visible()
    expect(screen.get_by_role("dialog")).to_have_count(0)
    expect(screen.get_by_text(re.compile("Set up service|Series setup", re.I))).to_have_count(0)


@pytest.mark.parametrize("bad", ["S01E01: bad", "missing-separator", "S01E01: S02E01\nS01E01: S02E02"])
def test_listing_editor_reveals_invalid_episode_mapping(downstream, tmp_path, screen, bad):
    server = opened(downstream, tmp_path, screen, "/900001/setup")
    panel = edit_listing(screen)
    field = panel.get_by_role("textbox", name="Episode map", exact=True)
    field.fill(bad)
    panel.get_by_role("button", name="Review changes").click()
    expect(field).to_be_focused()
    expect(field).to_have_attribute("aria-invalid", "true")
    expect(field).to_have_accessible_description(panel.get_by_role("alert").inner_text())
    expect(field).to_be_in_viewport()
    assert not server.config()["series"][900001].get("sources")
    field.fill("S01E01: S01E02")
    expect(panel.get_by_role("alert")).to_have_count(0)
    save_match(screen)
    wait_until(lambda: server.config()["series"][900001].get("sources"))
    assert server.config()["series"][900001]["sources"][0]["episode_map"] == {"S01E01": "S01E02"}


def test_unmanaged_episode_points_to_available_services(downstream, tmp_path, page):
    opened(downstream, tmp_path, page, "/900002/episodes/2003")
    page.get_by_role("link", name="Available Services").click()
    available = page.get_by_role("region", name="Available Services")
    expect(available.get_by_role("heading", name="Available Services")).to_be_in_viewport()
    expect(available.get_by_role("button", name="Start Managing")).to_be_visible()
    expect(page.get_by_role("dialog")).to_have_count(0)


def test_legacy_setup_link_opens_available_services_without_a_service_picker(downstream, tmp_path, page):
    opened(downstream, tmp_path, page, "/900001/setup")
    available = page.get_by_role("region", name="Available Services")
    expect(available.get_by_role("heading", name="Available Services")).to_be_in_viewport()
    expect(page.get_by_role("dialog")).to_have_count(0)
    dialog = edit_listing(page)
    expect(dialog.get_by_label("Listing URL or ID")).to_have_value(SERIES[0][3])
    expect(dialog.get_by_role("combobox", name="Service", exact=True)).to_have_count(0)
    expect(dialog.get_by_text("Fallback service")).to_have_count(0)


def test_loading_keeps_the_shape_of_what_loads(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    page.route(re.compile(r"/api/state$"), lambda route: None)  # still answering
    page.goto(f"{server.url}/#/series")
    expect(page.locator("main .sk").first).to_be_visible()
    page.unroute(re.compile(r"/api/state$"))
    page.route(re.compile(r"/api/series/1/episodes$"), lambda route: None)
    page.goto(f"{server.url}/#/series/900001")
    expect(page.locator("#episodes .sk").first).to_be_visible()
    page.goto(f"{server.url}/#/series/900001/episodes")
    page.wait_for_function(
        """() => { const ep = document.querySelector('.eplist .ep');
      const still = ep?.querySelector('.thumb.sk')?.getBoundingClientRect(), bars = [...ep?.querySelectorAll('i.sk') || []].map(e => e.getBoundingClientRect().width);
      return still?.height > still?.width / 2 && bars.length === 2 && Math.min(...bars) > 0 && bars[0] !== bars[1]; }"""
    )
    expect(page.locator(".eplist .sec .sk")).to_have_count(1)  # a season's heading


def test_detail_and_set_up_read_as_the_design(downstream, tmp_path, screen):
    server = opened(downstream, tmp_path, screen, "/900002")
    start = screen.get_by_role("button", name="Start Managing")
    expect(start).to_have_count(1)
    expect(screen.get_by_text("Set up service")).to_have_count(0)
    expect(screen.get_by_text("Series setup")).to_have_count(0)
    start.click()
    expect(screen.get_by_role("button", name="Stop Managing")).to_be_visible()
    assert not server.config()["series"][900002].get("service")
    screen.goto(f"{server.url}/#/series/900002/setup")
    expect(screen.get_by_role("heading", name="Available Services")).to_be_in_viewport()
    expect(screen.get_by_role("dialog")).to_have_count(0)
    screen.get_by_role("button", name="Stop Managing").click()
    screen.get_by_role("alertdialog").get_by_role("button", name="Stop Managing").click()
    expect(start).to_be_visible()
    assert server.config()["series"][900002]["managed"] is False
    expect(screen.get_by_role("link", name="TV Shows")).to_be_visible()


def test_more_opens_an_overview_cut_short(downstream, tmp_path, screen):
    server = signed_in(downstream, tmp_path, screen)
    changed(
        screen,
        "state",
        airing(
            None,
            overview=" ".join(["A harbour town keeps its lights on through the long winter."] * 12),
        ),
    )
    screen.goto(f"{server.url}/#/series/900001")
    expect(heading(screen, "Harbor Lights")).to_be_visible()
    head = screen.locator(".detail-head").bounding_box()
    assert head["height"] < 320  # compact TasteLab detail head stays concise even with a long overview
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)


def test_a_featured_series_without_art_is_a_quiet_card(downstream, tmp_path, screen):
    server = signed_in(downstream, tmp_path, screen)
    changed(
        screen,
        "state",
        airing(iso(NOW + timedelta(days=2)), clearlogo="/static/wordmark.svg"),
    )  # the fake Sonarr's series have no fanart
    screen.goto(f"{server.url}/#/")
    hero = screen.locator("[data-home-hero]")
    expect(hero).to_contain_text("S01E05 · Episode 5")  # drawn again once its next episode is read
    expect(hero.locator("#home-hero-h")).to_have_text("Harbor Lights")
    expect(hero.locator("#home-hero-h img")).to_have_count(0)
    expect(hero.locator(".home-hero-bg")).to_have_count(0)
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)


def test_a_series_name_is_not_drawn_as_the_downstream_wordmark(downstream, tmp_path, screen):
    server = signed_in(downstream, tmp_path, screen)
    changed(screen, "state", airing(iso(NOW + timedelta(days=2))))
    screen.goto(f"{server.url}/#/")
    expect(screen.locator("[data-home-hero] #home-hero-h")).to_have_css("mask-image", "none")
    screen.goto(f"{server.url}/#/series/900001")
    expect(screen.locator(".detail-head #view-h")).to_have_css("mask-image", "none")


def test_combined_file_preview(downstream, tmp_path, screen):
    config = configured(tmp_path)
    config["series"][900001]["episode_map"] = {"S01E04": "S01E03", "S01E02": "S01E01.2"}
    opened(downstream, tmp_path, screen, "/900001/episodes", config)
    for episode_id in (1003, 1004):
        expect(screen.locator(f'[data-ep="{episode_id}"]')).to_contain_text("S01E03-E04")
    expect(on_screen(screen, "S01E01-E02")).to_have_count(0)
    assert_accessible(screen)


def test_the_library_is_as_it_was_left_when_back_from_a_series(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen)
    expect(screen.locator(".lib-status-pill").first).to_have_text(
        re.compile(r"^\d+ missing$")
    )  # a count says what it counts
    set_series_filter(screen, status="off")
    expect(screen.locator('.lib-tile[data-item-key="900001"]')).to_have_count(0)
    screen.get_by_role("button", name="List view").click()
    expect(screen.get_by_role("button", name="List view")).to_have_attribute("aria-pressed", "true")
    box = screen.get_by_role("searchbox", name="Filter TV Shows")
    box.fill("long")
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    screen.set_viewport_size({"width": screen.viewport_size["width"], "height": 300})  # short enough to scroll
    top = screen.locator(".scroll").evaluate("el => (el.scrollTop = 40, el.scrollTop)")
    assert top > 0
    screen.evaluate("location.hash = '#/series/900002'")  # as a tap does, with no scroll on the way
    expect(heading(screen, "The Long Field")).to_be_visible()
    screen.go_back()
    expect(screen.get_by_role("button", name="List view")).to_have_attribute("aria-pressed", "true")
    expect(box).to_have_value("long")  # in sight on a phone too
    expect(screen.locator('.lib-row[data-item-key="900002"]')).to_be_visible()
    expect(screen.locator('.lib-row[data-item-key="900001"]')).to_have_count(0)
    expect(screen.locator(".scroll")).to_have_js_property("scrollTop", top)
    box.fill("nothing like it")
    screen.get_by_role("button", name="Clear filters").click()  # clears the filter too: nothing applied unseen
    expect(screen.locator('.lib-row[data-item-key="900001"]')).to_be_visible()


def test_a_service_waiting_on_a_sign_in_leads_there_and_back(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    state = page.request.get(f"{server.url}/api/state").json()
    state["authentication"]["ATVP"] = {**state["authentication"].get("ATVP", {}), "needs_user_action": True}
    page.route(re.compile(r"/api/state$"), lambda route: route.fulfill(json=state))
    page.goto(f"{server.url}/#/series")
    expect(page.locator('.lib-tile[data-item-key="900001"]')).to_contain_text("Needs sign-in")
    page.goto(f"{server.url}/#/")
    hero = page.locator("[data-home-hero]")
    expect(hero).to_contain_text("Sign-in required")  # before what downloads or airs next
    page.wait_for_function(SETTLED)
    assert_accessible(page)
    hero.click()
    expect(page).to_have_url(re.compile(r"#/services$"))
    expect(page.get_by_role("heading", name="Services", exact=True)).to_be_visible()
    sheet = page.get_by_role("dialog")
    sheet.get_by_label(SIGN_IN_PROMPT).fill("654321")  # the sign-in opens by itself
    sheet.get_by_role("button", name="Send").click()
    expect(page).to_have_url(re.compile(r"#/$"), timeout=5_000)
    expect(heading(page, "Home")).to_be_visible()


def test_series_reload_preserves_filter_and_narrow_clear_focuses_select(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{server.url}/#/series")
    set_series_filter(page, status="miss")
    page.get_by_role("button", name="List view").click()
    page.reload()
    expect(page.locator('.lib-row[data-item-key="900001"]')).to_be_visible()
    expect(page.locator('.lib-row[data-item-key="900002"]')).to_have_count(0)
    expect(page.get_by_role("button", name="List view")).to_have_attribute("aria-pressed", "true")
    expect(page.locator(".lib-list")).to_be_visible()
    set_series_filter(page, status="need")
    expect(page.get_by_role("button", name="Clear filters")).to_be_visible()
    page.get_by_role("button", name="Clear filters").click()
    expect(page.get_by_role("searchbox", name="Filter TV Shows")).to_be_focused()
    expect(page.locator('.lib-row[data-item-key="900001"]')).to_be_visible()
    expect(page.locator('.lib-row[data-item-key="900002"]')).to_be_visible()


def test_service_filter_counts_a_season_pages_service(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["series"][900001]["season_pages"] = {"2": {"url": "harbor-lights-2", "service": "DSNP"}}
    server = signed_in(downstream, tmp_path, page, config)
    page.goto(f"{server.url}/#/series")
    set_series_filter(page, service="DSNP")  # no series has it as its own service
    expect(page.locator('.lib-tile[data-item-key="900001"]')).to_be_visible()
    expect(page.locator('.lib-tile[data-item-key="900002"]')).to_have_count(0)


def test_needs_attention_updates_when_live_prompt_arrives(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    live_card = {
        "id": "run-prompt",
        "tvdbId": 900001,
        "series": "Harbor Lights",
        "sxxeyy": "S01E03",
        "prompt": {"id": "p1", "text": "Enter code", "service": "ATVP"},
    }
    held = []
    page.route(
        re.compile(r"/api/runs/live$"),
        lambda route: held.append(route),
    )
    page.goto(f"{server.url}/#/series")
    set_series_filter(page, status="need")
    expect(on_screen(page, "No Matching TV Shows")).to_be_visible()
    wait_until(lambda: bool(held))
    held.pop(0).fulfill(body=f"data: {json.dumps([live_card])}\n\n", content_type="text/event-stream")
    expect(page.locator('.lib-tile[data-item-key="900001"]')).to_be_visible()


def test_malformed_series_session_state_falls_back_cleanly(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    page.add_init_script("sessionStorage.setItem('ds:series:state', '{bad json');")
    page.goto(f"{server.url}/#/series")
    expect(heading(page, "Library")).to_be_visible()
    expect(page.locator('.lib-tile[data-item-key="900001"]')).to_be_visible()


def _with_state(page, server, change):
    state = page.request.get(f"{server.url}/api/state").json()
    change(state)
    page.route(re.compile(r"/api/state$"), lambda route: route.fulfill(json=state))


def test_a_season_pages_service_waiting_on_a_sign_in_needs_attention(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["series"][900001]["season_pages"] = {"2": {"url": "harbor-lights-2", "service": "DSNP"}}
    server = signed_in(downstream, tmp_path, page, config)
    _with_state(page, server, lambda s: s["authentication"].update(DSNP={"needs_user_action": True}))
    page.goto(f"{server.url}/#/")
    hero = page.locator("[data-home-hero]")
    expect(hero).to_contain_text("Sign-in required")
    expect(hero).to_contain_text("Disney+")  # the season page's service, not the series' own
    expect(hero).to_have_attribute("href", re.compile(r"\?signin=DSNP&"))
    page.goto(f"{server.url}/#/series")
    set_series_filter(page, status="need")
    expect(page.locator('.lib-tile[data-item-key="900001"]')).to_contain_text("Needs sign-in")


def test_a_worker_waiting_on_a_sign_in_says_where_to_sign_in(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    _with_state(page, server, lambda s: s["authentication"].update({"ATVP@alt": {"needs_user_action": True}}))
    starts = []
    page.on(
        "request", lambda r: r.method == "POST" and "/api/downloader/authentication/" in r.url and starts.append(r.url)
    )
    page.goto(f"{server.url}/#/")
    page.locator("[data-home-hero]").click()
    expect(page).to_have_url(re.compile(r"#/services$"))
    sheet = page.get_by_role("dialog")
    expect(sheet).to_contain_text("Sign in to Apple TV+ on the alt worker")  # not a Services screen with nothing open
    page.wait_for_function(SETTLED)
    assert_accessible(page)
    assert not starts  # this server cannot sign a worker in, so it does not try
    sheet.get_by_role("button", name="Done").click()
    expect(page.get_by_role("dialog")).to_have_count(0)


def test_a_failing_series_is_featured(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    _with_state(page, server, lambda s: s.update(health={"900001": {"failing": 3, "cause": "Licence refused"}}))
    page.goto(f"{server.url}/#/")
    hero = page.locator("[data-home-hero]")
    expect(hero).to_contain_text("Failing downloads")  # before what downloads or airs next
    expect(hero).to_contain_text("Licence refused")
    expect(hero).to_have_attribute("href", "#/series/900001")
    page.wait_for_function(SETTLED)
    assert_accessible(page)


@MELBOURNE
def test_a_broadcast_schedule_dates_the_tile_and_the_series_page(downstream, tmp_path, page):
    """#250: a series with its own schedule shows the evening the server releases it on, not Sonarr's date."""
    config = configured(tmp_path)
    config["settings"]["timezone"] = "Australia/Melbourne"
    evening = NOW.astimezone(MEL).date() + timedelta(days=2)  # Sonarr has S01E05 a week from now
    config["series"][900001]["broadcast"] = {
        "start": evening.isoformat(),
        "time": "20:30",
        "every": "daily",
        "from": "S01E05",
    }
    server = opened(downstream, tmp_path, page, config=config)
    tile = page.locator('.lib-tile[data-item-key="900001"]')
    expect(tile).to_contain_text(f"{evening:%a} 20:30")
    page.goto(f"{server.url}/#/series/900001")
    ep5 = page.locator('[data-episode-row="1005"]')
    expect(ep5).to_contain_text(re.compile(rf"{evening.day} {evening:%b}.* 20:30"))
    sonarrs = (NOW + timedelta(days=7)).astimezone(MEL)
    expect(ep5).not_to_contain_text(f"{sonarrs.day} {sonarrs:%b}")


@MELBOURNE
def test_an_episode_aired_but_not_out_yet_is_next_not_missing(downstream, tmp_path, page):
    """#250: S01E05 airs at 07:00 but the service has it at 09:30: at 07:10 it is still the next one, not missing."""
    config = configured(tmp_path)
    config["settings"]["timezone"] = "Australia/Melbourne"
    evening = NOW.astimezone(MEL).date() + timedelta(days=2)
    config["series"][900001].update(
        release_time="09:30",
        broadcast={"start": evening.isoformat(), "time": "07:00", "every": "daily", "from": "S01E05"},
    )
    server = signed_in(downstream, tmp_path, page, config)
    page.clock.set_fixed_time(datetime(evening.year, evening.month, evening.day, 7, 10, tzinfo=MEL))
    page.goto(f"{server.url}/#/series/900001")
    ep5 = page.locator('[data-episode-row="1005"]')
    expect(ep5).to_contain_text("S01E05")
    expect(ep5).to_contain_text("09:30")
    expect(ep5).not_to_contain_text("Missing")
    expect(page.locator('[data-episode-row="1004"]')).to_contain_text("Missing")
    expect(page.locator("[data-batch-missing]")).to_have_text("Missing (2)")


def test_series_and_episodes_separate_service_samples_from_disk_and_omit_negative_labels(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    aired_s2 = (NOW - timedelta(days=2)).isoformat().replace("+00:00", "Z")
    server.sonarr.added.append(
        {
            "id": 1021,
            "seriesId": 1,
            "seasonNumber": 2,
            "episodeNumber": 1,
            "title": "Season Two Opener",
            "airDateUtc": aired_s2,
            "airDate": aired_s2[:10],
            "hasFile": False,
            "monitored": True,
            "episodeFileId": 0,
        }
    )
    show = server.config()["series"][900001]
    server.web.keep_service_list(
        900001,
        show,
        {
            "available": {str(1000 + n): {"service": f"S01E0{n}"} for n in range(1, 5)},
            "titles": [{"key": f"S01E0{n}"} for n in range(1, 5)],
        },
        qualities={"1": {"video": "2160p HEVC DV", "audio": "EC3 5.1 Atmos"}, "2": {"video": "720p AVC SDR"}},
    )
    changed(
        page,
        "series/1/episodes",
        lambda rows: [
            {**r, "file": {"height": 720, "video": "H.264", "size": 1_200_000_000}} if r["id"] == 1001 else r
            for r in rows
        ],
    )
    page.goto(f"{server.url}/#/series/900001")
    expect(page.locator("main")).not_to_contain_text("Not on")
    page.locator('[data-season-tab="1"]').click()
    expect(page.locator('[data-episode-row="1001"]')).to_contain_text("720p")
    page.locator('[data-ep-pick="1001"]').click()
    dialog = page.locator("dialog.detail-dialog[open]")
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("On disk · 720p")
    expect(dialog).to_contain_text("1080p")
    expect(dialog).not_to_contain_text("2160p")
    expect(dialog).not_to_contain_text("Not on")
    dialog.get_by_role("button", name="Replace").click()
    expect(dialog).to_contain_text("Replace preview")
    expect(dialog).to_contain_text("720p")
    expect(dialog).to_contain_text("1080p")
    expect(dialog).not_to_contain_text("2160p")
    dialog.get_by_role("button", name="Close").click()
    expect(dialog).to_be_hidden()
    page.wait_for_function(SETTLED)
    assert_accessible(page)

    page.goto(f"{server.url}/#/series/900001/episodes")
    expect(page.locator('[data-sq="1"] .qpill')).to_have_text(
        ["2160p", "H.265", "Dolby Vision", "Dolby Digital+", "5.1", "ATMOS"]
    )
    expect(page.locator('[data-sq="2"]')).to_be_empty()
    # Only episode 1 has been checked. A season sample does not verify episode 3.
    third = page.locator('[data-ep="1003"] .qavail')
    expect(third.get_by_role("img", name="Apple TV+")).to_be_visible()
    expect(third).not_to_contain_text("2160p")
    expect(page.locator('[data-ep="1021"] .qavail')).to_have_count(0)
    page.locator('.tick[data-kind="disk"][value="1001"]').check()
    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Replace 1 Episode").click()
    ep_confirm = page.get_by_role("alertdialog", name="Replace 1 Episode?")
    expect(ep_confirm).to_contain_text("Replaces the file on disk of S01E01 Episode 1.")
    expect(ep_confirm).to_contain_text("On disk: 720p · H.264 · 1.2 GB")
    expect(ep_confirm).to_contain_text("Apple TV+ 1080p")
    expect(ep_confirm).not_to_contain_text("season sample")
    ep_confirm.get_by_role("button", name="Cancel").click()
    expect(page.get_by_role("alertdialog")).to_have_count(0)
    page.wait_for_function(SETTLED)
    assert_accessible(page)


def test_check_episodes_preserves_cached_qualities_then_updates_with_fresh_probe(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    show = server.config()["series"][900001]
    server.web.keep_service_list(
        900001,
        show,
        {
            "available": {str(1000 + n): {"service": f"S01E0{n}"} for n in range(1, 5)},
            "titles": [{"key": f"S01E0{n}"} for n in range(1, 5)],
        },
        qualities={"1": {"video": "720p AVC SDR", "audio": "AAC 2.0"}},
    )
    page.goto(f"{server.url}/#/series/900001/episodes")
    expect(page.locator('[data-sq="1"] .qpill').first).to_have_text("720p")
    q_routes = held(page, "probe/qualities")
    page.goto(f"{server.url}/#/series/900001")
    page.locator('[data-ep-pick="1003"]').click()
    dialog = page.locator("dialog.detail-dialog[open]")
    expect(dialog).to_contain_text("Available · Apple TV+ · 1080p")
    dialog.get_by_role("button", name="Close").click()

    stan = {"service": "STAN", "status": "found", "seasons": {"1": {"episode_numbers": [1]}}}
    replace(page, r"series/900001/availability(\?cached=1)?", body=json.dumps({"services": [stan]}))
    with (
        page.expect_response(re.compile(r"/api/probe$")),
        page.expect_response(re.compile(r"/api/series/900001/availability$")),
    ):
        page.locator("[data-check]").click()
    until(page, lambda: bool(q_routes))
    # The episode check remains independent of the season sample being refreshed.
    page.locator('[data-ep-pick="1003"]').click()
    expect(dialog).to_contain_text("Available · Apple TV+ · 1080p")
    with page.expect_response(re.compile(r"/api/probe/qualities$")):
        q_routes.pop(0).continue_()
    expect(dialog).to_contain_text("Available · Apple TV+ · 1080p")
    dialog.get_by_role("button", name="Close").click()
    page.goto(f"{server.url}/#/series/900001/episodes")
    expect(page.locator('.ep-sec-head img[src="/services/STAN.png"]')).to_have_count(1)
    expect(page.locator('[data-sq="1"] .qpill').first).to_have_text("1080p")


def test_opening_series_with_unprobed_season_autofills_quality_once(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    show = server.config()["series"][900001]
    server.web.keep_service_list(
        900001,
        show,
        {
            "available": {str(1000 + n): {"service": f"S01E0{n}"} for n in range(1, 5)},
            "titles": [{"key": f"S01E0{n}"} for n in range(1, 5)],
        },
    )
    asked = []
    page.on("request", lambda r: r.url.endswith("/api/probe/qualities") and asked.append(r.post_data_json))
    page.goto(f"{server.url}/#/series/900001")
    until(page, lambda: len(asked) == 1)
    assert asked[0]["seasons"] == [1]
    page.locator('[data-ep-pick="1003"]').click()
    dialog = page.locator("dialog.detail-dialog[open]")
    expect(dialog).to_contain_text("1080p")

    page.reload()
    page.locator('[data-ep-pick="1003"]').click()
    expect(dialog).to_contain_text("1080p")
    page.wait_for_timeout(300)
    assert len(asked) == 1


def test_episodes_screen_preserves_selection_when_quality_arrives_and_skips_failed_season_page(
    downstream, tmp_path, page
):
    config = configured(tmp_path)
    config["series"][900001]["season_pages"] = {
        "1": {"service": "DSNP", "url": "https://www.disneyplus.com/s1"},
        "2": {"service": "ATVP", "url": "https://tv.apple.com/s2"},
    }
    server = signed_in(downstream, tmp_path, page, config)
    s2_ep = {
        "id": 1021,
        "seriesId": 1,
        "seasonNumber": 2,
        "episodeNumber": 1,
        "title": "Season Two Opener",
        "airDateUtc": (NOW - timedelta(days=5)).isoformat(),
        "monitored": True,
        "hasFile": False,
    }
    changed(page, "series/1/episodes", lambda eps: [*eps, s2_ep])
    q_routes = held(page, "probe/qualities")
    # Unprobed series on All Episodes auto-probes and preserves checkboxes ticked while waiting.
    page.goto(f"{server.url}/#/series/900001/episodes")
    until(page, lambda: bool(q_routes))
    box = page.locator('.tick[data-kind="disk"][value="1001"]')
    box.check()
    expect(box).to_be_checked()
    q_routes.pop(0).fulfill(
        json={
            "qualities": {
                "1": {"video": "2160p HEVC DV", "audio": "EC3 5.1 Atmos"},
                "2": {"video": "1080p AVC"},
            },
            "qualities_checked": NOW.isoformat(),
            "available": {"1001": {"service": "S01E01"}, "1021": {"service": "S02E01"}},
            "pages": {"1": {"count": 4}, "2": {"error": "offline"}},
        }
    )
    expect(page.locator('[data-sq="1"] .qpill')).to_have_text(
        ["2160p", "H.265", "Dolby Vision", "Dolby Digital+", "5.1", "ATMOS"]
    )
    expect(page.locator('[data-ep="1001"]').get_by_role("img", name="Disney+")).to_be_visible()
    expect(page.locator('[data-ep="1002"] .qavail')).to_have_count(0)
    expect(box).to_be_checked()
    expect(page.locator('[data-sq="2"]')).to_be_empty()
    expect(page.locator('[data-ep="1021"] .qavail')).to_have_count(0)


def test_service_logos_follow_episode_ids_and_exact_coverage_across_series_views(downstream, tmp_path, screen):
    server = signed_in(downstream, tmp_path, screen)
    listing = {
        "titles": [{"key": "S01E03"}],
        "checked": NOW.isoformat(),
        "available": {"1001": {"source": "ATVP"}, "1003": {"source": "ATVP"}},
        "sources": {
            "ATVP": {
                "service": "ATVP",
                "untrusted": True,
                "available": {
                    "1001": {"service": "S02E01"},
                    "1002": {"service": "S02E02", "match": "title"},
                    "1003": {"service": "S02E03", "match": "title", "same": True},
                },
            },
            "DSNP:first": {"service": "DSNP", "available": {"1003": {}}},
            "DSNP:second": {"service": "DSNP", "available": {"1003": {}}},
            "CONFLICT": {"available": {"1002": {}}, "number_conflicts": [1002]},
            "BAD": {"service": "BAD", "available": {"1002": {}}, "untrusted": True},
            "ERROR": {"service": "ERROR", "available": {"1002": {}}, "error": "offline"},
        },
        "qualities": {
            "1": {
                "service": "DSNP",
                "video": "2160p HEVC DV",
                "by_service": {"ATVP": {"video": "1080p AVC SDR"}, "DSNP": {"video": "2160p HEVC DV"}},
            }
        },
        "elsewhere": {
            "1": {"service": "NF", "count": 1, "episode_titles": {"NF": ["Episode 1"], "BINGE": ["Episode 1"]}}
        },
    }
    replace(screen, "probe/900001", body=json.dumps(listing))
    found = {
        "services": [
            {
                "service": "STAN",
                "status": "found",
                "seasons": {
                    "1": {
                        "episodes": 3,
                        "episode_titles": ["Episode 1", "Episode 4", "Episode 3"],
                        "sample_episode": "S01E04",
                        "quality": {"height": 720},
                    }
                },
            },
            {
                "service": "BINGE",
                "status": "found",
                "seasons": {"1": {"episodes": 4, "episode_numbers": [2], "episode_titles": ["Episode 2", "Episode 2"]}},
            },
            {"service": "HIDDEN", "status": "needs_auth", "seasons": {"1": {"episode_numbers": [2]}}},
        ]
    }
    replace(screen, r"series/900001/availability\?cached=1", body=json.dumps(found))

    def episode_offers(route: Route):
        from urllib.parse import parse_qs, urlsplit

        episode = parse_qs(urlsplit(route.request.url).query)["episode"][0]
        offers = {
            "1001": [("ATVP", "1080p"), ("NF", "1080p"), ("BINGE", "720p")],
            "1003": [("ATVP", "1080p"), ("DSNP", "2160p"), ("STAN", "720p")],
        }.get(episode, [])
        result = {
            "state": "Available" if offers else "Unavailable",
            "offers": [
                {"service": tag, "listing_id": tag, "catalog": "", "code": "S01E0" + episode[-1], "video": resolution}
                for tag, resolution in offers
            ],
            "failures": [],
        }
        route.fulfill(json={"episode": result})

    screen.route(re.compile(r"/api/series/900001/availability\?episode="), episode_offers)
    actions = []
    screen.on("request", lambda r: actions.append(r.url) if r.method == "POST" or "refresh=" in r.url else None)
    screen.goto(f"{server.url}/#/series/900001")
    dialog = screen.locator("dialog.detail-dialog[open]")

    screen.locator('[data-ep-pick="1001"]').click()
    expect(dialog.locator('img[src="/services/ATVP.png"]')).to_have_count(1)
    expect(dialog.locator('img[src="/services/NF.png"]')).to_have_count(1)
    expect(dialog.locator('img[src="/services/BINGE.png"]')).to_have_count(1)
    expect(dialog).to_contain_text("1080p")
    dialog.get_by_role("button", name="Close").click()

    screen.locator('[data-ep-pick="1003"]').click()
    for tag, resolution in (("ATVP", "1080p"), ("DSNP", "2160p"), ("STAN", "720p")):
        expect(dialog.locator(f'img[src="/services/{tag}.png"]')).to_have_count(1)
        expect(dialog).to_contain_text(resolution)
    expect(dialog).not_to_contain_text("AVC")
    dialog.get_by_role("button", name="Close").click()

    screen.locator('[data-ep-pick="1002"]').click()
    expect(dialog).to_contain_text("Unavailable")
    for bad_tag in ("CONFLICT", "BAD", "ERROR", "HIDDEN"):
        expect(dialog.locator(f'img[src="/services/{bad_tag}.png"]')).to_have_count(0)
    dialog.get_by_role("button", name="Close").click()

    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    screen.goto(f"{server.url}/#/series/900001/episodes")
    expect(screen.locator('[data-ep="1003"] .qavail .service-logo')).to_have_count(3)
    expect(screen.locator(".ep-sec-head .service-logo")).to_have_count(5)
    expect(screen.locator('[data-ep="1004"] .qavail')).to_have_text("720p")
    expect(screen.locator('[data-ep="1004"] .service-logo')).to_have_accessible_description(re.compile("S01E04"))
    screen.get_by_role("button", name="Available 3").click()
    expect(screen.locator('[data-ep="1002"]')).to_be_hidden()
    expect(screen.locator('[data-ep="1004"]')).to_be_visible()
    assert not actions
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)


def test_cached_series_setup_keeps_edits_when_state_refresh_fails(downstream, tmp_path, page: Page):
    opened(downstream, tmp_path, page)
    expect(page.locator('.lib-tile[data-item-key="900001"]')).to_be_visible()
    held: list[Route] = []
    page.route("**/api/state", lambda route: held.append(route), times=1)
    page.evaluate("() => { location.hash = '#/series/900001/setup'; }")
    dialog = edit_listing(page)
    series_input = dialog.get_by_label("Listing URL or ID", exact=True)
    expect(series_input).to_be_visible()
    series_input.fill("custom-locator-123")
    wait_until(lambda: bool(held))
    with page.expect_response("**/api/state"):
        held[0].fulfill(status=502, body=DOWN, content_type="text/plain")
    expect(series_input).to_be_visible()
    expect(series_input).to_have_value("custom-locator-123")
    expect(page.locator("#live")).to_contain_text(DOWN)


def test_feature_links_to_the_named_episode(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    changed(page, "state", airing(iso(NOW + timedelta(days=7))))
    page.goto(server.url)
    hero = page.locator("[data-home-hero]")
    expect(hero).to_contain_text("S01E05")
    expect(hero).to_have_attribute("href", "#/series/900001/episodes/1005")
    hero.click()
    expect(page).to_have_url(re.compile(r"/series/900001/episodes/1005$"))


def test_tv_grid_shows_premiere_and_disk_quality(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    changed(page, "state", airing(None, firstAired="2020-02-12T23:00:00Z", missing=0, diskHeights=[720, 1080]))
    page.goto(f"{server.url}/#/series")
    tile = page.locator(".lib-tile").filter(has_text="Harbor Lights")
    expect(tile).to_contain_text("12 Feb 2020")
    expect(tile.locator(".lib-status-pill")).to_have_text("720p–1080p")


def test_matching_does_not_repeat_order(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)
    changed(page, "state", airing(None, orders={"official": "Aired Order"}))
    page.goto(f"{server.url}/#/series/900001")
    dialog = edit_listing(page)
    expect(dialog).to_contain_text("Sonarr · aired order")
    expect(dialog).not_to_contain_text(re.compile("order order", re.I))


def test_library_reads_disk_quality_from_the_episode_cache(downstream, tmp_path, page, monkeypatch):
    server = signed_in(downstream, tmp_path, page)
    episodes = server.sonarr.episodes

    def with_resolution(sid):
        rows = episodes(sid)
        for row in rows:
            if row["hasFile"]:
                row["episodeFile"] = {"mediaInfo": {"resolution": "1920x1080"}}
        return rows

    monkeypatch.setattr(server.sonarr, "episodes", with_resolution)
    premiere = "2020-02-12T23:00:00Z"
    server.sonarr.changed[1] = {"firstAired": premiere}
    state = page.request.get(f"{server.url}/api/state").json()
    assert next(row for row in state["series"] if row["tvdbId"] == 900001)["firstAired"] == premiere
    response = page.request.get(f"{server.url}/api/series/1/episodes")
    assert response.json()[0]["file"]["height"] == 1080
    page.goto(f"{server.url}/#/series")
    expect(page.locator('.lib-tile[data-item-key="900001"]')).to_contain_text("1080p")


def test_premiere_keeps_failure_cause(downstream, tmp_path, page):
    server = signed_in(downstream, tmp_path, page)

    def failing(state):
        state["health"] = {"900001": {"cause": "Service unavailable"}}
        return airing(None, firstAired="2020-02-12T23:00:00Z")(state)

    changed(page, "state", failing)
    page.goto(f"{server.url}/#/series")
    tile = page.locator('.lib-tile[data-item-key="900001"]')
    expect(tile).to_contain_text("12 Feb 2020")
    expect(tile).to_contain_text("Service unavailable")

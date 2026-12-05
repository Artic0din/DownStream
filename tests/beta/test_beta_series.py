"""The Series and Episodes screens (#451): each state of Shelf v6 and each refusal, at 390px and 1280px.

Against the real server and its fakes (Harbor Lights managed, The Long Field not). A state the fakes cannot reach (Sonarr
with no series, Sonarr down, an answer that never comes) is an API answer replaced in the page: what is tested is what
the screen makes of it, the server's words shown as written.
"""
import json
import re

from playwright.sync_api import Page, Route, expect

from beta_harness import PASTED_TITLE, assert_accessible, configured, jobs_for, save_config, wait_until

DOWN = "Sonarr didn't answer: connection refused"  # a server's words for an answer the page shows as written


def opened(downstream, tmp_path, page: Page, where: str = ""):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/series{where}")
    return server


def replace(page: Page, path: str, status: int = 200, body: str | None = None) -> None:
    """The page's answer to path replaced: its body as text, or none at all (still loading)."""
    def answer(route: Route):
        if body is not None:
            route.fulfill(status=status, body=body, content_type="text/plain" if status >= 400 else "application/json")
    page.route(re.compile(rf"/api/{path}$"), answer)


def heading(page: Page, name: str):
    return page.get_by_role("heading", name=name, exact=True)


def test_the_library_searches_and_jumps_to_the_series_not_managed(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen)
    expect(heading(screen, "Managed")).to_be_visible()
    screen.get_by_role("link", name=re.compile("^Not Managed")).click()
    expect(heading(screen, "Not Managed")).to_be_focused()
    if not screen.get_by_role("search").first.is_visible():  # a phone opens its search
        screen.get_by_role("button", name="Search").click()
    box = screen.get_by_role("searchbox").locator("visible=true")
    box.fill("long")
    expect(screen.get_by_role("link", name=re.compile("The Long Field"))).to_be_visible()
    expect(screen.get_by_role("link", name=re.compile("Harbor Lights"))).to_have_count(0)
    box.fill("nothing like it")
    expect(heading(screen, "No Results for “nothing like it”")).to_be_visible()
    assert_accessible(screen)
    screen.get_by_role("button", name="Clear Search").click()
    expect(screen.get_by_role("link", name=re.compile("Harbor Lights"))).to_be_visible()
    expect(box).to_be_focused()  # focus goes back to the search, not lost with the button
    expect(box).to_have_value("")


def test_the_library_says_when_sonarr_has_none_is_down_or_is_still_answering(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    replace(screen, "state")
    screen.goto(f"{server.url}/#/series")
    expect(screen.get_by_role("status").filter(has_text="Loading series")).to_be_attached()
    screen.unroute(re.compile(r"/api/state$"))
    state = screen.request.get(f"{server.url}/api/state").json()
    replace(screen, "state", body=json.dumps({**state, "series": []}))
    screen.reload()
    expect(heading(screen, "No Series in Sonarr")).to_be_visible()
    screen.unroute(re.compile(r"/api/state$"))
    replace(screen, "state", 502, DOWN)
    screen.reload()
    expect(heading(screen, "Can’t Reach Sonarr")).to_be_visible()
    expect(screen.get_by_text(DOWN)).to_be_visible()
    assert_accessible(screen)


def test_a_series_shows_what_is_missing_and_downloads_one(downstream, tmp_path, screen):
    server = opened(downstream, tmp_path, screen, "/900001")
    expect(heading(screen, "Harbor Lights")).to_be_visible()
    expect(heading(screen, "Missing")).to_be_visible()  # E03 and E04 aired without a file
    expect(screen.get_by_role("button", name="Download 2 Episodes")).to_be_visible()
    expect(screen.get_by_text("Not checked yet")).to_be_visible()
    assert_accessible(screen)
    screen.get_by_role("button", name="Download Harbor Lights S01E04").click()
    wait_until(lambda: jobs_for(server, "S01E04"), 15)
    expect(screen.get_by_role("button", name="Download Harbor Lights S01E04")).to_have_count(0)  # its row follows the run
    expect(screen.get_by_role("button", name="Download 1 Episode")).to_be_visible()


def test_a_series_checks_its_service_and_says_why_a_check_failed(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "/900001")
    screen.get_by_role("button", name="Check").click()
    expect(screen.get_by_text(re.compile(r"^Season 1 · 4 episodes$"))).to_be_visible()  # what the service lists
    replace(screen, "probe", 502, "Apple TV+ didn't answer")
    screen.get_by_role("button", name="Check").click()
    expect(screen.get_by_text("Check Failed")).to_be_visible()
    expect(screen.get_by_text("Apple TV+ didn't answer")).to_be_visible()


def test_a_series_whose_episodes_fail_to_load_tries_again(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    replace(screen, r"series/1/episodes", 502, DOWN)
    screen.goto(f"{server.url}/#/series/900001")
    expect(screen.get_by_text(DOWN)).to_be_visible()
    assert_accessible(screen)
    screen.unroute(re.compile(r"/api/series/1/episodes$"))
    screen.get_by_role("button", name="Try Again").click()
    expect(screen.get_by_role("button", name="Download 2 Episodes")).to_be_visible()


def test_stop_managing_asks_first(downstream, tmp_path, screen):
    server = opened(downstream, tmp_path, screen, "/900001")
    screen.get_by_role("button", name="Stop Managing").click()
    screen.get_by_role("alertdialog").get_by_role("button", name="Cancel").click()
    expect(screen.get_by_role("alertdialog")).to_have_count(0)
    assert 900001 in server.config()["series"]


def test_set_up_shows_each_refusal_where_it_happened(downstream, tmp_path, screen):
    server = opened(downstream, tmp_path, screen, "/900002")
    expect(heading(screen, "The Long Field")).to_be_visible()
    screen.get_by_label("Series").fill("The Long Field")
    with screen.expect_response(re.compile(r"/api/series/search$")) as searched:
        screen.get_by_role("button", name="Search").click()  # no service chosen yet
    assert searched.value.status == 400
    refusal = searched.value.text()
    expect(screen.get_by_label("Series")).to_have_accessible_description(refusal)
    assert_accessible(screen)
    screen.get_by_label("Series").fill("https://tv.apple.com/show/no-such-series")
    expect(screen.get_by_text(refusal)).to_have_count(0)  # typing takes it back
    screen.get_by_role("button", name=re.compile("^Service")).click()
    screen.get_by_role("option", name=re.compile("Apple TV")).click()
    with screen.expect_response(re.compile(r"/api/probe$")) as checked:
        screen.get_by_role("button", name="Check").click()
    assert not checked.value.ok
    expect(screen.get_by_text(checked.value.text())).to_be_visible()
    assert 900002 not in server.config()["series"]


def test_set_up_results_are_picked_from_the_keyboard(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "/900002")
    screen.get_by_role("button", name=re.compile("^Service")).click()
    screen.get_by_role("option", name=re.compile("Apple TV")).click()
    screen.get_by_label("Series").fill("h")  # the fake finds both series
    screen.get_by_role("button", name="Search").click()
    radios = screen.get_by_role("radio")
    expect(radios).to_have_count(2)
    radios.first.focus()
    screen.keyboard.press("ArrowDown")
    expect(radios.nth(1)).to_be_focused()  # focus stays on the one picked
    expect(radios.nth(1)).to_be_checked()
    expect(screen.get_by_label("Series")).to_have_value(radios.nth(1).get_attribute("value"))


def test_a_save_refused_is_shown_under_save(downstream, tmp_path, screen):
    server = opened(downstream, tmp_path, screen, "/900001/setup")
    screen.get_by_label("Series").fill(PASTED_TITLE)
    screen.get_by_role("button", name="Check").click()
    expect(screen.get_by_role("button", name="Save")).to_be_visible()
    unit = server.config()["series"][900001]
    save_config(screen, server.url, {"series:900001": {**unit, "title": "https://tv.apple.com/show/elsewhere"}})  # another tab
    with screen.expect_response(re.compile(r"/api/config$")) as saved:
        screen.get_by_role("button", name="Save").click()
    assert saved.value.status == 409  # the same key changed both ways
    expect(screen.get_by_text(saved.value.text())).to_be_visible()


def test_episodes_select_a_season_missing_and_say_how_many(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "/900001/episodes")
    expect(heading(screen, "Season 1")).to_be_visible()
    get = screen.get_by_role("toolbar", name="Selection").get_by_role("button", name="Download")
    expect(get).to_be_disabled()
    screen.get_by_role("button", name="Select Missing, Season 1").click()
    expect(screen.get_by_text("2 Selected")).to_be_visible()  # E03 and E04; E05 has not aired, E01 and E02 are on disk
    expect(screen.get_by_role("checkbox")).to_have_count(2)
    expect(get).to_be_enabled()
    assert_accessible(screen)
    screen.get_by_role("button", name="Deselect Missing, Season 1").click()
    expect(screen.get_by_text("Select Episodes")).to_be_visible()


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
    expect(screen.get_by_text(DOWN)).to_be_visible()
    assert_accessible(screen)

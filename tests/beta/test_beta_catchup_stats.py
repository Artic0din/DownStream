"""Catch-Up and Stats (#461), each state the design draws: the real server, some of its answers replaced where the fakes
do not reach the state (a refusal, Sonarr down, no history)."""
import json
import re

import pytest
from playwright.sync_api import Page, expect

from beta_harness import SERIES, assert_accessible, configured, seed_history

REFUSED = "Too many downloads requested at once: wait for some to finish"  # jobs.py capacity refusal, 429
SONARR_DOWN = "Can't reach Sonarr. Check its address in Settings › Sonarr and that Sonarr is running, then try again."


def answer(page: Page, path: str, body, status: int = 200) -> None:
    """The server's answer to /api/<path> replaced: JSON, or its own words (text/plain) when refused."""
    text, kind = (body, "text/plain") if status >= 400 else (json.dumps(body), "application/json")
    page.route(re.compile(rf"/api/{path}(\?.*)?$"), lambda route: route.fulfill(status=status, body=text, content_type=kind))


def both_managed(tmp_path) -> dict:
    """Harbor Lights and The Long Field managed: each misses its E03 (aired 20 days ago) and E04 (3 days ago)."""
    config = configured(tmp_path)
    config["series"][900002] = {"service": "ATVP", "title": SERIES[1][3]}
    return config


def opened(downstream, tmp_path, page: Page, hash: str, config: dict | None = None):
    server = downstream(config or both_managed(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/{hash}")
    return server


def tick(page: Page, name: str):
    return page.get_by_role("checkbox", name=re.compile(name))


def test_catch_up_lists_by_series_and_selects_a_whole_series(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "#/downloads/catchup")
    long_field = screen.get_by_role("region", name="The Long Field")
    expect(long_field.get_by_text("2 Episodes")).to_be_visible()
    expect(tick(screen, "^Harbor Lights Episode 3 S01E03 · Aired")).not_to_be_checked()
    long_field.get_by_role("button", name="Select All of The Long Field").click()
    expect(long_field.get_by_role("checkbox")).to_have_count(2)
    for box in long_field.get_by_role("checkbox").all():
        expect(box).to_be_checked()
    expect(screen.get_by_text("2 Selected")).to_be_visible()
    long_field.get_by_role("button", name="Deselect All of The Long Field").click()
    expect(screen.get_by_text("Select Episodes")).to_be_visible()
    expect(screen.get_by_role("button", name="Download")).to_be_disabled()
    assert_accessible(screen)


def test_catch_up_filters_by_days_and_says_when_nothing_is_missing(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "#/downloads/catchup", configured(tmp_path))
    screen.get_by_label("Aired", exact=True).focus()  # as a person changes it: select_option alone does not focus it
    screen.get_by_label("Aired", exact=True).select_option(label="Last 7 Days")
    expect(tick(screen, "Episode 4")).to_be_visible()
    expect(tick(screen, "Episode 3")).to_have_count(0)  # aired 20 days ago
    expect(screen.get_by_label("Aired", exact=True)).to_be_focused()
    answer(screen, "missing", {"items": []})
    screen.get_by_label("Aired", exact=True).select_option(label="Last 30 Days")
    expect(screen.get_by_role("heading", name="Nothing Missing")).to_be_visible()
    expect(screen.get_by_text("Nothing aired in the last 30 days is missing.")).to_be_visible()
    expect(screen.get_by_role("button", name="Download")).to_have_count(0)  # nothing to pick: no selection either
    assert_accessible(screen)
    screen.get_by_role("button", name="Show All Time").click()
    expect(screen.get_by_role("heading", name="Caught Up")).to_be_visible()
    expect(screen.get_by_label("Aired", exact=True)).to_have_value("")


def test_catch_up_shows_a_refusal_and_keeps_the_selection(downstream, tmp_path, screen):
    answer(screen, "download", REFUSED, 429)
    opened(downstream, tmp_path, screen, "#/downloads/catchup")
    tick(screen, "^Harbor Lights Episode 3").check()
    screen.get_by_role("button", name="Download").click()
    expect(screen.get_by_text("Not Queued")).to_be_visible()
    expect(screen.get_by_text(REFUSED)).to_be_visible()
    expect(screen.locator("#live")).to_have_text(REFUSED)
    expect(tick(screen, "^Harbor Lights Episode 3")).to_be_checked()
    expect(screen.get_by_role("button", name="Download")).to_be_enabled()
    assert_accessible(screen)


def test_catch_up_that_cant_reach_sonarr_says_why(downstream, tmp_path, screen):
    answer(screen, "missing", SONARR_DOWN, 502)
    opened(downstream, tmp_path, screen, "#/downloads/catchup")
    expect(screen.get_by_role("heading", name="Can’t Load Missing Episodes")).to_be_visible()
    expect(screen.get_by_text(SONARR_DOWN)).to_be_visible()
    expect(screen.get_by_role("button", name="Try Again")).to_be_visible()
    assert_accessible(screen)


def test_a_catch_up_download_answered_after_it_was_left_says_nothing(downstream, tmp_path, page):
    page.set_viewport_size({"width": 1280, "height": 800})
    held = []
    page.route(re.compile(r"/api/download$"), lambda route: held.append(route))
    opened(downstream, tmp_path, page, "#/downloads/catchup")
    tick(page, "^Harbor Lights Episode 3").check()
    page.get_by_role("button", name="Download").click()
    page.evaluate("location.hash = '#/series'")  # left before the server answers
    page.wait_for_function("document.title.startsWith('Series')")
    assert held, "the download was not asked"
    held[0].fulfill(status=429, content_type="text/plain", body=REFUSED)
    page.wait_for_timeout(300)
    expect(page.locator("#live")).not_to_have_text(REFUSED)
    expect(page.get_by_text(REFUSED)).to_have_count(0)


@pytest.mark.browser_context_args(timezone_id="Australia/Melbourne")
def test_stats_adds_up_the_history(downstream, tmp_path, screen):
    seed_history(tmp_path)
    opened(downstream, tmp_path, screen, "#/downloads/stats", configured(tmp_path))
    month = screen.get_by_role("region", name="Last 30 Days")
    for value, label in (("3", "Downloaded"), ("1", "Failed"), ("0", "Not Imported"), ("75%", "Succeeded"), ("6 min 40 s", "Average Time")):
        expect(month.get_by_text(label, exact=True).locator("..")).to_contain_text(value)
    expect(screen.get_by_role("region", name="By Week").get_by_role("row")).to_have_count(9)  # its heading and eight weeks
    services = screen.get_by_role("region", name="By Service")
    phone = screen.viewport_size["width"] < 800  # its own stylesheet loaded: a phone's table leaves out the last three columns
    expect(services.get_by_role("columnheader", name="Average")).to_be_visible(visible=not phone)
    expect(services.get_by_role("row", name=re.compile(r"^Apple TV\+ 100% 4 0"))).to_be_visible()
    expect(services.get_by_role("row", name=re.compile(r"^Disney\+ 0% 0 1"))).to_be_visible()
    assert_accessible(screen)


def test_stats_without_history_or_an_answer_say_so(downstream, tmp_path, screen):
    answer(screen, "stats", {"month": {}, "weeks": [], "services": [], "since": None})
    opened(downstream, tmp_path, screen, "#/downloads/stats", configured(tmp_path))
    expect(screen.get_by_role("heading", name="No Downloads Yet")).to_be_visible()
    assert_accessible(screen)
    screen.unroute(re.compile(r"/api/stats(\?.*)?$"))
    answer(screen, "stats", "DownStream stopped answering.", 500)
    screen.reload()
    expect(screen.get_by_role("heading", name="Can’t Load Stats")).to_be_visible()
    expect(screen.get_by_text("DownStream stopped answering.")).to_be_visible()
    assert_accessible(screen)

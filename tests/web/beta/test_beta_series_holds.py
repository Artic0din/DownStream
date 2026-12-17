"""What holds a series' downloads (#498), at 390px and 1280px, against the real server and its fakes: Sonarr numbering
Harbor Lights in another episode order than its numbering was set for, Sonarr not monitoring it, and a remote server's
login question while its listing waits."""

import pytest
from playwright.sync_api import Page, expect

from beta_harness import (
    SONARR_URL,
    assert_accessible,
    configured,
    on_screen,
    wait_until,
)

SETTLED = "() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"

ORDERS = {
    "seasonType": "dvd",
    "seasonTypes": [
        {"type": "official", "name": "Aired"},
        {"type": "dvd", "name": "DVD"},
    ],
}


@pytest.mark.parametrize(
    "numbering, said",
    [
        ({"season_map": {1: 2}}, "Sonarr season 1 is season 2 on"),
        ({"season_offset": 1}, "Seasons moved by +1"),
        ({"episode_map": {"S01E01": "S01E02"}}, "1 episode placed by hand"),
    ],
    ids=["season map", "offset", "episode table"],
)
def test_order_changed_holds_and_keep_numbering_lifts_it(downstream, tmp_path, screen: Page, numbering, said):
    config = configured(tmp_path)
    config["series"][900001].update(numbering, sonarr_order="official")
    server = downstream(config)
    server.sonarr.changed[1] = ORDERS
    server.log_in(screen)

    # Home hero highlights the held series before anything else.
    screen.goto(f"{server.url}/#/")
    hero = screen.locator("[data-home-hero]")
    expect(hero).to_contain_text("New episodes held")
    expect(hero).to_contain_text("Sonarr now numbers it in DVD order")

    # Library card marks Harbor Lights as Held.
    screen.goto(f"{server.url}/#/series")
    tile = screen.locator('.lib-tile[data-item-key="900001"]')
    expect(tile.locator(".lib-status-pill")).to_have_text("Held")
    tile.locator(".lib-open").click()

    # Series detail shows the inline hold banner and opens the side panel to keep numbering.
    banner = screen.locator("[data-match-banner]")
    expect(banner).to_contain_text("New episodes held")
    expect(banner).to_contain_text("Sonarr changed from aired order to DVD order.")
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    banner.get_by_role("button", name="Check numbering").click()

    panel = screen.locator("dialog.match-panel")
    expect(panel).to_be_visible()
    expect(panel).to_contain_text("New episodes held")
    expect(panel).to_contain_text("Sonarr now uses DVD order. Your saved match uses aired order.")
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    panel.get_by_role("button", name="Keep numbering").click()
    expect(panel).to_contain_text("Keep saved numbering?")
    panel.get_by_role("button", name="Keep and resume").click()

    expect(panel).to_have_count(0)
    expect(banner).to_contain_text("Numbering confirmed")
    expect(banner).to_contain_text(said)
    show = server.web.read_config()["series"][900001]
    assert show["sonarr_order"] == "dvd"
    assert (
        server.web.sonarr_sync.order_changed(show, {"title": "Harbor Lights", **ORDERS}) == ""
    )  # the sync downloads it again


def test_unmonitored_series_lists_nothing_missing(downstream, tmp_path, screen: Page):
    server = downstream(configured(tmp_path))
    server.sonarr.changed[1] = {"monitored": False}
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series")
    tile = screen.locator('.lib-tile[data-item-key="900001"]')
    expect(tile.locator(".lib-status-pill")).to_have_text("Unmonitored")
    expect(tile).not_to_contain_text("missing")  # its episodes are not missing: the sync takes none of them
    tile.locator(".lib-open").click()

    expect(on_screen(screen, "Not Monitored in Sonarr")).to_be_visible()
    expect(screen.get_by_role("link", name="Open in Sonarr")).to_have_attribute(
        "href", f"{SONARR_URL}/series/harbor-lights"
    )
    expect(screen.locator('[data-episode-row="1004"] input[type="checkbox"]')).to_be_enabled()  # still pickable by hand
    assert_accessible(screen)


@pytest.mark.parametrize("where", ["", "/setup"], ids=["series", "set-up"])
def test_remote_login_question_is_answered_where_the_check_waits(downstream, tmp_path, screen: Page, where):
    server = downstream(configured(tmp_path))
    server.downloader.remotes = ["vault"]
    server.downloader.logins = [
        {
            "id": "7f3a",
            "service": "ATVP",
            "remote": "vault",
            "prompt": "Enter the 6-digit code sent to your phone",
        }
    ]
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900001{where}")
    if not where:
        screen.get_by_role("button", name="Series setup").click()
    panel = screen.locator("dialog.match-panel")
    expect(panel).to_be_visible()
    panel.get_by_role("button", name="Check match").click()

    question = panel.get_by_role("heading", name="Enter the 6-digit code sent to your phone")
    expect(question).to_be_visible(timeout=10_000)  # the server looks every 3 s, the page every 2 s
    expect(panel.locator(".card.ask .ttl")).to_contain_text("Remote server vault")
    assert_accessible(screen)
    panel.get_by_role("textbox", name="Enter the 6-digit code sent to your phone").fill("481207")
    panel.get_by_role("button", name="Send").click()

    wait_until(lambda: "481207" in server.downloader.answers)
    expect(question).to_have_count(0, timeout=10_000)  # answered: the listing goes on, and ends
    expect(panel.locator(".m31-good")).to_have_text("Season 1 · 4 episodes")  # the listing ended


def test_the_series_own_question_comes_before_one_naming_no_service(downstream, tmp_path, screen: Page):
    server = downstream(configured(tmp_path))
    server.downloader.remotes = ["vault"]
    server.downloader.logins = [
        {"id": "a1", "service": "ATVP", "remote": "vault", "prompt": "Apple TV+ code"},
        {"id": "b2", "service": None, "remote": "vault", "prompt": "Another PIN"},
    ]  # told after: newer in the inbox
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900001/setup")
    wait_until(
        lambda: (
            len([i for i in server.web.sonarr_sync.read_inbox()["items"] if i.get("action", {}).get("kind") == "input"])
            == 2
        ),
        10,
    )
    panel = screen.locator("dialog.match-panel")
    expect(panel).to_be_visible()
    panel.get_by_role("button", name="Check match").click()

    expect(panel.get_by_role("heading", name="Apple TV+ code")).to_be_visible(timeout=10_000)
    expect(panel.get_by_role("heading", name="Another PIN")).to_have_count(0)
    server.downloader.logins[1]["prompt"] = None  # the other listing is not this test's: its question goes
    panel.get_by_role("textbox", name="Apple TV+ code").fill("1234")
    panel.get_by_role("button", name="Send").click()
    wait_until(lambda: "1234" in server.downloader.answers)

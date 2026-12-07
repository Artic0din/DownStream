"""What holds a series' downloads (#498), at 390px and 1280px, against the real server and its fakes: Sonarr numbering
Harbor Lights in another episode order than its numbering was set for, Sonarr not monitoring it, and a remote server's
login question while its listing waits."""

import re

import pytest
from playwright.sync_api import Page, expect

from beta_harness import (
    SONARR_URL,
    assert_accessible,
    configured,
    on_screen,
    wait_until,
)

ORDERS = {
    "seasonType": "dvd",
    "seasonTypes": [
        {"type": "official", "name": "Aired"},
        {"type": "dvd", "name": "DVD"},
    ],
}


def heading(page: Page, name: str):
    return page.get_by_role("heading", name=name, exact=True)


@pytest.mark.parametrize(
    "numbering, said",
    [
        ({"season_map": {1: 2}}, "Sonarr season 1 is season 2 on"),
        ({"season_offset": 1}, "Seasons moved by +1"),
        ({"episode_map": {"S01E01": "S01E02"}}, "1 episode placed by hand"),
    ],
    ids=["season map", "offset", "episode table"],
)
def test_order_changed_holds_and_keep_numbering_lifts_it(
    downstream, tmp_path, screen: Page, numbering, said
):
    config = configured(tmp_path)
    config["series"][900001].update(numbering, sonarr_order="official")
    server = downstream(config)
    server.sonarr.changed[1] = ORDERS
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series")
    feature = screen.locator(".feature")
    expect(
        feature.get_by_text("New Episodes Held")
    ).to_be_visible()  # the library's hero: nothing asks a question
    expect(feature).to_contain_text("Sonarr now numbers it in DVD order")
    expect(screen.locator('.tile[href="#/series/900001"] .flag')).to_have_text("Held")
    feature.get_by_role("link", name="Check Numbering").click()

    expect(on_screen(screen, "New Episodes Held")).to_be_visible()
    expect(
        on_screen(
            screen,
            "Sonarr now numbers Harbor Lights in DVD order. Its numbering was set for aired order.",
        )
    ).to_be_visible()
    expect(screen.locator(".banner + .cell")).to_contain_text(
        said
    )  # what Keep Numbering keeps
    expect(screen.get_by_role("link", name="Set Up Numbering")).to_have_attribute(
        "href", "#/series/900001/setup"
    )
    assert_accessible(screen)
    screen.get_by_role("button", name="Keep Numbering").click()

    expect(on_screen(screen, "New Episodes Held")).to_have_count(0)
    show = server.web.read_config()["series"][900001]
    assert show["sonarr_order"] == "dvd"
    assert (
        server.web.sonarr_sync.order_changed(show, {"title": "Harbor Lights", **ORDERS})
        == ""
    )  # the sync downloads it again


def test_unmonitored_series_lists_nothing_missing(downstream, tmp_path, screen: Page):
    server = downstream(configured(tmp_path))
    server.sonarr.changed[1] = {"monitored": False}
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series")
    tile = screen.locator('.tile[href="#/series/900001"]')
    expect(tile.locator(".flag")).to_have_text("Unmonitored")
    expect(tile.locator(".count")).to_have_count(
        0
    )  # its episodes are not missing: the sync takes none of them
    tile.click()

    expect(on_screen(screen, "Not Monitored in Sonarr")).to_be_visible()
    expect(screen.get_by_role("link", name="Open in Sonarr")).to_have_attribute(
        "href", f"{SONARR_URL}/series/harbor-lights"
    )
    expect(heading(screen, "Missing")).to_have_count(0)
    expect(screen.get_by_role("button", name="Download 2 Episodes")).to_have_count(0)
    expect(
        screen.get_by_role("link", name="All Episodes")
    ).to_be_visible()  # picked by hand, they still download
    assert_accessible(screen)


@pytest.mark.parametrize("where", ["", "/setup"], ids=["series", "set-up"])
def test_remote_login_question_is_answered_where_the_check_waits(
    downstream, tmp_path, screen: Page, where
):
    server = downstream(configured(tmp_path))
    server.unshackle.remotes = ["vault"]
    server.unshackle.logins = [
        {
            "id": "7f3a",
            "service": "ATVP",
            "remote": "vault",
            "prompt": "Enter the 6-digit code sent to your phone",
        }
    ]
    server.web.UNSHACKLE.configure(
        server.web.UNSHACKLE.settings
    )  # its remote servers asked afresh
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900001{where}")
    screen.get_by_role("button", name="Check", exact=True).click()

    question = screen.get_by_role(
        "heading", name="Enter the 6-digit code sent to your phone"
    )
    expect(question).to_be_visible(
        timeout=10_000
    )  # the server looks every 3 s, the page every 2 s
    expect(screen.locator(".card.ask .ttl")).to_contain_text("Remote server vault")
    assert_accessible(screen)
    screen.get_by_role(
        "textbox", name="Enter the 6-digit code sent to your phone"
    ).fill("481207")
    screen.get_by_role("button", name="Send").click()

    wait_until(lambda: "481207" in server.unshackle.answers)
    expect(question).to_have_count(
        0, timeout=10_000
    )  # answered: the listing goes on, and ends
    expect(
        screen.locator("#main").get_by_text(re.compile(r"^Season 1 · \d+ episodes$"))
    ).to_be_visible()  # the listing ended


def test_the_series_own_question_comes_before_one_naming_no_service(
    downstream, tmp_path, screen: Page
):
    server = downstream(configured(tmp_path))
    server.unshackle.remotes = ["vault"]
    server.unshackle.logins = [
        {"id": "a1", "service": "ATVP", "remote": "vault", "prompt": "Apple TV+ code"},
        {"id": "b2", "service": None, "remote": "vault", "prompt": "Another PIN"},
    ]  # told after: newer in the inbox
    server.web.UNSHACKLE.configure(server.web.UNSHACKLE.settings)
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900001")
    wait_until(
        lambda: (
            len(
                [
                    i
                    for i in server.web.sonarr_sync.read_inbox()["items"]
                    if i.get("action", {}).get("kind") == "input"
                ]
            )
            == 2
        ),
        10,
    )
    screen.get_by_role("button", name="Check", exact=True).click()

    expect(screen.get_by_role("heading", name="Apple TV+ code")).to_be_visible(
        timeout=10_000
    )
    expect(screen.get_by_role("heading", name="Another PIN")).to_have_count(0)
    server.unshackle.logins[1]["prompt"] = (
        None  # the other listing is not this test's: its question goes
    )
    screen.get_by_role("textbox", name="Apple TV+ code").fill("1234")
    screen.get_by_role("button", name="Send").click()
    wait_until(lambda: "1234" in server.unshackle.answers)

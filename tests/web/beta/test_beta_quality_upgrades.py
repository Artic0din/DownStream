"""Upgrades and Quality with its ladder editor (#458): each drawn state and each refusal, the core path at 390px and 1280px.

Against the real server and its fakes: Harbor Lights' two files are 720p, below the 1080p ladder's first step, which the
fake service has (beta_harness.FILE_MEDIA, SERVICE_VIDEO). A refusal the fakes cannot reach is an answer replaced in the page.
"""

import json
import re
from datetime import timedelta

import pytest
from playwright.sync_api import Page, Route, expect

from beta_harness import (
    FILM,
    FILM_PAGES,
    NOW,
    SERIES,
    assert_accessible,
    checked,
    jobs_for,
    on_screen,
    save_config,
    upgradable,
    upgrades,
    wait_until,
    with_files,
    with_radarr,
)
from downstream.web.sources import listing_id

SPREAD = "Spread Rechecks must be between 0 and 90"
FULL = "Too many downloads requested at once: wait for some to finish"
CHANGED = (
    "Nothing was replaced: Sonarr's file for The Long Field S01E01 has changed since this list loaded. "
    "Load the list again to see what is still worth replacing."
)  # as web.py file_changed words it
SLOW = 5_000  # the page reads a running check again every 1.5 s
SETTLED = "() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"  # Download's fill, eased in


def heading(page: Page, name: str):
    return page.get_by_role("heading", name=name, exact=True)


def opened(downstream, tmp_path, page: Page, where: str, config: dict | None = None):
    server = downstream(config or upgradable(tmp_path))
    server.web.UPGRADE_PAUSE = 0
    server.log_in(page)
    page.goto(f"{server.url}/#/{where}")
    return server


def pick(page: Page, title: str):
    return page.get_by_role("checkbox", name=re.compile(rf"^Harbor Lights {title}\b"))


def both(config: dict) -> dict:
    """The Long Field managed too: two series cards, so a download asks twice."""
    config["series"][SERIES[1][1]] = {
        "service": "ATVP",
        "title": SERIES[1][3],
        "season_map": {1: SERIES[1][4]},
        "since": (NOW - timedelta(days=60)).isoformat(),
    }
    return config


def test_upgrades_check_then_download_replacing_the_file(downstream, tmp_path, screen):
    server = opened(downstream, tmp_path, screen, "downloads/upgrades")
    expect(heading(screen, "Not Checked Yet")).to_be_visible()
    assert_accessible(screen)
    screen.get_by_role("button", name="Check for Upgrades").click()
    expect(pick(screen, "Episode 1")).to_be_visible(timeout=SLOW)
    expect(on_screen(screen, "Upgrade to 1080p")).to_have_count(2)
    expect(on_screen(screen, re.compile(r"^Checked "))).to_be_visible()
    expect(on_screen(screen, "2 Episodes · 1080p")).to_be_visible()
    expect(screen.locator("[data-get]")).to_be_disabled()
    pick(screen, "Episode 1").check()
    expect(on_screen(screen, "1 Selected")).to_be_visible()
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    screen.locator("[data-get]").click()
    with screen.expect_request(re.compile(r"/api/ui/download$")) as sent:
        screen.get_by_role("dialog", name="Review selection").get_by_role("button", name=re.compile("^Queue ")).click()
    assert sent.value.post_data_json["replace"] is True  # a download that replaces the file, not one beside it
    wait_until(lambda: jobs_for(server, "S01E01"), 15)
    expect(pick(screen, "Episode 1")).to_have_count(0)  # queued: no longer to pick
    expect(pick(screen, "Episode 2")).to_be_visible()


def test_quality_saves_its_settings_and_a_ladder_renamed_with_whoever_uses_it(downstream, tmp_path, screen):
    server = opened(downstream, tmp_path, screen, "settings/quality")
    expect(heading(screen, "Quality")).to_be_visible()
    expect(screen.get_by_role("link", name=re.compile(r"^1080p "))).to_contain_text("Default")
    save = screen.get_by_role("button", name="Save")
    expect(save).to_be_disabled()
    assert_accessible(screen)
    screen.get_by_label("Spread Rechecks").fill("91")
    save.click()
    expect(on_screen(screen, SPREAD)).to_be_visible()  # the server's words, the field as this page names it
    expect(screen.get_by_label("Spread Rechecks")).to_have_value("91")  # the form stays as typed
    screen.get_by_label("Spread Rechecks").fill("50")
    expect(on_screen(screen, SPREAD)).to_have_count(0)
    save.click()
    wait_until(lambda: server.config()["settings"].get("upgrade_recheck_spread") == 50)
    expect(save).to_be_disabled()

    screen.get_by_role("link", name=re.compile(r"^1080p ")).click()
    expect(heading(screen, "1080p")).to_be_visible()
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    screen.get_by_label("Name").fill("Full HD")
    screen.get_by_role("button", name="Move Step 2 Up").click()
    expect(screen.get_by_role("button", name="Move Step 1 Down")).to_be_focused()
    screen.get_by_role("button", name="Save").click()
    expect(heading(screen, "Quality")).to_be_visible()
    saved = server.config()
    assert (
        saved["settings"]["quality_ladder"],
        saved["quality_ladders"][0]["name"],
    ) == ("Full HD", "Full HD")
    assert [s["codec"] for s in saved["quality_ladders"][0]["steps"][:2]] == [
        "HEVC",
        "AVC",
    ]


def test_a_new_ladder_is_created_and_an_unused_one_deleted(downstream, tmp_path, page):
    server = opened(downstream, tmp_path, page, "settings/quality")
    page.get_by_role("link", name="New Quality Priority").click()
    expect(heading(page, "New Quality Priority")).to_be_visible()
    create = page.get_by_role("button", name="Create")
    expect(create).to_be_disabled()  # no name yet
    page.wait_for_function(SETTLED)
    assert_accessible(page)
    page.get_by_label("Name").fill("Small")
    page.get_by_label("Highest Height, Step 1").fill("480")
    expect(on_screen(page, "Up to 480p · Any Range · Any Codec")).to_be_visible()
    page.get_by_role("button", name="Add Step").click()
    expect(page.get_by_label("Codec, Step 2")).to_be_focused()
    page.get_by_label("Codec, Step 2").select_option("HEVC")
    create.click()
    expect(heading(page, "Quality")).to_be_visible()
    assert server.config()["quality_ladders"][-1] == {
        "name": "Small",
        "steps": [
            {"codec": "", "range": "", "min": 0, "max": 480},
            {"codec": "HEVC", "range": "", "min": 0, "max": 0},
        ],
    }

    page.get_by_role("link", name=re.compile(r"^Archival ")).click()
    expect(page.get_by_role("heading", name="Archival", level=1)).to_be_visible()
    expect(on_screen(page, "Not Used")).to_be_visible()
    page.get_by_role("button", name="Delete Quality Priority").click()
    dialog = page.get_by_role("alertdialog", name="Delete Archival?")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Delete").click()
    expect(heading(page, "Quality")).to_be_visible()
    assert [lad["name"] for lad in server.config()["quality_ladders"]] == [
        "1080p",
        "4K, then 1080p",
        "Small",
    ]


def test_deleting_a_ladder_in_use_says_who_stops_using_it(downstream, tmp_path, page):
    server = opened(downstream, tmp_path, page, "settings/quality/0")
    page.get_by_role("button", name="Delete Quality Priority").click()
    dialog = page.get_by_role("alertdialog", name="Delete 1080p?")
    expect(dialog).to_contain_text("Default stops using it.")
    dialog.get_by_role("button", name="Delete").click()
    expect(heading(page, "Quality")).to_be_visible()
    assert server.config()["settings"]["quality_ladder"] == ""
    assert "1080p" not in [lad["name"] for lad in server.config()["quality_ladders"]]


def test_a_ladder_refused_keeps_its_edits_under_the_servers_words(downstream, tmp_path, page):
    opened(downstream, tmp_path, page, "settings/quality/0")
    page.get_by_label("Name").fill("Archival")
    page.get_by_role("button", name="Save").click()
    expect(on_screen(page, "Two quality ladders are named Archival")).to_be_visible()
    page.get_by_label("Name").fill("1080p")
    page.get_by_label("Lowest Height, Step 1").fill("2160")
    page.get_by_role("button", name="Save").click()
    expect(
        on_screen(
            page,
            "The quality ladder 1080p: a step's lowest height is above its highest",
        )
    ).to_be_visible()
    expect(page.get_by_label("Lowest Height, Step 1")).to_have_value("2160")
    page.wait_for_function(SETTLED)
    assert_accessible(page)


def test_a_save_after_a_change_elsewhere_offers_reload(downstream, tmp_path, page):
    server = opened(downstream, tmp_path, page, "settings/quality")
    expect(heading(page, "Quality")).to_be_visible()
    settings = page.request.get(f"{server.url}/api/state").json()["config"]["settings"]
    assert save_config(page, server.url, {"settings": {**settings, "upgrade_max_age_years": 3}}).ok  # another tab
    page.get_by_label("Aired Within").fill("5")
    page.get_by_role("button", name="Save").click()
    expect(on_screen(page, "Not Saved")).to_be_visible()
    page.get_by_role("button", name="Reload").click()
    expect(page.get_by_label("Aired Within")).to_have_value("3")  # the other tab's save, read again


def test_quality_lists_services_series_and_release_groups(downstream, tmp_path, page):
    server = opened(downstream, tmp_path, page, "settings/quality")
    page.get_by_label("Quality Priority for Harbor Lights").select_option("Archival")
    page.get_by_role("checkbox", name="Upgrades for Harbor Lights").uncheck()
    page.get_by_label("Quality Priority for Apple TV+").select_option("off")
    page.get_by_role("switch", name="Replace Other Groups’ Files").check()
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["series"][900001].get("ladder") == "Archival")
    saved = server.config()
    assert saved["series"][900001].get("skip_upgrades") is True
    assert saved["service_defaults"]["ATVP"]["ladder"] == "off"
    assert saved["settings"]["upgrade_other_groups"] is True
    expect(on_screen(page, "No Group")).to_be_visible()
    expect(page.get_by_role("link", name=re.compile(r"^Archival "))).to_contain_text("1 Series")


def test_a_group_set_in_downstream_names_no_screen_the_beta_lacks(downstream, tmp_path, page):
    config = upgradable(tmp_path)
    config["defaults"] = {"--tag": "NTb"}  # an install from before the beta: its group tag, for every series
    opened(downstream, tmp_path, page, "settings/quality", config)
    expect(on_screen(page, "NTb")).to_be_visible()
    expect(on_screen(page, "Download options")).to_have_count(0)


def test_upgrades_says_what_it_did_not_check_and_why(downstream, tmp_path, page):
    config = upgradable(tmp_path)
    config["settings"]["quality_ladder"] = ""
    server = opened(downstream, tmp_path, page, "downloads/upgrades", both(config))
    config = page.request.get(f"{server.url}/api/state").json()["config"]
    expect(heading(page, "Not Checked Yet")).to_be_visible()
    expect(page.get_by_role("region", name=re.compile(r"^Not Checked [0-9]"))).to_have_count(0)
    assert save_config(
        page,
        server.url,
        {"series:900002": {**config["series"]["900002"], "skip_upgrades": True}},
    ).ok
    page.reload()
    expect(page.get_by_role("region", name=re.compile(r"^Not Checked 1"))).to_be_visible()
    expect(page.get_by_role("link", name=re.compile(r"^The Long Field Upgrades Off"))).to_have_attribute(
        "href", "#/settings/quality"
    )
    page.get_by_role("button", name="Check for Upgrades").click()
    expect(pick(page, "Episode 1")).to_be_visible(timeout=SLOW)
    expect(page.get_by_role("checkbox", name=re.compile(r"^The Long Field "))).to_have_count(0)
    assert_accessible(page)


@pytest.mark.parametrize("ladder", ["1080p", "Archival"])
def test_a_season_on_a_service_with_a_ladder_is_checked(downstream, tmp_path, page, ladder):
    config = both(upgradable(tmp_path))
    config["settings"]["quality_ladder"] = ""
    config["service_defaults"] = {"DSNP": {"ladder": ladder}}
    config["series"][900001]["season_pages"] = {"1": {"url": "harbor-lights", "service": "DSNP"}}
    server = opened(downstream, tmp_path, page, "downloads/upgrades", config)
    found = checked(server, page)
    # The Archival ladder puts 720p and 1080p on the same step. The Long Field has no ladder.
    expected = {2001: ("ATVP", ""), 2002: ("ATVP", "")}
    if ladder == "1080p":
        expected.update({1001: ("DSNP", "1080p"), 1002: ("DSNP", "1080p")})
    assert {i["episodeId"]: (i["service"], i["ladder"]) for i in found["items"]} == expected
    page.reload()
    expect(page.get_by_role("checkbox", name=re.compile(r"^The Long Field Episode 1\b"))).to_be_visible()
    expect(pick(page, "Episode 1")).to_have_count(1 if ladder == "1080p" else 0)
    expect(page.get_by_role("region", name=re.compile(r"^Not Checked [0-9]"))).to_have_count(0)


def test_upgrades_checked_with_none_found_says_so(downstream, tmp_path, page):
    server = opened(downstream, tmp_path, page, "downloads/upgrades")
    server.web.UPGRADES_FILE.write_text(json.dumps({"checked": NOW.isoformat(), "items": []}))
    page.reload()
    expect(heading(page, "No Upgrades")).to_be_visible()
    expect(page.get_by_role("button", name="Check", exact=True)).to_be_visible()
    assert_accessible(page)


def test_upgrades_stopped_or_failed_part_way_does_not_say_none(downstream, tmp_path, page):
    server = opened(downstream, tmp_path, page, "downloads/upgrades")
    server.web.UPGRADES_FILE.write_text(json.dumps({"checked": None, "items": [], "stopped": True}))  # a first check
    page.reload()
    expect(heading(page, "Check Stopped")).to_be_visible()
    expect(page.get_by_role("button", name="Check", exact=True)).to_be_visible()
    server.web.UPGRADES_FILE.write_text(json.dumps({"checked": None, "items": []}))  # a first check, Sonarr not reached
    server.web.upgrade_errors = 1
    page.reload()
    expect(heading(page, "Check Incomplete")).to_be_visible()
    expect(page.get_by_role("button", name="Check", exact=True)).to_be_visible()
    expect(on_screen(page, "Some episodes couldn’t be checked.")).to_be_visible()
    expect(heading(page, "No Upgrades")).to_have_count(0)
    assert_accessible(page)
    server.web.UPGRADES_FILE.write_text(json.dumps({"checked": NOW.isoformat(), "items": []}))
    server.web.upgrade_errors = 0
    page.reload()
    expect(heading(page, "No Upgrades")).to_be_visible()


def test_a_series_card_names_each_ladder_its_finds_came_from(downstream, tmp_path, page):
    server = opened(downstream, tmp_path, page, "downloads/upgrades")
    found = checked(server, page)
    found["items"][1]["ladder"] = "Archival"  # a season on its own page, on another ladder
    page.route(re.compile(r"/api/upgrades$"), lambda route: route.fulfill(json=found))
    page.reload()
    expect(on_screen(page, "2 Episodes · 1080p, Archival")).to_be_visible()


def test_downloading_every_tick_keeps_focus_on_the_screen(downstream, tmp_path, page):
    server = opened(downstream, tmp_path, page, "downloads/upgrades")
    checked(server, page)
    page.reload()
    page.get_by_role("button", name="Select All of Harbor Lights").click()
    page.locator("[data-get]").click()
    page.get_by_role("dialog", name="Review selection").get_by_role("button", name=re.compile("^Queue ")).click()
    wait_until(lambda: jobs_for(server, "S01E01") or jobs_for(server, "S01E02"), 15)
    expect(page.get_by_role("heading", name="Upgrades", level=1)).to_be_focused()


def test_a_save_ended_after_leaving_quality_reaches_the_next_screen(downstream, tmp_path, page):
    opened(downstream, tmp_path, page, "settings/quality")
    held = []
    page.route(
        re.compile(r"/api/ui/config$"),
        lambda route: held.append(route) if route.request.method == "PUT" else route.continue_(),
    )
    page.get_by_role("checkbox", name="Upgrades for Harbor Lights").uncheck()
    page.get_by_role("button", name="Save").click()
    expect(page.locator("#f-quality")).to_have_js_property("inert", True)
    page.evaluate("location.hash = '#/settings'")
    expect(page.get_by_role("heading", name="Settings", level=1)).to_be_visible()
    with page.expect_response(lambda r: r.request.method == "PUT"):
        held[0].continue_()
    page.evaluate("location.hash = '#/downloads/upgrades'")  # reads the config the page holds
    expect(page.get_by_role("link", name=re.compile(r"^Harbor Lights Upgrades Off"))).to_be_visible()


def test_upgrades_lists_all_managed_series_with_upgrades_off(downstream, tmp_path, page):
    config = upgradable(tmp_path)
    config["series"][900001] = {"managed": True, "skip_upgrades": True}
    config["series"][900002] = {"service": "ATVP", "title": SERIES[1][3], "skip_upgrades": True}
    opened(downstream, tmp_path, page, "downloads/upgrades", config)
    expect(page.get_by_role("region", name=re.compile(r"^Not Checked 2"))).to_be_visible()
    expect(page.get_by_role("link", name="Harbor Lights Upgrades Off")).to_be_visible()
    expect(page.get_by_role("link", name="The Long Field Upgrades Off")).to_be_visible()


def test_quality_holds_its_form_while_saving_and_keeps_focus(downstream, tmp_path, page):
    opened(downstream, tmp_path, page, "settings/quality")
    held = []
    page.route(
        re.compile(r"/api/ui/config$"),
        lambda route: held.append(route) if route.request.method == "PUT" else route.continue_(),
    )
    spread = page.get_by_label("Spread Rechecks")
    spread.fill("50")
    spread.press("Enter")
    expect(page.locator("#f-quality")).to_have_js_property("inert", True)  # nothing typed now is drawn over
    held[0].continue_()
    expect(page.get_by_label("Spread Rechecks")).to_have_value("50")
    expect(page.get_by_role("heading", name="Quality", level=1)).to_be_focused()


def test_a_running_check_shows_progress_and_stops(downstream, tmp_path, page):
    server = opened(downstream, tmp_path, page, "downloads/upgrades")
    server.web.upgrade_scan.update(running=True, done=1, total=4, series="Harbor Lights")
    page.reload()
    expect(on_screen(page, "Checking Harbor Lights")).to_be_visible()
    expect(page.get_by_role("progressbar", name="Upgrades check")).to_have_attribute("aria-valuenow", "1")
    assert_accessible(page)
    page.get_by_role("button", name="Stop").click()
    expect(on_screen(page, "Stopping")).to_be_visible(timeout=SLOW)
    assert server.web.upgrade_scan["stop"] is True  # asked of the server; the check's own loop is not run here
    server.web.upgrade_scan.update(running=False, series="")
    expect(heading(page, "Not Checked Yet")).to_be_visible(timeout=SLOW)  # stopped before it found anything


def test_a_check_refused_while_one_runs_says_why(downstream, tmp_path, page):
    server = opened(downstream, tmp_path, page, "downloads/upgrades")
    checked(server, page)
    page.reload()
    expect(page.get_by_role("button", name="Check", exact=True)).to_be_visible()
    server.web.upgrade_scan.update(running=True, series="Harbor Lights")  # a scheduled check, started meanwhile
    page.route(
        re.compile(r"/api/upgrades$"),
        lambda route: route.fulfill(
            json={
                **upgrades(server, page),
                "scan": {
                    "running": False,
                    "done": 0,
                    "total": 0,
                    "series": "",
                    "errors": 0,
                    "stopping": False,
                },
            }
        ),
    )
    page.get_by_role("button", name="Check", exact=True).click()
    expect(on_screen(page, "A check of Sonarr is running: Harbor Lights. Try again once it ends.")).to_be_visible()
    server.web.upgrade_scan.update(running=False, series="")


def replacement(episode: int, file: int, title: str) -> dict:
    return {
        "episodeIds": [episode],
        "replace": True,
        "episodeFileIds": {str(episode): file},
        "service": "ATVP",
        "listing_id": listing_id({"service": "ATVP", "title": title}),
    }


def test_a_download_refused_part_way_says_what_was_queued(downstream, tmp_path, page):
    server = downstream(both(upgradable(tmp_path)))
    server.log_in(page)
    checked(server, page)
    asked = []

    def answer(
        route: Route,
    ):  # the first series' episode is taken; the server has no room for the second's
        asked.append(route.request.post_data_json)
        route.fallback() if len(asked) == 1 else route.fulfill(status=429, body=FULL, content_type="text/plain")

    page.route(re.compile(r"/api/ui/download$"), answer)
    page.goto(f"{server.url}/#/downloads/upgrades")
    pick(page, "Episode 1").check()
    page.get_by_role("checkbox", name=re.compile(r"^The Long Field Episode 1\b")).check()
    page.locator("[data-get]").click()
    page.get_by_role("dialog", name="Review selection").get_by_role("button", name=re.compile("^Queue ")).click()
    expect(on_screen(page, "Not Queued")).to_be_visible()
    expect(on_screen(page, FULL)).to_be_visible()
    expect(page.locator("#live")).to_have_text(f"1 episode queued. {FULL}")
    assert asked == [replacement(1001, 1501, SERIES[0][3]), replacement(2001, 2501, SERIES[1][3])]
    expect(
        page.get_by_role("checkbox", name=re.compile(r"^The Long Field Episode 1\b"))
    ).to_be_checked()  # still to send
    wait_until(lambda: jobs_for(server, "S01E01"), 15)


def test_each_series_sends_its_finds_files_and_a_file_changed_since_is_said(downstream, tmp_path, page):
    # #535: Replace sends the file each find was checked against; the server refuses one Sonarr has imported since
    server = downstream(both(upgradable(tmp_path)))
    server.log_in(page)
    checked(server, page)
    asked = []

    def answer(
        route: Route,
    ):  # the first series' episode is still that file; the second's has changed in Sonarr
        asked.append(route.request.post_data_json)
        route.fallback() if len(asked) == 1 else route.fulfill(status=409, body=CHANGED, content_type="text/plain")

    page.route(re.compile(r"/api/upgrades$"), with_files)
    page.route(re.compile(r"/api/ui/download$"), answer)
    page.goto(f"{server.url}/#/downloads/upgrades")
    pick(page, "Episode 1").check()
    page.get_by_role("checkbox", name=re.compile(r"^The Long Field Episode 1\b")).check()
    page.locator("[data-get]").click()
    page.get_by_role("dialog", name="Review selection").get_by_role("button", name=re.compile("^Queue ")).click()
    expect(on_screen(page, CHANGED)).to_be_visible()
    expect(page.locator("#live")).to_have_text(f"1 episode queued. {CHANGED}")
    assert asked == [replacement(1001, 1501, SERIES[0][3]), replacement(2001, 2501, SERIES[1][3])]  # each series' own
    wait_until(lambda: jobs_for(server, "S01E01"), 15)


def test_upgrades_asks_before_replacing_and_sends_the_files_it_listed(downstream, tmp_path, page):
    # #248: the picked episodes listed before any file on disk is replaced; Cancel sends nothing
    server = downstream(both(upgradable(tmp_path)))
    server.log_in(page)
    checked(server, page)
    asked = []
    page.on("request", lambda r: r.url.endswith("/api/ui/download") and asked.append(r.post_data_json))
    page.route(re.compile(r"/api/upgrades$"), with_files)
    page.goto(f"{server.url}/#/downloads/upgrades")
    pick(page, "Episode 1").check()
    page.get_by_role("checkbox", name=re.compile(r"^The Long Field Episode 1\b")).check()
    page.locator("[data-get]").click()
    confirm = page.get_by_role("dialog", name="Review selection")
    expect(confirm).to_contain_text("Harbor Lights")
    expect(confirm).to_contain_text("The Long Field")
    expect(confirm.get_by_text("S01E01", exact=False)).to_have_count(2)
    confirm.get_by_role("button", name="Back").click()
    expect(confirm).to_have_count(0)
    page.wait_for_timeout(300)
    assert not asked  # cancelled: no file replaced
    expect(pick(page, "Episode 1")).to_be_checked()  # still picked, to send once confirmed
    page.locator("[data-get]").click()
    confirm.get_by_role("button", name="Queue 2").click()
    expect(page.locator("#live")).to_have_text("2 episodes queued", timeout=15_000)
    assert asked == [
        replacement(1001, 1501, SERIES[0][3]),
        replacement(2001, 2501, SERIES[1][3]),
    ]  # the files listed when it asked


def test_upgrades_and_quality_that_fail_to_load_try_again(downstream, tmp_path, page):
    server = opened(downstream, tmp_path, page, "settings/quality")
    expect(heading(page, "Quality")).to_be_visible()
    page.route(
        re.compile(r"/api/upgrades(/groups)?$"),
        lambda route: route.fulfill(status=502, body="Sonarr didn't answer", content_type="text/plain"),
    )
    page.goto(f"{server.url}/#/downloads/upgrades")
    expect(heading(page, "Can’t Load Upgrades")).to_be_visible()
    expect(on_screen(page, "Sonarr didn't answer")).to_be_visible()
    page.set_viewport_size({"width": 1280, "height": 800})  # under the hidden Back, as a loaded screen's title sits
    assert page.evaluate("getComputedStyle(document.querySelector('main .titlebar')).paddingTop") == page.evaluate(
        "getComputedStyle(document.documentElement).getPropertyValue('--s8').trim()"
    )
    page.goto(f"{server.url}/#/settings/quality")
    expect(heading(page, "Can’t Load Quality")).to_be_visible()
    expect(page.get_by_role("button", name="Try Again")).to_be_visible()
    assert_accessible(page)


def test_upgrade_review_skips_a_file_changed_before_queueing(downstream, tmp_path, screen):
    server = downstream(upgradable(tmp_path))
    server.log_in(screen)
    checked(server, screen)
    current = upgrades(server, screen)
    asked = []
    screen.route(re.compile("/api/upgrades$"), lambda route: route.fulfill(json=current))
    screen.route(
        re.compile("/api/ui/download$"),
        lambda route: (asked.append(route.request.post_data_json), route.fulfill(json={})),
    )
    screen.goto(f"{server.url}/#/downloads/upgrades")
    screen.get_by_role("button", name="Select eligible").click()
    screen.get_by_role("button", name="Review 2").click()
    dialog = screen.get_by_role("dialog", name="Review selection")
    expect(dialog).to_contain_text("S01E02")
    assert not asked
    next(i for i in current["items"] if i["episodeId"] == 1001)["episodeFileId"] = 8000
    dialog.get_by_role("button", name="Queue 2").click()
    expect(on_screen(screen, re.compile("1 queued · 1 skipped"))).to_be_visible()
    expect(pick(screen, "Episode 1")).not_to_be_checked()
    assert asked == [replacement(1002, 1502, SERIES[0][3])]


def test_movie_search_offers_a_replacement_in_upgrades_until_import(downstream, tmp_path, screen):
    config = with_radarr(tmp_path)
    config["settings"]["movie_quality_ladder"] = "off"
    server = downstream(config)
    film = {**FILM, "hasFile": True, "movieFile": {"id": 5, "mediaInfo": {"resolution": "1920x800"}}}
    server.sonarr.radarr = [film]
    server.log_in(screen)
    screen.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    screen.get_by_role("button", name="Search Services").first.click()
    expect(screen.get_by_role("button", name="Replace from Apple TV+")).to_be_enabled()
    screen.goto(f"{server.url}/#/downloads/upgrades")
    expect(on_screen(screen, "Select Movies")).to_be_visible()
    card = screen.get_by_role("region", name=re.compile("^The Long Harbor"))
    expect(card).to_contain_text("2021")
    expect(card).to_contain_text("1080p on disk")
    expect(card).to_contain_text("Upgrade to 2160p on Apple TV+")
    card.get_by_role("checkbox").check()
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    screen.get_by_role("button", name="Review 1").click()
    confirm = screen.get_by_role("dialog", name="Review selection")
    expect(confirm).to_contain_text("The Long Harbor")
    assert not server.downloader.jobs
    with screen.expect_request(f"**/api/movies/{FILM['tmdbId']}/download") as sent:
        confirm.get_by_role("button", name="Queue 1").click()
    assert sent.value.post_data_json == {
        "service": "ATVP",
        "title": FILM_PAGES["ATVP"],
        "catalog": "subscription",
        "replace": True,
        "movieFileId": 5,
    }
    wait_until(lambda: bool(server.downloader.jobs))
    expect(card).to_be_visible()
    expect(card).to_contain_text("Downloading")
    expect(card.get_by_role("checkbox")).to_have_count(0)
    folder = tmp_path / "downloads" / f"radarr-{FILM['tmdbId']}" / "The Long Harbor (2021)"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "film.mkv").write_bytes(b"upgraded")
    for job in server.downloader.jobs.values():
        job.update(input_prompt=None, status="completed")
    expect(card).to_have_count(0, timeout=15_000)
    assert film["movieFile"]["id"] == 6


def test_mixed_upgrades_with_equal_ids_queue_independently(downstream, tmp_path, page):
    config = with_radarr(tmp_path)
    config["settings"].update(quality_ladder="1080p", movie_quality_ladder="off")
    server = downstream(config)
    server.sonarr.radarr = [
        {**FILM, "tmdbId": 1001, "hasFile": True, "movieFile": {"id": 9, "mediaInfo": {"height": 720}}}
    ]
    server.log_in(page)
    checked(server, page)
    page.goto(f"{server.url}/#/downloads/upgrades")
    expect(on_screen(page, "Select Upgrades")).to_be_visible()
    movie = page.get_by_role("region", name=re.compile("^The Long Harbor")).get_by_role("checkbox")
    episode = pick(page, "Episode 1")
    episode.check()
    expect(movie).not_to_be_checked()
    movie.check()
    page.route(
        "**/api/movies/1001/download", lambda route: route.fulfill(status=409, body=FULL, content_type="text/plain")
    )
    page.get_by_role("button", name="Review 2").click()
    confirm = page.get_by_role("dialog", name="Review selection")
    expect(confirm).to_contain_text("The Long Harbor")
    expect(confirm.locator(".board-row").filter(has_text="Harbor Lights")).to_contain_text("S01E01")
    with page.expect_request("**/api/ui/download") as sent:
        confirm.get_by_role("button", name="Queue 2").click()
    assert sent.value.post_data_json == replacement(1001, 1501, SERIES[0][3])
    expect(on_screen(page, "Not Queued")).to_be_visible()
    expect(on_screen(page, FULL)).to_be_visible()
    expect(movie).to_be_checked()
    expect(episode).to_have_count(0)

"""A series' upgrades on its Detail and Episodes (#497): each state the design draws, at 390px and 1280px.

Against the real server and its fakes: Harbor Lights on the 1080p ladder, its two files 720p (beta_harness.upgradable),
E03 and E04 missing. A check of one series asks only it (POST /api/upgrades/check with series).
"""

import json
import re

import pytest
from playwright.sync_api import Page, Route, expect

from beta_harness import (
    NOW,
    SERIES,
    SONARR_KEY,
    SONARR_URL,
    assert_accessible,
    checked,
    configured,
    jobs_for,
    on_screen,
    upgradable,
    wait_until,
    with_files,
)
from downstream.web.sources import listing_id

APPLE = {"service": "ATVP", "title": SERIES[0][3]}
DISNEY = {"service": "DSNP", "title": "harbor-lights"}

SLOW = 5_000  # a running check is read again every 1.5 s
BETTER = "Upgrade to 1080p"
SETTLED = "() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"
BUSY = "A check of Sonarr is running: The Long Field. Try again once it ends."


def opened(
    downstream,
    tmp_path,
    page: Page,
    where: str = "",
    config: dict | None = None,
    before=None,
):
    server = downstream(config or upgradable(tmp_path))
    server.web.UPGRADE_PAUSE = 0
    server.log_in(page)
    if before:
        before(server)
    with page.expect_response(re.compile(r"/api/upgrades\?tvdb=900001")):  # its upgrades read: what is drawn is final
        page.goto(f"{server.url}/#/series/900001{where}")
    if where == "/episodes":
        expect(page.get_by_role("heading", name="Season 1", exact=True)).to_be_visible()
    else:
        expect(page.get_by_role("button", name="Season 1", exact=True)).to_be_visible()
    return server


def test_a_series_checks_for_upgrades_and_opens_them(downstream, tmp_path, screen):
    server = opened(downstream, tmp_path, screen)
    expect(screen.locator("[data-batch-upgrades]")).to_be_disabled()
    check = screen.get_by_role("button", name="Check for Upgrades")
    expect(check).to_be_visible()  # never checked
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    with screen.expect_request(re.compile(r"/api/upgrades/check$")) as asked:
        check.click()
    assert asked.value.post_data_json == {"series": [900001]}  # this series only
    found = screen.get_by_role("link", name="2 Upgrades")
    expect(found).to_be_visible(timeout=SLOW)
    expect(screen.locator("#live")).to_have_text("2 upgrades found")
    expect(screen.locator("[data-batch-upgrades]")).to_have_text("Upgrades (2)")
    for episode_id in (1001, 1002):
        row = screen.locator(f'[data-episode-row="{episode_id}"]')
        expect(row).to_contain_text("Upgrade")
        expect(row).to_contain_text(BETTER)
        expect(row).not_to_contain_text("→")
        expect(row).not_to_contain_text("AVC")
    assert_accessible(screen)
    found.click()
    expect(screen.get_by_role("heading", name="Episodes", exact=True)).to_be_visible()
    expect(on_screen(screen, BETTER)).to_have_count(2)  # an episode whose file can be bettered says so
    expect(screen.get_by_role("button", name="Select Upgrades, Season 1")).to_be_visible()
    expect(screen.get_by_role("button", name="Select Missing, Season 1")).to_be_visible()
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    screen.emulate_media(color_scheme="dark")
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)
    screen.goto(f"{server.url}/#/downloads/upgrades")
    upgrades = screen.locator(".scards .tick")
    expect(upgrades).to_have_count(2)
    assert sorted(upgrades.evaluate_all("inputs => inputs.map(i => i.value)")) == ["1001", "1002"]


def apple_upgrades():
    return {
        "episodeIds": [1001, 1002],
        "replace": True,
        "episodeFileIds": {"1001": 1501, "1002": 1502},
        "service": "ATVP",
        "listing_id": listing_id(APPLE),
    }


def test_episodes_download_a_mixed_selection_each_the_right_way(downstream, tmp_path, screen):
    server = opened(
        downstream,
        tmp_path,
        screen,
        "/episodes",
        before=lambda server: (
            checked(server, screen),
            screen.route(re.compile(r"/api/upgrades\?tvdb="), with_files),
        ),
    )
    asked = []
    screen.on(
        "request",
        lambda r: asked.append(r.post_data_json) if r.url.endswith("/api/ui/download") else None,
    )
    screen.get_by_role("button", name="Select Upgrades, Season 1").click()
    expect(screen.get_by_role("button", name="Deselect Upgrades, Season 1")).to_be_visible()
    screen.get_by_role("checkbox", name=re.compile("S01E03")).check()
    bar = screen.get_by_role("toolbar", name="Selection")
    expect(bar.get_by_role("status")).to_have_text("3 Selected")
    screen.wait_for_function(SETTLED)  # Download's fill eased in: scanned mid-way, its contrast is the animation's
    assert_accessible(screen)
    bar.get_by_role("button", name="Review 3 Episodes").click()  # a mix: each kind listed first (#193)
    confirm = screen.get_by_role("alertdialog", name="Download 3 Episodes?")
    expect(confirm).to_contain_text("Downloads S01E03")
    expect(confirm).to_contain_text(re.compile(r"Upgrades the file on disk of S01E01 .*, S01E02 "))
    confirm.get_by_role("button", name="Download").click()
    expect(screen.locator("#live")).to_have_text("3 episodes queued")
    # the missing one beside nothing; the upgrades replacing their files, each the file its find was for (#535)
    assert asked == [{"episodeIds": [1003]}, apple_upgrades()]
    expect(screen.get_by_role("checkbox", name=re.compile("S01E0[123]"))).to_have_count(0)  # queued: no longer to pick
    wait_until(lambda: jobs_for(server, "S01E03"), 15)


def test_upgrades_alone_are_confirmed_before_their_files_are_replaced(downstream, tmp_path, page):
    opened(
        downstream,
        tmp_path,
        page,
        "/episodes",
        before=lambda server: (checked(server, page), page.route(re.compile(r"/api/upgrades\?tvdb="), with_files)),
    )
    asked = []
    page.on("request", lambda r: asked.append(r.post_data_json) if r.url.endswith("/api/ui/download") else None)
    page.get_by_role("button", name="Select Upgrades, Season 1").click()
    upgrade = page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Upgrade 2 Episodes")
    upgrade.click()  # upgrades alone replace files on disk too (#193)
    confirm = page.get_by_role("alertdialog", name="Upgrade 2 Episodes?")
    expect(confirm).to_contain_text(re.compile(r"Upgrades the file on disk of S01E01 .*, S01E02 "))
    confirm.get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(300)
    assert not asked  # cancelled: no file replaced
    upgrade.click()
    page.get_by_role("alertdialog").get_by_role("button", name="Upgrade").click()
    expect(page.locator("#live")).to_have_text("2 episodes queued")
    assert asked == [apple_upgrades()]


def test_a_running_check_of_the_series_shows_and_stops(downstream, tmp_path, screen):
    server = opened(
        downstream,
        tmp_path,
        screen,
        before=lambda server: server.web.upgrade_scan.update(running=True, done=1, total=2, series="Harbor Lights"),
    )
    expect(on_screen(screen, "Checking for Upgrades")).to_be_visible()
    assert_accessible(screen)
    screen.emulate_media(color_scheme="dark")
    assert_accessible(screen)
    screen.get_by_role("button", name="Stop", exact=True).click()
    expect(on_screen(screen, "Stopping")).to_be_visible(timeout=SLOW)
    assert server.web.upgrade_scan["stop"] is True  # asked of the server; the check's own loop is not run here
    server.web.upgrade_scan.update(running=False, series="")
    expect(screen.get_by_role("button", name="Check for Upgrades")).to_be_visible(
        timeout=SLOW
    )  # stopped before it reached it


def test_checked_with_none_found_shows_nothing(downstream, tmp_path, screen):
    def none_found(server):
        server.web.upgrades_file().write_text(
            json.dumps(
                {
                    "checked": NOW.isoformat(),
                    "items": [],
                    "series_checked": {"900001": NOW.isoformat()},
                }
            )
        )

    opened(downstream, tmp_path, screen, before=none_found)
    expect(screen.get_by_role("button", name="Check for Upgrades")).to_have_count(0)
    expect(screen.locator("main").get_by_role("link", name=re.compile("Upgrade"))).to_have_count(0)
    assert_accessible(screen)


@pytest.mark.parametrize("override", [False, True])
def test_without_a_ladder_higher_resolution_still_needs_approval(downstream, tmp_path, screen, override):
    config = configured(tmp_path)
    if override:
        config["settings"]["quality_ladder"] = "Archival"
        config["series"][900001]["ladder"] = "off"
    server = opened(downstream, tmp_path, screen, config=config)
    screen.get_by_role("button", name="Check for Upgrades").click()
    expect(screen.get_by_role("link", name="2 Upgrades")).to_be_visible(timeout=SLOW)
    expect(screen.locator('[data-episode-row="1001"]')).to_contain_text(BETTER)
    assert not server.downloader.jobs
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)


def test_a_series_with_upgrades_off_offers_no_check(downstream, tmp_path, screen):
    config = upgradable(tmp_path)
    config["series"][900001]["skip_upgrades"] = True
    opened(downstream, tmp_path, screen, config=config)
    expect(screen.get_by_role("button", name="Check for Upgrades")).to_have_count(0)


def test_a_series_in_another_sonarr_follows_its_ladder(downstream, tmp_path, page):
    def only_there(ladder: str):
        def answer(
            route: Route,
        ):  # as /api/state lists a series only another Sonarr has
            state = route.fetch().json()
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
            route.fulfill(json=state)

        config = upgradable(tmp_path)
        config["settings"]["sonarrs"] = [
            {
                "name": "sonarr-4k",
                "url": SONARR_URL,
                "api_key": SONARR_KEY,
                "quality_ladder": ladder,
            }
        ]
        return config, lambda server: page.route(re.compile(r"/api/state$"), answer)

    config, before = only_there("")  # no ladder chosen for it: a check would be refused
    opened(downstream, tmp_path, page, config=config, before=before)
    expect(page.get_by_role("button", name="Check for Upgrades")).to_have_count(0)
    config, before = only_there("1080p")
    page.unroute(re.compile(r"/api/state$"))
    opened(downstream, tmp_path, page, config=config, before=before)
    with page.expect_request(re.compile(r"/api/upgrades/check$")) as asked:
        page.get_by_role("button", name="Check for Upgrades").click()
    assert asked.value.post_data_json == {"series": [900001], "sonarr": "sonarr-4k"}


def test_a_check_refused_says_why_under_missing(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen)
    screen.route(
        re.compile(r"/api/upgrades/check$"),
        lambda route: route.fulfill(status=409, body=BUSY, content_type="text/plain"),
    )
    screen.get_by_role("button", name="Check for Upgrades").click()
    expect(on_screen(screen, BUSY)).to_be_visible()
    expect(screen.get_by_role("button", name="Check for Upgrades")).to_be_visible()  # to try again


def test_another_sonarrs_check_of_the_same_title_is_not_shown(downstream, tmp_path, page):
    server = opened(
        downstream,
        tmp_path,
        page,
        before=lambda server: server.web.upgrade_scan.update(running=True, series="Harbor Lights", sonarr="4K"),
    )
    expect(
        page.get_by_role("button", name="Check for Upgrades")
    ).to_be_visible()  # its own Stop would stop the other Sonarr's
    expect(on_screen(page, "Checking for Upgrades")).to_have_count(0)
    server.web.upgrade_scan.update(running=False, series="", sonarr="")


def test_a_full_check_with_nothing_to_better_counts_as_checked(downstream, tmp_path, page):
    def full(
        server,
    ):  # a full check that listed no file of it: every file on its ladder's best step
        server.web.upgrades_file().write_text(json.dumps({"checked": NOW.isoformat(), "items": [], "scanned": []}))

    opened(downstream, tmp_path, page, before=full)
    expect(page.get_by_role("button", name="Check for Upgrades")).to_have_count(0)


def open_with_disney_offer(downstream, tmp_path, page, height):
    config = configured(tmp_path)
    config["series"][900001].update(
        sources=[APPLE, DISNEY], service_priority=["ATVP", "DSNP"], upgrade_by_service_priority=True
    )

    def tracks(server):
        server.downloader.tracks_payload_by_source["DSNP", DISNEY["title"], "S01E01"] = {
            "video": [{"height": height, "codec": "HEVC", "range": "DV"}]
        }

    return opened(downstream, tmp_path, page, config=config, before=tracks)


def test_season_upgrade_confirms_the_exact_file_and_service_then_shows_queued(downstream, tmp_path, screen):
    items = [
        {
            "episodeId": 1001,
            "episodeFileId": 1501,
            "file": "720p AVC SDR",
            "better": "2160p HEVC DV",
            "service": "DSNP",
            "listing_id": listing_id(DISNEY),
        },
        {
            "episodeId": 1002,
            "episodeFileId": 1502,
            "file": "1080p AVC SDR",
            "better": "1080p AVC SDR",
            "current_service": "DSNP",
            "service": "ATVP",
            "listing_id": listing_id(APPLE),
            "upgrade_reason": "service",
        },
    ]
    screen.route("**/api/upgrades?tvdb=900001", lambda route: route.fulfill(json={"items": items, "scanned": True}))
    calls = []
    screen.route(
        "**/api/ui/download", lambda route: (calls.append(route.request.post_data_json), route.fulfill(json={}))
    )
    open_with_disney_offer(downstream, tmp_path, screen, 2160)
    for n, (tag, label, confirmation) in enumerate(
        (
            ("DSNP", "Upgrade to 2160p", "Upgrade to 2160p on Disney+"),
            ("ATVP", "Preferred service", "Switch to Apple TV+"),
        ),
        1,
    ):
        ep_id = 1000 + n
        row = screen.locator(f'[data-episode-row="{ep_id}"]')
        expect(row).to_contain_text(label)
        pick = row.locator(f'[data-ep-pick="{ep_id}"]')
        pick.click()
        dialog = screen.locator("dialog.detail-dialog[open]")
        expect(dialog.locator(f'img[src="/services/{tag}.png"]')).to_have_count(1)
        dialog.locator(f'[data-offer-action="{tag}"]').click()
        expect(dialog).to_contain_text(confirmation)
        dialog.get_by_role("button", name="Close").click()
        expect(dialog).to_have_count(0)
        assert len(calls) == n - 1
        pick.click()
        dialog.locator(f'[data-offer-action="{tag}"]').click()
        dialog.locator("[data-quick-confirm]").click()
        expect(row).to_contain_text("Queued")
        expect(row).not_to_contain_text(label)
        expect(pick).to_have_count(0)
        assert len(calls) == n
        assert calls[-1] == {
            "episodeIds": [ep_id],
            "episodeFileIds": {str(ep_id): 1500 + n},
            "replace": True,
            "service": tag,
            "listing_id": listing_id(DISNEY if tag == "DSNP" else APPLE),
        }
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)


def test_same_resolution_upgrade_names_the_improvement(downstream, tmp_path, page):
    item = {
        "episodeId": 1001,
        "episodeFileId": 1501,
        "file": "720p AVC SDR",
        "better": "720p HEVC DV",
        "service": "DSNP",
        "listing_id": listing_id(DISNEY),
    }
    page.route("**/api/upgrades?tvdb=900001", lambda route: route.fulfill(json={"items": [item], "scanned": True}))
    open_with_disney_offer(downstream, tmp_path, page, 720)
    row = page.locator('[data-episode-row="1001"]')
    expect(row).to_contain_text("Upgrade to Dolby Vision")
    row.locator('[data-ep-pick="1001"]').click()
    dialog = page.locator("dialog.detail-dialog[open]")
    expect(dialog.get_by_role("img", name="Disney+")).to_be_visible()
    dialog.locator('[data-offer-action="DSNP"]').click()
    expect(dialog).to_contain_text("Upgrade to Dolby Vision on Disney+")


def test_season_does_not_offer_a_running_or_replaced_upgrade(downstream, tmp_path, page):
    items = [
        {"episodeId": 1001, "episodeFileId": 1501, "running": True, "service": "ATVP", "better": "2160p"},
        {"episodeId": 1002, "episodeFileId": 42, "service": "ATVP", "better": "2160p"},
    ]
    page.route("**/api/upgrades?tvdb=900001", lambda route: route.fulfill(json={"items": items, "scanned": True}))
    opened(downstream, tmp_path, page)
    expect(page.locator("[data-batch-upgrades]")).to_be_disabled()
    expect(page.locator('[data-episode-row="1001"]')).to_contain_text("Downloading")
    expect(page.locator('[data-ep-pick="1001"]')).to_have_count(0)
    page.locator('[data-ep-pick="1002"]').click()
    expect(page.locator("dialog.detail-dialog[open] [data-offer-action]")).to_have_text("Replace")
    page.locator("dialog.detail-dialog[open]").get_by_role("button", name="Close").click()
    expect(page.get_by_role("main").get_by_role("link", name=re.compile("Upgrade"))).to_have_count(0)


def test_all_episodes_confirms_and_queues_each_upgrade_on_its_own_service(downstream, tmp_path, page):
    items = [
        {"episodeId": 1001, "episodeFileId": 1501, "service": "ATVP", "file": "720p", "better": "1080p"},
        {"episodeId": 1002, "episodeFileId": 1502, "service": "DSNP", "file": "720p", "better": "2160p"},
    ]
    page.route("**/api/upgrades?tvdb=900001", lambda route: route.fulfill(json={"items": items, "scanned": True}))
    calls = []
    page.route("**/api/ui/download", lambda route: (calls.append(route.request.post_data_json), route.fulfill(json={})))
    opened(downstream, tmp_path, page, "/episodes")
    page.get_by_role("button", name="Select Upgrades, Season 1").click()
    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Upgrade 2 Episodes").click()
    dialog = page.get_by_role("alertdialog")
    expect(dialog).to_contain_text("Upgrade to 1080p on Apple TV+")
    expect(dialog).to_contain_text("Upgrade to 2160p on Disney+")
    dialog.get_by_role("button", name="Upgrade").click()
    expect(page.locator("#live")).to_have_text("2 episodes queued")
    assert calls == [
        {"episodeIds": [1001], "episodeFileIds": {"1001": 1501}, "service": "ATVP", "replace": True},
        {"episodeIds": [1002], "episodeFileIds": {"1002": 1502}, "service": "DSNP", "replace": True},
    ]


@pytest.mark.parametrize("bulk", [False, True])
def test_offer_changed_while_confirming_queues_nothing(downstream, tmp_path, page, bulk):
    items = [
        {"episodeId": 1001, "episodeFileId": 1501, "service": "ATVP", "file": "720p", "better": "1080p"},
        {"episodeId": 1002, "episodeFileId": 1502, "service": "ATVP", "file": "720p", "better": "1080p"},
    ]
    calls = []
    page.route("**/api/ui/download", lambda route: (calls.append(route.request.post_data_json), route.fulfill(json={})))
    page.route("**/api/upgrades?tvdb=900001", lambda route: route.fulfill(json={"items": items, "scanned": True}))
    page.route("**/api/upgrades", lambda route: route.fulfill(json={"scan": {"running": True}}))
    opened(downstream, tmp_path, page, "/episodes" if bulk else "")
    if bulk:
        page.get_by_role("button", name="Select Upgrades, Season 1").click()
        page.get_by_role("button", name="Upgrade 2 Episodes").click()
        dialog = page.get_by_role("alertdialog")
        expect(dialog).to_contain_text("Upgrade to 1080p on Apple TV+")
        items[0]["service"] = "DSNP"
        expect(page.locator('.qavail img[src="/services/DSNP.png"]').first).to_be_attached()
        dialog.get_by_role("button", name="Upgrade").click()
    else:
        page.locator('[data-ep-pick="1001"]').click()
        dialog = page.locator("dialog.detail-dialog[open]")
        dialog.locator('[data-offer-action="ATVP"]').click()
        expect(dialog).to_contain_text("Upgrade to 1080p on Apple TV+")
        items[0]["service"] = "DSNP"
        with page.expect_response(re.compile(r"/api/upgrades\?tvdb=900001")):
            pass
        page.wait_for_timeout(100)
        dialog.locator("[data-quick-confirm]").click()
    expect(page.locator("#live")).to_contain_text("Review")
    assert calls == []

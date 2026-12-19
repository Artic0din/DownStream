"""Multi-service availability probing, per-series/global service priority, Season Plan, and targeted upgrades (#274)."""

from datetime import timedelta
import re

import pytest
from playwright.sync_api import Page, Route, expect

from beta_harness import NOW, assert_accessible, configured, on_screen, wait_until

MULTI_SERVICES = [
    {
        "tag": "STAN",
        "url": "https://www.stan.com.au",
        "help": "Stan",
        "has_search": True,
        "auth_methods": ["cookies"],
        "cli_params": [],
    },
    {
        "tag": "ATVP",
        "url": "https://tv.apple.com",
        "help": "Apple TV+",
        "has_search": True,
        "auth_methods": ["cookies", "credentials"],
        "cli_params": [],
    },
    {
        "tag": "PMTP",
        "url": "https://www.paramountplus.com",
        "help": "Paramount+",
        "has_search": True,
        "auth_methods": ["cookies"],
        "cli_params": [],
    },
    {
        "tag": "BINGE",
        "url": "https://binge.com.au",
        "help": "Binge",
        "has_search": True,
        "auth_methods": ["cookies"],
        "cli_params": [],
    },
]

URLS = {
    "STAN": "https://www.stan.com.au/watch/the-long-field",
    "ATVP": "https://tv.apple.com/show/the-long-field",
    "PMTP": "https://www.paramountplus.com/shows/the-long-field",
    "BINGE": "https://binge.com.au/shows/the-long-field",
}

VIDEO_4K_DV = [{"codec": "HEVC", "range": "DV", "width": 3840, "height": 2160, "bitrate": 16000}]
VIDEO_1080_SDR = [{"codec": "AVC", "range": "SDR", "width": 1920, "height": 1080, "bitrate": 8500}]

COOKIE_TEXT = "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tTRUE\t0\tsession\tok\n"


def _episodes_for(seasons: range) -> list[dict]:
    return [
        {
            "type": "episode",
            "season": season,
            "number": ep,
            "availability": {"access": "granted"},
            "name": f"Episode {ep}",
            "series_title": "The Long Field",
        }
        for season in seasons
        for ep in (1, 2)
    ]


def _seed_fbi_install(downstream, tmp_path, *, priority: list[str] | None = None):
    cfg = configured(tmp_path)
    cfg["settings"]["country"] = "AU"
    cfg["settings"]["quality_ladder"] = "4K, then 1080p"
    cfg["settings"]["service_priority"] = priority if priority is not None else ["ATVP", "PMTP", "BINGE", "STAN"]
    cookies_dir = tmp_path / "cookies"
    cookies_dir.mkdir(exist_ok=True)
    for tag in ("STAN", "ATVP", "PMTP", "BINGE"):
        (cookies_dir / f"{tag}.txt").write_text(COOKIE_TEXT, encoding="utf8")

    server = downstream(cfg)
    server.downloader.services = list(MULTI_SERVICES)
    server.downloader.search_results = {
        "STAN": [{"id": "stan-tlf", "title": "The Long Field", "url": URLS["STAN"], "type": "series"}],
        "ATVP": [
            {
                "id": "atvp-tlf",
                "title": "The Long Field",
                "url": URLS["ATVP"],
                "label": "Purchase",
                "entitlement": "Episodes available",
                "type": "series",
            }
        ],
        "PMTP": [{"id": "pmtp-tlf", "title": "The Long Field", "url": URLS["PMTP"], "type": "series"}],
        "BINGE": [{"id": "binge-tlf", "title": "The Long Field", "url": URLS["BINGE"], "type": "series"}],
    }
    server.downloader.titles_by_source = {
        ("STAN", URLS["STAN"]): _episodes_for(range(1, 7)),
        ("ATVP", URLS["ATVP"]): _episodes_for(range(1, 8)),
        ("PMTP", URLS["PMTP"]): _episodes_for(range(1, 9)),
        ("BINGE", URLS["BINGE"]): _episodes_for(range(1, 10)),
    }
    server.downloader.tracks_by_source = {
        ("STAN", URLS["STAN"]): VIDEO_4K_DV,
        ("ATVP", URLS["ATVP"]): VIDEO_1080_SDR,
        ("PMTP", URLS["PMTP"]): VIDEO_1080_SDR,
        ("BINGE", URLS["BINGE"]): VIDEO_1080_SDR,
    }
    # Add seasons 2..9 episodes in Sonarr for The Long Field (seriesId=2) so Detail renders per-season pills
    for season in range(2, 10):
        aired = NOW - timedelta(days=40 - season)
        server.sonarr.added.append(
            {
                "id": 2000 + season * 10 + 1,
                "seriesId": 2,
                "seasonNumber": season,
                "episodeNumber": 1,
                "title": f"Episode {season}x1",
                "airDateUtc": aired.isoformat().replace("+00:00", "Z"),
                "airDate": aired.date().isoformat(),
                "hasFile": False,
                "monitored": True,
                "episodeFileId": 0,
            }
        )
    return server


def avail_region(page: Page):
    return page.get_by_role("region", name="Available Services")


def test_availability_loads_lists_services_refreshes_and_recovers_from_errors(downstream, tmp_path, screen):
    server = _seed_fbi_install(downstream, tmp_path)
    server.log_in(screen)

    held: list[Route] = []
    screen.route(re.compile(r"/api/series/900002/availability"), lambda route: held.append(route))
    screen.goto(f"{server.url}/#/series/900002")
    expect(avail_region(screen).get_by_role("status")).to_have_text("Checking configured services")
    assert_accessible(screen)

    wait_until(lambda: held, 5)
    held[0].fulfill(status=502, content_type="text/plain", body="Availability probe timed out")
    expect(avail_region(screen).get_by_role("alert")).to_contain_text("Availability probe timed out")
    assert_accessible(screen)

    screen.unroute(re.compile(r"/api/series/900002/availability"))
    avail_region(screen).get_by_role("button", name="Try Again").click()

    avail = avail_region(screen)
    expect(avail.get_by_text("Seasons 1–6 · 2160p H.265 Dolby Vision (estimate)")).to_be_visible()
    expect(avail.get_by_text("Seasons 1–7 · 1080p H.264 SDR (estimate)")).to_be_visible()
    assert_accessible(screen)

    with screen.expect_request(re.compile(r"/api/series/900002/availability\?refresh=1")):
        avail.get_by_role("button", name="Refresh", exact=True).click()
    expect(avail.get_by_role("button", name="Refresh Stan")).to_be_enabled()


def test_availability_shows_needs_auth_error_and_empty_states(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    payload = {
        "tvdb_id": 900002,
        "title": "The Long Field",
        "checked": NOW.isoformat(),
        "cached": False,
        "configured_services": ["ATVP", "DSNP"],
        "services": [
            {
                "service": "ATVP",
                "name": "Apple TV+",
                "status": "needs_auth",
                "configured": False,
                "url": "",
                "error": "Sign in required",
                "seasons": {},
            },
            {
                "service": "DSNP",
                "name": "Disney+",
                "status": "error",
                "configured": False,
                "url": "",
                "error": "Upstream returned 503",
                "seasons": {},
            },
        ],
        "winners": {},
        "configured_winners": {},
    }
    screen.route(re.compile(r"/api/series/900002/availability"), lambda route: route.fulfill(json=payload))
    screen.goto(f"{server.url}/#/series/900002")

    avail = avail_region(screen)
    sign_in = avail.get_by_role("link", name="Sign in")
    expect(sign_in).to_be_visible()
    expect(sign_in).to_have_attribute("href", "#/services?signin=ATVP&return=%23%2Fseries%2F900002")
    expect(avail.get_by_text("Upstream returned 503")).to_be_visible()
    assert_accessible(screen)

    # Empty state when no services match
    payload["services"] = []
    avail.get_by_role("button", name="Refresh", exact=True).click()
    expect(avail.get_by_text("No matching services found")).to_be_visible()
    assert_accessible(screen)


def test_start_without_service_exclude_and_prioritize(downstream, tmp_path, screen):
    server = _seed_fbi_install(downstream, tmp_path)
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900002")
    avail = avail_region(screen)
    avail.get_by_role("button", name="Start Managing").click()
    wait_until(lambda: server.config()["series"].get(900002, {}).get("managed"))
    assert not server.config()["series"][900002].get("service")
    expect(avail.get_by_role("button", name="Refresh Stan")).to_be_visible()
    screen.get_by_role("button", name="Series Settings", exact=True).click()
    settings = screen.get_by_role("dialog", name="The Long Field Settings")
    settings.get_by_role("checkbox", name="Include Stan").uncheck()
    settings.get_by_role("button", name="Move Paramount+ up").click()
    settings.get_by_role("button", name="Save", exact=True).click()
    wait_until(lambda: server.config()["series"][900002].get("excluded_services") == ["STAN"])
    assert server.config()["series"][900002]["service_priority"] == ["PMTP", "ATVP", "BINGE", "STAN"]
    screen.reload()
    expect(avail.get_by_role("region", name="Stan").get_by_text("Excluded")).to_be_visible()
    expect(avail.locator("h3").first).to_have_text("Paramount+")
    assert_accessible(screen)


def test_sonarr_season_ten_never_extends_a_nine_season_listing(downstream, tmp_path, screen):
    server = _seed_fbi_install(downstream, tmp_path)
    server.sonarr.added.append({**server.sonarr.added[-1], "id": 2101, "seasonNumber": 10, "title": "Season ten"})
    server.sonarr.changed[2] = {
        "seasonType": "official",
        "seasonTypes": [{"type": "official", "name": "Aired Order"}],
    }
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900002/setup")
    available = avail_region(screen)
    available.get_by_role("button", name="Start Managing").click()
    expect(screen.locator('[data-season-tab="10"]')).to_be_visible()
    binge = available.get_by_role("region", name="Binge")
    expect(binge).to_contain_text("Seasons 1–9")
    expect(binge).not_to_contain_text("Season 10")
    binge.get_by_role("button", name="Confirm or correct match").click()
    panel = screen.get_by_role("dialog", name="Binge")
    expect(panel.get_by_label("Season map")).to_have_value("")
    expect(panel).to_contain_text("Sonarr · aired order")
    expect(panel).not_to_contain_text(re.compile("order order", re.I))
    screen.route(
        re.compile(r"/api/probe$"),
        lambda route: route.fulfill(
            json={
                "titles": [{"key": f"S{n:02}E01"} for n in range(1, 10)],
                "season_map": {"10": 10},
            }
        ),
    )
    panel.get_by_role("button", name="Check match").click()
    expect(panel.locator(".m31-good")).to_contain_text("Seasons 1–9")
    expect(panel.get_by_role("button", name="Use suggested")).to_have_count(0)
    expect(panel).not_to_contain_text(re.compile(r"S10|Season 10"))
    panel.get_by_role("button", name="Review changes").click()
    panel.get_by_role("button", name="Save match").click()
    wait_until(lambda: server.config()["series"][900002].get("sources"))
    assert not server.config()["series"][900002]["sources"][0].get("season_map")
    screen.reload()
    expect(binge).to_contain_text("Seasons 1–9")
    expect(binge).not_to_contain_text("Season 10")
    screen.locator('[data-season-tab="10"]').click()
    screen.locator('[data-ep-pick="2101"]').click()
    expect(screen.get_by_role("dialog").locator("p[role=status]")).to_have_text("Unavailable")
    expect(screen.get_by_role("dialog").locator("[data-offer-action]")).to_have_count(0)


def test_episode_winner_and_one_off_do_not_invent_season_coverage(downstream, tmp_path, screen):
    server = _seed_fbi_install(downstream, tmp_path)
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900002")
    avail_region(screen).get_by_role("button", name="Start Managing").click()
    expect(screen.get_by_role("button", name="Series Settings")).to_be_visible()
    screen.locator('[data-season-tab="9"]').click()
    screen.locator('[data-ep-pick="2091"]').click()
    dialog = screen.get_by_role("dialog")
    expect(dialog.locator("p[role=status]")).to_contain_text("Available · Binge · 1080p")
    expect(dialog.locator("[data-offer-action]")).to_have_count(1)
    dialog.locator('[data-offer-action="BINGE"]').click()
    dialog.get_by_role("button", name="Review", exact=True).click()
    expect(dialog).to_contain_text("Download preview")
    submitted = []
    screen.route(
        re.compile(r"/api/ui/download$"),
        lambda route: (submitted.append(route.request.post_data_json), route.fulfill(json={"job_id": "test-one-off"})),
    )
    dialog.locator("[data-quick-confirm]").click()
    wait_until(lambda: submitted)
    assert submitted[0]["service"] == "BINGE"
    assert re.fullmatch(r"[0-9a-f]{64}", submitted[0]["listing_id"])
    assert not server.config()["series"][900002].get("sources")


def test_global_service_priority_and_upgrade_by_service_priority_roundtrip(downstream, tmp_path, screen):
    server = _seed_fbi_install(downstream, tmp_path, priority=[])
    server.log_in(screen)

    # Settings -> Downloads: configure global Service Priority
    screen.goto(f"{server.url}/#/settings/downloads")
    prio = screen.get_by_role("region", name="Service Priority")
    expect(prio.get_by_text("No priority order set")).to_be_visible()
    save_btn = screen.locator(".savebar .btn")
    expect(save_btn).to_be_disabled()
    assert_accessible(screen)

    prio.get_by_label("Add Service").select_option("STAN")
    prio.get_by_role("button", name="Add").click()
    prio.get_by_label("Add Service").select_option("ATVP")
    prio.get_by_role("button", name="Add").click()
    prio.get_by_role("button", name="Move Apple TV+ Up").click()
    expect(save_btn).to_be_enabled()
    save_btn.click()
    wait_until(lambda: server.config()["settings"].get("service_priority") == ["ATVP", "STAN"])
    expect(save_btn).to_be_disabled()

    # Reload and verify persistence + Remove button
    screen.reload()
    prio = screen.get_by_role("region", name="Service Priority")
    expect(prio.get_by_role("button", name="Move Apple TV+ Down")).to_be_visible()
    prio.get_by_role("button", name="Remove Stan").click()
    screen.locator(".savebar .btn").click()
    wait_until(lambda: server.config()["settings"].get("service_priority") == ["ATVP"])

    # Settings -> Quality: Upgrade for Higher-Priority Service defaults to On and persists Off/On
    screen.goto(f"{server.url}/#/settings/quality")
    toggle = screen.get_by_role("switch", name="Upgrade for Higher-Priority Service")
    expect(toggle).to_be_checked()
    q_save = screen.get_by_role("button", name="Save")
    expect(q_save).to_be_disabled()
    toggle.uncheck()
    expect(q_save).to_be_enabled()
    q_save.click()
    wait_until(lambda: server.config()["settings"].get("upgrade_by_service_priority") is False)

    screen.reload()
    toggle = screen.get_by_role("switch", name="Upgrade for Higher-Priority Service")
    expect(toggle).not_to_be_checked()
    assert_accessible(screen)


def test_upgrades_shows_target_service_and_targets_each_winning_service(downstream, tmp_path, screen):
    server = _seed_fbi_install(downstream, tmp_path)
    server.log_in(screen)

    fake_upgrades = {
        "checked": NOW.isoformat(),
        "stopped": False,
        "errors": 0,
        "scan": {"running": False, "stopping": False, "series": "", "done": 0, "total": 0},
        "items": [
            {
                "episodeId": 1001,
                "tvdbId": 900001,
                "series": "Harbor Lights",
                "ladder": "4K, then 1080p",
                "sxxeyy": "S01E01",
                "title": "Episode 1",
                "file": "1080p AVC SDR",
                "better": "2160p HEVC DV",
                "betterStep": 1,
                "episodeFileId": 1501,
                "service": "STAN",
                "upgrade_reason": "quality",
                "current_service": "BINGE",
            },
            {
                "episodeId": 1002,
                "tvdbId": 900001,
                "series": "Harbor Lights",
                "ladder": "4K, then 1080p",
                "sxxeyy": "S01E02",
                "title": "Episode 2",
                "file": "1080p AVC SDR",
                "better": "1080p AVC SDR",
                "betterStep": 2,
                "episodeFileId": 1502,
                "service": "ATVP",
                "upgrade_reason": "service",
                "current_service": "BINGE",
            },
        ],
    }
    screen.route(re.compile(r"/api/upgrades$"), lambda route: route.fulfill(json=fake_upgrades))
    dl_calls: list[dict] = []
    screen.route(
        re.compile(r"/api/ui/download$"),
        lambda route: (dl_calls.append(route.request.post_data_json), route.fulfill(json={"job_id": "job-up"})),
    )

    screen.goto(f"{server.url}/#/downloads/upgrades")
    expect(on_screen(screen, "Upgrade to 2160p on Stan")).to_be_visible()
    expect(on_screen(screen, "Switch to Apple TV+")).to_be_visible()
    assert_accessible(screen)

    screen.get_by_role("button", name="Select All of Harbor Lights").click()
    screen.get_by_role("button", name="Review 2").click()
    screen.get_by_role("dialog", name="Review selection").get_by_role("button", name="Queue 2").click()

    expect(screen.locator("#live")).to_have_text("2 episodes queued")
    assert dl_calls == [
        {"episodeIds": [1001], "replace": True, "service": "STAN", "episodeFileIds": {"1001": 1501}},
        {"episodeIds": [1002], "replace": True, "service": "ATVP", "episodeFileIds": {"1002": 1502}},
    ]


@pytest.mark.parametrize("both", [False, True], ids=["owned", "both"])
def test_apple_catalogs_have_separate_numbering_on_one_service(downstream, tmp_path, page, both):
    server = _seed_fbi_install(downstream, tmp_path)
    server.downloader.services = [s for s in MULTI_SERVICES if s["tag"] == "ATVP"]
    offers = server.downloader.search_results["ATVP"]
    offers[0]["catalog"] = "itunes"
    if both:
        offers.append({**offers[0], "catalog": "subscription", "label": "Included"})
    server.log_in(page)
    page.goto(f"{server.url}/#/series/900002")
    available = avail_region(page)
    available.get_by_role("button", name="Start Managing").click()
    expect(available.get_by_role("button", name="Refresh Apple TV+")).to_have_count(1)
    apple = available.get_by_role("region", name="Apple TV+")
    itunes = apple.locator(".series-listing").filter(has_text="iTunes")
    expect(apple.locator(".series-listing")).to_have_count(2 if both else 1)
    itunes.get_by_role("button", name="Confirm or correct match").click()
    editor = page.get_by_role("dialog", name="Apple TV+ · iTunes")
    editor.get_by_label("Listing URL or ID").fill("The Long Field")
    editor.get_by_role("button", name="Search", exact=True).click()
    expect(editor.locator(".m31-result-btn")).to_have_count(1)
    editor.get_by_role("button", name=re.compile("The Long Field.*Purchase")).click()
    editor.get_by_label("Season map").fill("1: 2")
    editor.get_by_label("Episode map").fill("S01E01: S02E03")
    editor.get_by_role("button", name="Review changes").click()
    editor.get_by_role("button", name="Save match").click()
    wait_until(lambda: server.config()["series"][900002].get("sources"))
    source = server.config()["series"][900002]["sources"][0]
    assert source["service_options"]["--catalog"] == "itunes"
    assert source["season_map"] == {1: 2}
    assert source["episode_map"] == {"S01E01": "S02E03"}
    page.reload()
    expect(apple.locator(".series-listing")).to_have_count(2 if both else 1)
    if both:
        subscription = apple.locator(".series-listing").filter(has_text="Subscription")
        subscription.get_by_role("button", name="Confirm or correct match").click()
        editor = page.get_by_role("dialog", name="Apple TV+ · Subscription")
        expect(editor.get_by_label("Season map")).to_have_value("")
        editor.get_by_role("button", name="Review changes").click()
        editor.get_by_role("button", name="Save match").click()
        wait_until(lambda: len(server.config()["series"][900002]["sources"]) == 2)
        assert server.config()["series"][900002]["sources"][0] == source
        sibling = server.config()["series"][900002]["sources"][1]
        page.get_by_role("button", name="Series Settings").click()
        sheet = page.get_by_role("dialog", name="The Long Field Settings")
        section = sheet.locator("details").filter(has_text="iTunes Overrides")
        section.locator("summary").click()
        section.get_by_label("Service Options").fill("--region au")
        section.get_by_label("Fallback Profiles").fill("family")
        sheet.get_by_role("button", name="Save", exact=True).click()
        expect(sheet).to_be_hidden()
        updated, other = server.config()["series"][900002]["sources"]
        assert updated["service_options"] == {"--catalog": "itunes", "--region": "au"}
        assert updated["fallback_profiles"] == "family"
        assert updated["episode_map"] == source["episode_map"]
        assert other == sibling
    assert_accessible(page)


def test_refresh_one_service_disables_concurrent_refresh_and_recovers(downstream, tmp_path, screen):
    server = _seed_fbi_install(downstream, tmp_path)
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900002")
    available = avail_region(screen)
    route = re.compile(r"/api/series/900002/availability\?refresh=1&service=STAN")
    held = []
    screen.route(route, lambda request: held.append(request))
    button = available.get_by_role("button", name="Refresh Stan")
    button.click()
    expect(button).to_be_disabled()
    expect(available.get_by_role("button", name="Refresh Paramount+")).to_be_disabled()
    assert len(held) == 1
    held[0].fulfill(status=502, content_type="text/plain", body="Stan unavailable")
    expect(available.get_by_role("alert")).to_contain_text("Stan unavailable")
    screen.unroute(route)
    server.downloader.titles_by_source["STAN", URLS["STAN"]] = _episodes_for(range(1, 4))
    button.click()
    expect(available.get_by_role("region", name="Stan")).to_contain_text("Seasons 1–3")
    expect(available.get_by_role("alert")).to_have_count(0)
    expect(available.get_by_role("region", name="Binge")).to_contain_text("Seasons 1–9")
    assert_accessible(screen)


def test_legacy_matches_survive_edit_forget_and_change_of_listing(downstream, tmp_path, screen):
    cfg = configured(tmp_path)
    cfg["series"][900001].update(
        {
            "service": "STAN",
            "title": URLS["STAN"],
            "season_map": {2: 1},
            "audio_accept": "en",
            "fallback": {"service": "BINGE", "title": URLS["BINGE"], "season_map": {4: 2}},
        }
    )
    server = downstream(cfg)
    server.downloader.services = list(MULTI_SERVICES)
    server.downloader.titles_by_source = {(tag, url): _episodes_for(range(1, 4)) for tag, url in URLS.items()}
    server.downloader.tracks_by_source = {(tag, url): VIDEO_1080_SDR for tag, url in URLS.items()}
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900001")
    avail = avail_region(screen)
    stan = avail.get_by_role("region", name="Stan")
    stan.get_by_text("Edit match and numbering").click()
    editor = screen.get_by_role("dialog", name="Stan")
    editor.get_by_label("Listing URL or ID").fill("new-stan-id")
    editor.get_by_role("button", name="Review changes").click()
    editor.get_by_role("button", name="Save match").click()
    wait_until(lambda: server.config()["series"][900001].get("sources"))
    saved = server.config()["series"][900001]
    assert saved["audio_accept"] == "en"
    assert not saved.get("fallback")
    assert saved["sources"][0]["title"] == "new-stan-id"
    assert not saved["sources"][0].get("season_map")
    assert saved["sources"][1]["season_map"] == {4: 2}
    screen.reload()
    stan.get_by_text("Edit match and numbering").click()
    editor.get_by_role("button", name="Forget match").click()
    editor.get_by_role("button", name="Forget match").click()
    wait_until(lambda: len(server.config()["series"][900001]["sources"]) == 1)
    remaining = server.config()["series"][900001]
    assert remaining["sources"] == [saved["sources"][1]]
    assert remaining["managed"] and not remaining.get("fallback")


def test_ambiguous_match_and_unverified_episodes_are_not_offered(downstream, tmp_path, screen):
    server = _seed_fbi_install(downstream, tmp_path)
    server.downloader.search_results["STAN"].append(
        {"id": "stan-alt", "title": "The Long Field", "url": "another-stan-id", "type": "series"}
    )
    for tag, access in (("BINGE", {"paid": True}), ("PMTP", {"access": "unknown"})):
        for title in server.downloader.titles_by_source[tag, URLS[tag]]:
            title["availability"] = access
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900002")
    avail = avail_region(screen)
    avail.get_by_role("button", name="Start Managing").click()
    expect(avail.get_by_role("region", name="Stan")).to_contain_text("Needs Confirmation")
    expect(avail.get_by_role("region", name="Paramount+")).to_contain_text("Needs Confirmation")
    expect(avail.get_by_role("region", name="Binge")).to_contain_text("Payment required")
    # saving redraws the page, which would undo the season picked below
    expect(avail.get_by_role("button", name="Stop Managing")).to_be_visible()
    screen.locator('[data-season-tab="8"]').click()
    screen.locator('[data-ep-pick="2081"]').click()
    dialog = screen.locator("dialog.detail-dialog[open]")
    expect(dialog.locator("p[role=status]")).to_contain_text("Needs Confirmation")
    expect(dialog.locator("[data-offer-action]")).to_have_count(0)
    expect(dialog.get_by_role("button", name="Retry")).to_be_visible()
    screen.wait_for_function("() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)")
    assert_accessible(screen)


def test_checked_quality_expands_within_a_single_listing_without_filling_gaps(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    sampled = {"quality": {"video": "1080p"}}
    row = {
        "service": "STAN",
        "name": "Stan",
        "status": "found",
        "url": "one",
        "seasons": {
            "1": sampled,
            "2": sampled,
            "3": {**sampled, "verified": {"S03E01": "1080p", "S03E02": "720p"}},
            "4": sampled,
            "6": sampled,
        },
    }
    payload = {"services": [row], "priority": [], "winners": {}, "configured_winners": {}}
    screen.route(re.compile(r"/api/series/900002/availability"), lambda route: route.fulfill(json=payload))
    screen.goto(f"{server.url}/#/series/900002")
    service = avail_region(screen).get_by_role("region", name="Stan")
    expect(service.get_by_text("Seasons 1–2 · 1080p (estimate)")).to_be_visible()
    expect(service.get_by_text("Season 4 · 1080p (estimate)")).to_be_visible()
    expect(service.get_by_text("Season 6 · 1080p (estimate)")).to_be_visible()
    service.get_by_text("Season 3 · Mixed Quality").click()
    expect(service.get_by_text("S03E01 · 1080p")).to_be_visible()
    expect(service.get_by_text("S03E02 · 720p")).to_be_visible()
    assert_accessible(screen)

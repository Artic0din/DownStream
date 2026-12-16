"""Multi-service availability probing, per-series/global service priority, Season Plan, and targeted upgrades (#274)."""

from datetime import timedelta
import re

import pytest
from playwright.sync_api import Page, Route, expect

from beta_harness import NOW, PASTED_TITLE, assert_accessible, configured, on_screen, wait_until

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
    return page.get_by_role("region", name="Available On")


def plan_region(page: Page):
    return page.get_by_role("region", name="Season Plan")


def prio_region(page: Page):
    return page.get_by_role("region", name="Priority Order")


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
    expect(avail_region(screen).get_by_text("Availability probe timed out")).to_be_visible()
    expect(screen.locator("#live")).to_have_text("Availability probe timed out")
    assert_accessible(screen)

    screen.unroute(re.compile(r"/api/series/900002/availability"))
    avail_region(screen).get_by_role("button", name="Try Again").click()

    avail = avail_region(screen)
    expect(avail.get_by_role("button", name="Add Stan")).to_be_visible()
    expect(avail.get_by_text("Seasons 1–6 · 2160p H.265 Dolby Vision")).to_be_visible()
    expect(avail.get_by_text("Purchase")).to_be_visible()
    expect(avail.get_by_text("Seasons 1–7 · 1080p H.264 SDR")).to_be_visible()
    assert_accessible(screen)

    with screen.expect_request(re.compile(r"/api/series/900002/availability\?refresh=1")):
        avail.get_by_role("button", name="Refresh", exact=True).click()
    expect(avail.get_by_role("button", name="Add Stan")).to_be_visible()


@pytest.mark.parametrize("both", [False, True], ids=["owned", "both"])
def test_itunes_setup_and_episode_offers_share_one_apple_source(downstream, tmp_path, page, both):
    server = _seed_fbi_install(downstream, tmp_path)
    server.downloader.services = [s for s in MULTI_SERVICES if s["tag"] == "ATVP"]
    offers = server.downloader.search_results["ATVP"]
    offers[0]["catalog"] = "itunes"
    if both:
        offers.append({**offers[0], "catalog": None, "label": "2026", "entitlement": "Available"})
    server.log_in(page)
    page.goto(f"{server.url}/#/series/900002")
    available = avail_region(page)
    names = ["Apple TV+", "iTunes"] if both else ["iTunes"]
    for name in names:
        expect(available.get_by_role("img", name=name)).to_be_visible()
        expect(available.get_by_role("button", name=f"Refresh {name}")).to_have_attribute("data-refresh-svc", "ATVP")
    available.get_by_role("button", name="Add iTunes").click()
    field = page.get_by_label("Series", exact=True)
    field.fill("The Long Field")
    page.get_by_role("button", name="Search", exact=True).click()
    groups = page.locator("[data-results] fieldset")
    expect(groups.locator("legend span:not(.service-logo)")).to_have_text(names)
    assert_accessible(page)
    for name in names:
        group = page.get_by_role("group", name=name, exact=True)
        expect(group.locator("legend .service-logo")).to_have_attribute("aria-hidden", "true")
        group.get_by_role("radio").check()
        expect(field).to_have_value(URLS["ATVP"])
    page.get_by_role("button", name="Check Episodes").click()
    expect(page.get_by_role("button", name="Start Managing")).to_be_visible()
    expect(groups.last.get_by_role("radio")).to_be_checked()
    expect(groups.locator("input:checked")).to_have_count(1)
    page.get_by_role("button", name="Start Managing").click()
    wait_until(lambda: (server.config()["series"].get(900002) or {}).get("service") == "ATVP")
    assert server.config()["series"][900002]["title"] == URLS["ATVP"]
    head = page.locator('[data-season-toggle="1"]')
    for area in (page.locator(".hero"), head):
        expect(area.locator(".service-logo")).to_have_count(len(names))
        for name in names:
            expect(area.get_by_role("img", name=name)).to_be_visible()
    page.get_by_role("link", name="All Episodes").click()
    offers = page.locator(".qavail").first
    for name in names:
        expect(offers.get_by_role("img", name=name)).to_be_visible()
    expect(offers.locator(".service-logo")).to_have_count(len(names))


def test_split_apple_offers_scope_itunes_coverage_and_upgrade_pill(downstream, tmp_path, page):
    cfg = configured(tmp_path)
    cfg["settings"]["quality_ladder"] = "4K, then 1080p"
    server = downstream(cfg)
    server.log_in(page)
    availability_payload = {
        "tvdb_id": 900001,
        "title": "Harbor Lights",
        "checked": NOW.isoformat(),
        "cached": True,
        "configured_services": ["ATVP"],
        "services": [
            {
                "service": "ATVP",
                "display_service": "ATVP",
                "name": "Apple TV+",
                "status": "found",
                "configured": True,
                "url": "https://tv.apple.com/show/harbor-lights",
                "error": "",
                "seasons": {
                    "1": {
                        "episodes": 3,
                        "sample_episode": "S01E01",
                        "episode_titles": ["Episode 1", "Episode 2", "Episode 3"],
                        "quality": {"video": "2160p HEVC DV", "audio": "DD+ 5.1", "height": 2160, "step": 1},
                    }
                },
            },
            {
                "service": "ATVP",
                "display_service": "ITUNES",
                "catalog": "itunes",
                "name": "iTunes",
                "status": "found",
                "configured": True,
                "url": "https://tv.apple.com/show/harbor-lights",
                "error": "",
                "seasons": {
                    "1": {
                        "episodes": 1,
                        "sample_episode": "S01E01",
                        "episode_titles": ["Episode 1"],
                        "quality": {"video": "1080p AVC SDR", "audio": "DD+ 5.1", "height": 1080, "step": 2},
                    }
                },
            },
        ],
        "winners": {},
        "configured_winners": {
            "1": {
                "service": "ATVP",
                "display_service": "ATVP",
                "name": "Apple TV+",
                "url": "https://tv.apple.com/show/harbor-lights",
                "episodes": 3,
                "video": "2160p HEVC DV",
                "audio": "DD+ 5.1",
                "step": 1,
                "reason": "Higher quality (2160p HEVC DV)",
                "alternatives": [],
            }
        },
    }
    upgrades_payload = {
        "items": [
            {
                "episodeId": 1001,
                "tvdbId": 900001,
                "series": "Harbor Lights",
                "ladder": "4K, then 1080p",
                "sxxeyy": "S01E01",
                "title": "Episode 1",
                "file": "720p H.264",
                "fileStep": 3,
                "better": "2160p HEVC DV",
                "betterStep": 1,
                "episodeFileId": 1501,
                "service": "ATVP",
                "upgrade_reason": "quality",
            }
        ]
    }
    page.route(
        re.compile(r"/api/series/900001/availability"),
        lambda route: route.fulfill(json=availability_payload),
    )
    page.route(
        re.compile(r"/api/upgrades(\?|$)"),
        lambda route: route.fulfill(json=upgrades_payload),
    )
    page.goto(f"{server.url}/#/series/900001")
    page.get_by_role("link", name="All Episodes").click()

    ep1 = page.locator("label", has_text="Episode 1").first.locator(".qavail")
    expect(ep1.get_by_role("img", name="Apple TV+")).to_be_visible()
    expect(ep1.get_by_role("img", name="iTunes")).to_be_visible()
    expect(ep1.locator(".service-logo")).to_have_count(2)
    expect(ep1.get_by_text("Upgrade to 2160p")).to_have_count(1)
    expect(ep1.locator(".offer", has=page.get_by_role("img", name="Apple TV+"))).to_contain_text("Upgrade to 2160p")
    itunes_offer = ep1.locator(".offer", has=page.get_by_role("img", name="iTunes"))
    expect(itunes_offer).to_contain_text("1080p")
    expect(itunes_offer).not_to_contain_text("Upgrade")

    ep2 = page.locator("label", has_text="Episode 2").first.locator(".qavail")
    expect(ep2.get_by_role("img", name="Apple TV+")).to_be_visible()
    expect(ep2).to_contain_text("2160p")
    expect(ep2.locator(".service-logo")).to_have_count(1)
    expect(ep2.get_by_role("img", name="iTunes")).to_have_count(0)
    assert_accessible(page)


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
    sign_in = avail.get_by_role("link", name="Sign In")
    expect(sign_in).to_be_visible()
    expect(sign_in).to_have_attribute("href", "#/services?signin=ATVP&return=%23%2Fseries%2F900002%2Fsetup")
    expect(avail.get_by_text("Upstream returned 503")).to_be_visible()
    assert_accessible(screen)

    # Empty state when no services match
    payload["services"] = []
    avail.get_by_role("button", name="Refresh", exact=True).click()
    expect(avail.get_by_text("No Configured Services Found")).to_be_visible()
    assert_accessible(screen)


def test_multi_service_setup_live_season_plan_reorder_and_detail_pills(downstream, tmp_path, screen):
    server = _seed_fbi_install(downstream, tmp_path)
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900002")

    avail = avail_region(screen)
    expect(avail.get_by_role("button", name="Add Stan")).to_be_visible()

    # Initial Season Plan reflects Ryan's FBI scenario: Stan 4K beats 1080p, ATVP > PMTP > Binge on 1080p
    plan = plan_region(screen)
    expect(plan.get_by_text("Seasons 1–6: Stan · 2160p H.265 Dolby Vision")).to_be_visible()
    expect(plan.get_by_text("Season 7: iTunes · 1080p H.264 SDR")).to_be_visible()
    expect(plan.get_by_text("Season 8: Paramount+ · 1080p H.264 SDR")).to_be_visible()
    expect(plan.get_by_text("Season 9: Binge · 1080p H.264 SDR")).to_be_visible()

    # Attach Stan, Apple TV+, Paramount+, and Binge
    avail.get_by_role("button", name="Add Stan").click()
    expect(screen.get_by_label("Series", exact=True)).to_have_value(URLS["STAN"])
    avail.get_by_role("button", name="Add iTunes").click()
    avail.get_by_role("button", name="Add Paramount+").click()
    avail.get_by_role("button", name="Add Binge").click()

    expect(avail.get_by_role("button", name="Added Stan")).to_have_attribute("aria-pressed", "true")
    expect(avail.get_by_role("button", name="Added iTunes")).to_have_attribute("aria-pressed", "true")

    # Priority Order lists attached services in global priority order (ATVP, PMTP, BINGE, STAN)
    prio = prio_region(screen)
    expect(prio).to_be_visible()
    assert_accessible(screen)

    # Reorder Paramount+ above Apple TV+: triggers cached ?priority=... preview and updates Season 7 live
    with screen.expect_request(re.compile(r"/api/series/900002/availability\?priority=PMTP%2CATVP%2CBINGE%2CSTAN")):
        prio.get_by_role("button", name="Move Paramount+ Up").click()
    expect(plan.get_by_text("Seasons 1–6: Stan · 2160p H.265 Dolby Vision")).to_be_visible()
    expect(plan.get_by_text("Seasons 7–8: Paramount+ · 1080p H.264 SDR")).to_be_visible()
    expect(plan.get_by_text("Season 9: Binge · 1080p H.264 SDR")).to_be_visible()
    expect(prio.get_by_role("button", name="Use Default Order")).to_be_visible()

    # Save multi-service configuration and confirm Series Detail shows Services + winning service quality pills
    screen.get_by_role("button", name="Start Managing").click()
    wait_until(lambda: (server.config()["series"].get(900002) or {}).get("service") == "PMTP")
    saved = server.config()["series"].get(900002) or {}
    assert saved.get("service") == "PMTP"
    assert saved.get("service_priority") == ["PMTP", "ATVP", "BINGE", "STAN"]
    assert {s["service"] for s in saved.get("sources") or []} == {"STAN", "ATVP", "PMTP", "BINGE"}

    svc_link = screen.get_by_role("main").get_by_role("link", name=re.compile(r"^Services\b"))
    expect(svc_link).to_contain_text("Paramount+ · Apple TV+ · Binge · Stan")
    expect(svc_link).to_contain_text("4 services")

    # Wait for automatic post-save multi-service probe to populate season quality pills
    for n, name, video in (
        (1, "Stan", ["2160p", "H.265", "Dolby Vision"]),
        (7, "Paramount+", ["1080p", "H.264", "SDR"]),
        (9, "Binge", ["1080p", "H.264", "SDR"]),
    ):
        head = screen.locator(f'[data-season-toggle="{n}"]')
        expect(head.locator(".trail").get_by_role("img", name=name)).to_be_visible(timeout=10_000)
        expect(head.locator(".qpill")).to_contain_text(video, timeout=10_000)
    assert_accessible(screen)

    # Per-series Upgrade for Higher-Priority Service override in Series Settings sheet
    screen.get_by_role("button", name="Series Settings").click()
    dialog = screen.get_by_role("dialog")
    dialog.get_by_label("Upgrade for Higher-Priority Service").select_option("false")
    dialog.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["series"][900002].get("upgrade_by_service_priority") is False)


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
    screen.get_by_role("button", name="Download").click()
    screen.get_by_role("alertdialog").get_by_role("button", name="Upgrade").click()

    expect(screen.locator("#live")).to_have_text("2 episodes queued")
    assert dl_calls == [
        {"episodeIds": [1001], "replace": True, "service": "STAN", "episodeFileIds": {"1001": 1501}},
        {"episodeIds": [1002], "replace": True, "service": "ATVP", "episodeFileIds": {"1002": 1502}},
    ]


def test_setup_preserves_legacy_settings_on_multi_transition_and_single_survivor_removal(downstream, tmp_path, screen):
    cfg = configured(tmp_path)
    cfg["settings"]["country"] = "AU"
    cfg["settings"]["service_priority"] = ["ATVP", "BINGE", "STAN"]
    cookies_dir = tmp_path / "cookies"
    cookies_dir.mkdir(exist_ok=True)
    for tag in ("STAN", "ATVP", "BINGE"):
        (cookies_dir / f"{tag}.txt").write_text(COOKIE_TEXT, encoding="utf8")

    # Legacy series 900001 with rich source-own fields + legacy fallback (no `sources` yet).
    cfg["series"][900001].update(
        {
            "service": "ATVP",
            "title": URLS["ATVP"],
            "service_options": {"--region": "au"},
            "season_map": {2: 1},
            "season_pages": {3: {"url": "https://tv.apple.com/show/harbor-s3"}},
            "ladder": "1080p",
            "fallback": {
                "service": "BINGE",
                "title": URLS["BINGE"],
                "service_options": {"--channel": "fox"},
                "season_map": {4: 2},
            },
        }
    )
    server = downstream(cfg)
    server.downloader.services = list(MULTI_SERVICES)
    server.downloader.search_results = {
        "STAN": [{"id": "stan-hl", "title": "Harbor Lights", "url": URLS["STAN"], "type": "series"}],
        "ATVP": [{"id": "atvp-hl", "title": "Harbor Lights", "url": URLS["ATVP"], "type": "series"}],
        "BINGE": [{"id": "binge-hl", "title": "Harbor Lights", "url": URLS["BINGE"], "type": "series"}],
    }
    server.downloader.titles_by_source = {
        ("STAN", URLS["STAN"]): _episodes_for(range(1, 3)),
        ("ATVP", URLS["ATVP"]): _episodes_for(range(1, 3)),
        ("BINGE", URLS["BINGE"]): _episodes_for(range(1, 3)),
    }
    server.downloader.tracks_by_source = {
        ("STAN", URLS["STAN"]): VIDEO_4K_DV,
        ("ATVP", URLS["ATVP"]): VIDEO_1080_SDR,
        ("BINGE", URLS["BINGE"]): VIDEO_1080_SDR,
    }
    server.log_in(screen)

    # 1. Legacy -> multi-source transition preserves ATVP's source-own fields AND converts fallback (BINGE) with its fields.
    screen.goto(f"{server.url}/#/series/900001/setup")
    avail = avail_region(screen)
    expect(avail.get_by_role("button", name="Add Stan")).to_be_visible()
    avail.get_by_role("button", name="Add Stan").click()
    screen.get_by_role("button", name="Save").click()

    wait_until(lambda: len(server.config()["series"][900001].get("sources") or []) == 3)
    saved_multi = server.config()["series"][900001]
    by_svc = {src["service"]: src for src in saved_multi["sources"]}
    assert by_svc["ATVP"]["service_options"] == {"--region": "au"}
    assert by_svc["ATVP"]["season_map"] == {2: 1}
    assert by_svc["ATVP"]["season_pages"] == {3: {"url": "https://tv.apple.com/show/harbor-s3"}}
    assert by_svc["ATVP"]["ladder"] == "1080p"
    assert by_svc["BINGE"]["service_options"] == {"--channel": "fox"}
    assert by_svc["BINGE"]["season_map"] == {4: 2}
    assert by_svc["STAN"]["title"] == URLS["STAN"]

    # 2. Removing sources down to 1 survivor (BINGE) preserves the survivor's own settings instead of dropping them.
    screen.goto(f"{server.url}/#/series/900001/setup")
    prio = prio_region(screen)
    expect(prio.get_by_role("button", name="Remove Apple TV+")).to_be_visible()
    prio.get_by_role("button", name="Remove Apple TV+").click()
    prio.get_by_role("button", name="Remove Stan").click()
    screen.get_by_role("button", name="Save").click()

    wait_until(lambda: server.config()["series"][900001].get("service") == "BINGE")
    saved_single = server.config()["series"][900001]
    assert saved_single["service"] == "BINGE"
    assert saved_single["title"] == URLS["BINGE"]
    assert saved_single.get("service_options") == {"--channel": "fox"}
    assert saved_single.get("season_map") == {4: 2}
    assert saved_single["sources"] == [
        {
            "service": "BINGE",
            "title": URLS["BINGE"],
            "service_options": {"--channel": "fox"},
            "season_map": {4: 2},
        }
    ]


def test_setup_removing_one_legacy_fallback_member_clears_fallback_and_probes_current_sources(
    downstream, tmp_path, screen
):
    # Finding 13: removing one member of a legacy primary+fallback pair clears fallback: null on save,
    # and Check Episodes sends current st.sources (not stale u.sources / u.fallback).
    cfg = configured(tmp_path)
    cfg["settings"]["country"] = "AU"
    cfg["settings"]["service_priority"] = ["ATVP", "BINGE"]
    cookies_dir = tmp_path / "cookies"
    cookies_dir.mkdir(exist_ok=True)
    for tag in ("ATVP", "BINGE"):
        (cookies_dir / f"{tag}.txt").write_text(COOKIE_TEXT, encoding="utf8")

    cfg["series"][900001].update(
        {
            "service": "ATVP",
            "title": URLS["ATVP"],
            "fallback": {"service": "BINGE", "title": URLS["BINGE"]},
        }
    )
    server = downstream(cfg)
    server.downloader.services = list(MULTI_SERVICES)
    server.downloader.search_results = {
        "ATVP": [{"id": "atvp-hl", "title": "Harbor Lights", "url": URLS["ATVP"], "type": "series"}],
        "BINGE": [{"id": "binge-hl", "title": "Harbor Lights", "url": URLS["BINGE"], "type": "series"}],
    }
    server.downloader.titles_by_source = {
        ("ATVP", URLS["ATVP"]): _episodes_for(range(1, 3)),
        ("BINGE", URLS["BINGE"]): _episodes_for(range(1, 3)),
    }
    server.downloader.tracks_by_source = {
        ("ATVP", URLS["ATVP"]): VIDEO_1080_SDR,
        ("BINGE", URLS["BINGE"]): VIDEO_1080_SDR,
    }
    server.log_in(screen)

    probe_payloads: list[dict] = []
    screen.on(
        "request",
        lambda req: (
            probe_payloads.append(req.post_data_json)
            if req.method == "POST" and req.url.endswith("/api/probe")
            else None
        ),
    )

    screen.goto(f"{server.url}/#/series/900001/setup")
    prio = prio_region(screen)
    expect(prio.get_by_role("button", name="Remove Binge")).to_be_visible()
    prio.get_by_role("button", name="Remove Binge").click()

    # Check Episodes must probe ONLY the surviving ATVP source with fallback cleared (never stale BINGE).
    screen.get_by_role("button", name="Check Episodes").click()
    expect(screen.get_by_role("heading", name="Review Episodes")).to_be_visible()
    assert probe_payloads
    last_show = probe_payloads[-1]["show"]
    assert last_show.get("fallback") is None
    assert last_show.get("sources") == [{"service": "ATVP", "title": URLS["ATVP"]}]

    # Save must explicitly clear legacy fallback from config.yaml.
    screen.get_by_role("button", name="Save").click()
    wait_until(lambda: "fallback" not in (server.config()["series"][900001] or {}))
    saved_after = server.config()["series"][900001]
    assert saved_after["service"] == "ATVP"
    assert saved_after["title"] == URLS["ATVP"]
    assert "fallback" not in saved_after

    # Also verify multi-source -> 1 survivor Check Episodes drops stale saved u.sources!
    cfg2 = server.config()
    cfg2["series"][900001]["sources"] = [
        {"service": "ATVP", "title": URLS["ATVP"]},
        {"service": "BINGE", "title": URLS["BINGE"]},
    ]
    import yaml

    (server.data / "config.yaml").write_text(yaml.safe_dump(cfg2), encoding="utf8")
    probe_payloads.clear()
    screen.goto(f"{server.url}/#/series/900001/setup")
    prio = prio_region(screen)
    expect(prio.get_by_role("button", name="Remove Binge")).to_be_visible()
    prio.get_by_role("button", name="Remove Binge").click()
    screen.get_by_role("button", name="Check Episodes").click()
    expect(screen.get_by_role("heading", name="Review Episodes")).to_be_visible()
    assert probe_payloads[-1]["show"]["sources"] == [{"service": "ATVP", "title": URLS["ATVP"]}]


def test_changing_url_of_saved_single_source_clears_old_season_map(downstream, tmp_path, screen):
    cfg = configured(tmp_path)
    cfg["series"][900001]["sources"] = [{"service": "ATVP", "title": URLS["ATVP"], "season_map": {1: 2}}]
    cfg["series"][900001]["season_map"] = {1: 2}
    server = downstream(cfg)
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900001/setup")
    screen.get_by_label("Series", exact=True).fill(PASTED_TITLE)
    screen.get_by_role("button", name="Check Episodes").click()
    expect(screen.get_by_role("heading", name="Review Episodes")).to_be_visible()
    screen.get_by_role("button", name="Save").click()
    wait_until(lambda: (server.config()["series"][900001] or {}).get("title") == PASTED_TITLE)
    saved_after = server.config()["series"][900001]
    assert not saved_after.get("season_map")
    assert not saved_after.get("sources")


def test_changing_url_in_multi_source_series_clears_obsolete_source_season_map(downstream, tmp_path, screen):
    cfg = configured(tmp_path)
    cfg["series"][900001]["sources"] = [
        {"service": "ATVP", "title": URLS["ATVP"], "season_map": {1: 2}},
        {"service": "DSNP", "title": "https://www.disneyplus.com/series/harbor-lights", "season_map": {1: 3}},
    ]
    server = downstream(cfg)
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900001/setup")
    screen.get_by_label("Series", exact=True).fill(PASTED_TITLE)
    screen.get_by_role("button", name="Save").click()
    wait_until(lambda: (server.config()["series"][900001] or {}).get("title") == PASTED_TITLE)
    saved_srcs = {s["service"]: s for s in server.config()["series"][900001].get("sources") or []}
    assert saved_srcs["ATVP"]["title"] == PASTED_TITLE
    assert not saved_srcs["ATVP"].get("season_map")
    assert saved_srcs["DSNP"].get("season_map") == {1: 3}


def test_availability_single_service_retry_and_refresh_updates_row_and_plan(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)

    atvp_found = {
        "service": "ATVP",
        "name": "Apple TV+",
        "status": "found",
        "configured": False,
        "url": URLS["ATVP"],
        "error": "",
        "seasons": {
            "1": {
                "episodes": 2,
                "sample_episode": "S01E02",
                "quality": {"video": "1080p AVC SDR", "audio": "DD+ 5.1", "height": 1080, "step": 2},
            }
        },
    }
    stan_found = {
        "service": "STAN",
        "name": "Stan",
        "status": "found",
        "configured": False,
        "url": URLS["STAN"],
        "error": "",
        "seasons": {
            "1": {
                "episodes": 2,
                "sample_episode": "S01E02",
                "quality": {"video": "2160p HEVC DV", "audio": "DD+ 5.1", "height": 2160, "step": 1},
            }
        },
    }
    pmtp_found = {
        "service": "PMTP",
        "name": "Paramount+",
        "status": "found",
        "configured": False,
        "url": URLS["PMTP"],
        "error": "",
        "seasons": {
            "2": {
                "episodes": 2,
                "sample_episode": "S02E02",
                "quality": {"video": "1080p AVC SDR", "audio": "DD+ 5.1", "height": 1080, "step": 2},
            }
        },
    }

    initial_payload = {
        "tvdb_id": 900002,
        "title": "The Long Field",
        "checked": NOW.isoformat(),
        "cached": False,
        "configured_services": ["ATVP", "PMTP", "STAN"],
        "services": [
            atvp_found,
            {
                "service": "PMTP",
                "name": "Paramount+",
                "status": "needs_auth",
                "configured": False,
                "url": "",
                "error": "Sign in required",
                "seasons": {},
            },
            {
                "service": "STAN",
                "name": "Stan",
                "status": "error",
                "configured": False,
                "url": "",
                "error": "Upstream returned 503",
                "seasons": {},
            },
        ],
        "winners": {
            "1": {
                "service": "ATVP",
                "name": "Apple TV+",
                "url": URLS["ATVP"],
                "episodes": 2,
                "video": "1080p AVC SDR",
                "audio": "DD+ 5.1",
                "step": 2,
                "reason": "Only available source",
                "alternatives": [],
            }
        },
        "configured_winners": {},
    }
    after_retry_stan = {
        **initial_payload,
        "services": [atvp_found, stan_found, initial_payload["services"][1]],
        "winners": {
            "1": {
                "service": "STAN",
                "name": "Stan",
                "url": URLS["STAN"],
                "episodes": 2,
                "video": "2160p HEVC DV",
                "audio": "DD+ 5.1",
                "step": 1,
                "reason": "Higher quality (2160p HEVC DV)",
                "alternatives": [
                    {
                        "service": "ATVP",
                        "name": "Apple TV+",
                        "url": URLS["ATVP"],
                        "episodes": 2,
                        "video": "1080p AVC SDR",
                        "audio": "DD+ 5.1",
                        "step": 2,
                    }
                ],
            }
        },
    }
    after_refresh_pmtp = {
        **after_retry_stan,
        "services": [atvp_found, pmtp_found, stan_found],
        "winners": {
            **after_retry_stan["winners"],
            "2": {
                "service": "PMTP",
                "name": "Paramount+",
                "url": URLS["PMTP"],
                "episodes": 2,
                "video": "1080p AVC SDR",
                "audio": "DD+ 5.1",
                "step": 2,
                "reason": "Only available source",
                "alternatives": [],
            },
        },
    }
    atvp_refreshed = {
        **atvp_found,
        "seasons": {
            "1": atvp_found["seasons"]["1"],
            "2": {
                "episodes": 2,
                "sample_episode": "S02E02",
                "quality": {"video": "1080p AVC SDR", "audio": "DD+ 5.1", "height": 1080, "step": 2},
            },
        },
    }
    after_refresh_atvp = {
        **after_refresh_pmtp,
        "services": [atvp_refreshed, pmtp_found, stan_found],
        "winners": {
            **after_refresh_pmtp["winners"],
            "2": {
                "service": "ATVP",
                "name": "Apple TV+",
                "url": URLS["ATVP"],
                "episodes": 2,
                "video": "1080p AVC SDR",
                "audio": "DD+ 5.1",
                "step": 2,
                "reason": "Higher priority",
                "alternatives": [],
            },
        },
    }

    held_stan: list[Route] = []
    seen_urls: list[str] = []

    def handle_avail(route: Route):
        seen_urls.append(route.request.url)
        if "service=STAN" in route.request.url:
            held_stan.append(route)
            return
        if "service=PMTP" in route.request.url:
            route.fulfill(json=after_refresh_pmtp)
            return
        if "service=ATVP" in route.request.url:
            route.fulfill(json=after_refresh_atvp)
            return
        route.fulfill(json=initial_payload)

    screen.route(re.compile(r"/api/series/900002/availability"), handle_avail)
    screen.goto(f"{server.url}/#/series/900002")

    avail = avail_region(screen)
    retry_stan = avail.get_by_role("button", name="Retry Stan")
    expect(retry_stan).to_be_visible()
    expect(avail.get_by_role("button", name="Refresh Paramount+")).to_be_visible()
    expect(avail.get_by_role("button", name="Refresh Apple TV+")).to_be_visible()
    assert_accessible(screen)

    # 1. Retry on error row keeps existing rows visible, marks Retry busy/disabled while in flight, then updates row + Season Plan.
    retry_stan.click()
    wait_until(lambda: held_stan, 5)
    expect(avail.get_by_role("button", name="Retry Stan")).to_be_disabled()
    expect(avail.get_by_role("button", name="Retry Stan")).to_have_attribute("aria-busy", "true")
    expect(avail.get_by_role("button", name="Add Apple TV+")).to_be_visible()
    held_stan[0].fulfill(json=after_retry_stan)

    expect(avail.get_by_role("button", name="Add Stan")).to_be_visible()
    expect(avail.get_by_text("Season 1 · 2160p H.265 Dolby Vision")).to_be_visible()
    expect(plan_region(screen).get_by_text("Season 1: Stan · 2160p H.265 Dolby Vision")).to_be_visible()
    assert_accessible(screen)

    # 2. Refresh on needs_auth row sends ?service=PMTP and promotes row to found + updates Season Plan.
    with screen.expect_request(re.compile(r"/api/series/900002/availability\?service=PMTP$")):
        avail.get_by_role("button", name="Refresh Paramount+").click()
    expect(avail.get_by_role("button", name="Add Paramount+")).to_be_visible()
    expect(plan_region(screen).get_by_text("Season 2: Paramount+ · 1080p H.264 SDR")).to_be_visible()
    assert_accessible(screen)

    # 3. Refresh on found row sends ?service=ATVP and updates row + Season Plan cleanly.
    with screen.expect_request(re.compile(r"/api/series/900002/availability\?service=ATVP$")):
        avail.get_by_role("button", name="Refresh Apple TV+").click()
    expect(avail.get_by_text("Seasons 1–2 · 1080p H.264 SDR")).to_be_visible()
    expect(plan_region(screen).get_by_text("Season 2: Apple TV+ · 1080p H.264 SDR")).to_be_visible()
    assert_accessible(screen)

    assert any(url.endswith("/api/series/900002/availability?service=STAN") for url in seen_urls)


def test_availability_row_refresh_serializes_concurrent_clicks_and_surfaces_inline_error(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)

    atvp_v1 = {
        "service": "ATVP",
        "name": "Apple TV+",
        "status": "found",
        "configured": False,
        "url": URLS["ATVP"],
        "error": "",
        "seasons": {
            "1": {
                "episodes": 2,
                "sample_episode": "S01E02",
                "quality": {"video": "1080p AVC SDR", "audio": "DD+ 5.1", "height": 1080, "step": 2},
            }
        },
    }
    stan_v1 = {
        "service": "STAN",
        "name": "Stan",
        "status": "found",
        "configured": False,
        "url": URLS["STAN"],
        "error": "",
        "seasons": {
            "1": {
                "episodes": 2,
                "sample_episode": "S01E02",
                "quality": {"video": "1080p AVC SDR", "audio": "DD+ 5.1", "height": 1080, "step": 2},
            }
        },
    }
    stan_v2 = {
        **stan_v1,
        "seasons": {
            "1": {
                "episodes": 2,
                "sample_episode": "S01E02",
                "quality": {"video": "2160p HEVC DV", "audio": "DD+ 5.1", "height": 2160, "step": 1},
            }
        },
    }
    atvp_v2 = {
        **atvp_v1,
        "seasons": {
            "1": atvp_v1["seasons"]["1"],
            "2": {
                "episodes": 2,
                "sample_episode": "S02E02",
                "quality": {"video": "1080p AVC SDR", "audio": "DD+ 5.1", "height": 1080, "step": 2},
            },
        },
    }

    base_payload = {
        "tvdb_id": 900002,
        "title": "The Long Field",
        "checked": NOW.isoformat(),
        "cached": True,
        "configured_services": ["ATVP", "STAN"],
        "services": [atvp_v1, stan_v1],
        "winners": {},
        "configured_winners": {},
    }
    after_stan = {**base_payload, "services": [atvp_v1, stan_v2]}
    after_both = {**base_payload, "services": [atvp_v2, stan_v2]}

    held_stan: list[Route] = []
    held_atvp: list[Route] = []
    fail_stan = {"mode": ""}

    def handle_avail(route: Route):
        url = route.request.url
        if "service=STAN" in url:
            if fail_stan["mode"] == "http502":
                route.fulfill(status=502, content_type="text/plain", body="Stan probe timed out")
                return
            if fail_stan["mode"] == "row_error":
                route.fulfill(
                    json={
                        **after_both,
                        "services": [
                            atvp_v2,
                            {
                                "service": "STAN",
                                "name": "Stan",
                                "status": "error",
                                "configured": False,
                                "url": URLS["STAN"],
                                "error": "Provider 503 on Stan",
                                "seasons": {},
                            },
                        ],
                    }
                )
                return
            held_stan.append(route)
            return
        if "service=ATVP" in url:
            held_atvp.append(route)
            return
        if "priority=" in url:
            route.fulfill(json=after_both)
            return
        route.fulfill(json=base_payload)

    screen.route(re.compile(r"/api/series/900002/availability"), handle_avail)
    screen.goto(f"{server.url}/#/series/900002")

    avail = avail_region(screen)
    expect(avail.get_by_role("button", name="Refresh Stan")).to_be_visible()
    expect(avail.get_by_role("button", name="Refresh Apple TV+")).to_be_visible()

    # Clicking Stan then Apple TV+ queues Apple TV+ until Stan completes, and Search stays usable while refreshing.
    avail.get_by_role("button", name="Refresh Stan").click()
    wait_until(lambda: len(held_stan) == 1, 5)
    avail.get_by_role("button", name="Refresh Apple TV+").click()
    expect(avail.get_by_role("button", name="Refresh Apple TV+")).to_be_disabled()
    assert len(held_atvp) == 0

    # Verify Match Series -> Search is NOT blocked by active availability row refresh.
    avail.get_by_role("button", name="Add Apple TV+").click()
    avail.get_by_role("button", name="Add Stan").click()
    screen.get_by_label("Series", exact=True).fill("The Long Field")
    with screen.expect_request(re.compile(r"/api/series/search$")):
        screen.get_by_role("button", name="Search", exact=True).click()

    # Priority reorder during an in-flight row refresh defers the preview until the refresh queue drains.
    prio_region(screen).get_by_role("button", name="Move Stan Up").click()

    with screen.expect_request(re.compile(r"/api/series/900002/availability\?service=ATVP")):
        held_stan[0].fulfill(json=after_stan)
    expect(avail.get_by_text("Season 1 · 2160p H.265 Dolby Vision")).to_be_visible()
    assert len(held_atvp) == 1
    with screen.expect_request(re.compile(r"/api/series/900002/availability\?priority=STAN%2CATVP$")):
        held_atvp[0].fulfill(json=after_both)

    expect(avail.get_by_text("Season 1 · 2160p H.265 Dolby Vision")).to_be_visible()
    expect(avail.get_by_text("Seasons 1–2 · 1080p H.264 SDR")).to_be_visible()
    assert_accessible(screen)

    # A failed row refresh (HTTP 502) displays the error inline on the retained row and keeps Refresh enabled.
    fail_stan["mode"] = "http502"
    avail.get_by_role("button", name="Refresh Stan").click()
    expect(avail.get_by_text("Stan probe timed out")).to_be_visible()
    expect(avail.get_by_text("Season 1 · 2160p H.265 Dolby Vision")).to_be_visible()
    expect(avail.get_by_role("button", name="Refresh Stan")).to_be_enabled()
    assert_accessible(screen)

    # A provider timeout returned as HTTP 200 with status="error" also preserves the last successful row and shows inline error.
    fail_stan["mode"] = "row_error"
    avail.get_by_role("button", name="Refresh Stan").click()
    expect(avail.get_by_text("Provider 503 on Stan")).to_be_visible()
    expect(avail.get_by_text("Season 1 · 2160p H.265 Dolby Vision")).to_be_visible()
    expect(avail.get_by_role("button", name="Refresh Stan")).to_be_enabled()
    assert_accessible(screen)

    # Full Refresh returning a retained found row with inline r.error also displays the error inline.
    screen.unroute(re.compile(r"/api/series/900002/availability"))
    screen.route(
        re.compile(r"/api/series/900002/availability"),
        lambda route: route.fulfill(
            json={
                **after_both,
                "services": [atvp_v2, {**stan_v2, "error": "Full refresh timeout on Stan"}],
            }
        ),
    )
    avail.get_by_role("button", name="Refresh", exact=True).click()
    expect(avail.get_by_text("Full refresh timeout on Stan")).to_be_visible()
    expect(avail.get_by_text("Season 1 · 2160p H.265 Dolby Vision")).to_be_visible()
    assert_accessible(screen)

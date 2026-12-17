"""Settings › Availability on the real page with simulated libraries and services."""

import re
import threading

from playwright.sync_api import expect

from beta_harness import FILM, assert_accessible, configured, wait_until, with_radarr


def test_library_schedule_drafts_and_forced_checks(downstream, tmp_path, screen):
    server = downstream(with_radarr(tmp_path))
    server.sonarr.radarr = [FILM, FILM, {**FILM, "tmdbId": 700002, "hasFile": True}]
    server.log_in(screen)
    screen.goto(server.url + "/#/settings")
    main = screen.get_by_role("main")
    link = main.get_by_role("link", name=re.compile("^Availability"))
    expect(link).to_contain_text("Movies Off")
    link.click()
    movies = main.get_by_role("region", name="Movies")
    tv = main.get_by_role("region", name="TV Shows")
    days = movies.get_by_role("spinbutton")
    full = movies.get_by_role("button", name="Force full recheck")
    partial = movies.get_by_role("button", name="Force partial recheck")
    expect(days).to_have_value("0")
    expect(movies.get_by_label("Movies Scheduled Recheck")).to_have_value("partial")
    expect(tv.get_by_label("TV Shows Titles")).to_have_value("all")
    expect(full).to_be_enabled()
    days.fill("2")
    movies.get_by_label("Movies Scheduled Recheck").select_option("full")
    movies.get_by_label("Movies Titles").select_option("missing")
    movies.locator("summary").click()
    movies.get_by_label("Disney+").check()
    expect(full).to_be_disabled()
    tv.get_by_role("spinbutton").fill("7")
    tv.get_by_label("TV Shows Titles").select_option("monitored")
    main.get_by_role("link", name="Settings", exact=True).click()
    expect(link).to_contain_text("Unsaved")
    link.click()
    expect(days).to_have_value("2")
    movies.locator("summary").click()
    expect(movies.get_by_label("Disney+")).to_be_checked()
    main.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"].get("tv_recheck_days") == 7)
    saved = server.config()["settings"]
    assert saved["movies_recheck_days"] == 2
    assert saved["movies_recheck_services"] == ["DSNP"]
    assert saved["movies_recheck_mode"] == "full" and saved["tv_recheck_mode"] == "partial"
    assert saved["movies_recheck_scope"] == "missing" and saved["tv_recheck_scope"] == "monitored"
    full.click()
    expect(movies.get_by_role("status")).to_contain_text("1 checked")
    report = server.web.movies.read_state(server.web.sonarr_sync.COORDINATOR)
    assert list(report) == ["700001"]
    assert report["700001"]["search"]["searched"] == ["DSNP"]
    assert report["700001"]["search"]["matches"][0]["service"] == "DSNP"
    partial.click()
    expect(movies.get_by_role("status")).to_contain_text("1 skipped")
    assert not server.downloader.jobs
    assert server.web.movies.read_state(server.web.sonarr_sync.COORDINATOR) == report
    assert_accessible(screen)


def test_unconfigured_radarr_and_refused_period(downstream, tmp_path, page):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.goto(server.url + "/#/settings/availability")
    movies = page.get_by_role("region", name="Movies")
    expect(movies.get_by_role("status")).to_contain_text("Set up Radarr")
    expect(movies.get_by_role("button", name="Force full recheck")).to_be_disabled()
    days = movies.get_by_role("spinbutton")
    days.fill("1.5")
    page.get_by_role("button", name="Save").click()
    expect(days).to_have_attribute("aria-invalid", "true")
    expect(days).to_have_value("1.5")
    assert not server.config()["settings"].get("movies_recheck_days")


def test_running_recheck_disables_both_actions_and_recovers_after_connection_failure(
    downstream, tmp_path, page, monkeypatch
):
    server = downstream(with_radarr(tmp_path))
    server.sonarr.radarr = [FILM]
    release = threading.Event()
    read = server.web.radarr.radarr_movies

    def offline(*args):
        release.wait(12)
        raise OSError("http://secret@radarr")

    server.log_in(page)
    page.goto(server.url + "/#/settings/availability")
    movies = page.get_by_role("region", name="Movies")
    full = movies.get_by_role("button", name="Force full recheck")
    partial = movies.get_by_role("button", name="Force partial recheck")
    progress = movies.get_by_role("status")
    monkeypatch.setattr(server.web.radarr, "radarr_movies", offline)
    try:
        full.click()
        expect(progress).to_contain_text("Running full recheck")
        expect(full).to_be_disabled()
        expect(partial).to_be_disabled()
    finally:
        release.set()
    expect(progress).to_contain_text("Recheck failed")
    expect(progress).not_to_contain_text("secret")
    monkeypatch.setattr(server.web.radarr, "radarr_movies", read)
    partial.click()
    expect(progress).to_contain_text("1 checked")
    expect(progress).not_to_contain_text("Recheck failed")
    assert not server.downloader.jobs

"""The core paths of #447, each at 390px and 1280px, written before the beta UI exists.

Each is xfail(strict=True) until the issue that delivers it removes the mark: a pass before then fails the run.
raises=AssertionError: Playwright's expect fails with one; a harness that breaks errors out instead of hiding. So each
test's first step is an expect the old UI cannot meet (an action on a missing element raises TimeoutError instead).
"""
import re

import pytest
from playwright.sync_api import Page, expect

from beta_harness import (JOB_PROMPT, PASSWORD, SETUP_CODE, SIGN_IN_PROMPT, SONARR_KEY, SONARR_URL,
                          UNSHACKLE_KEY, UNSHACKLE_URL, WAITING_FOLDER, assert_accessible, configured, seed_downloads,
                          wait_until)

CONNECTIONS = {"sonarr_url": SONARR_URL, "sonarr_api_key": SONARR_KEY, "sonarr_downloads": "/downloads",
               "unshackle_mode": "remote", "unshackle_url": UNSHACKLE_URL, "unshackle_api_key": UNSHACKLE_KEY}


def pending(issue: int, what: str):
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=f"#{issue} delivers {what}")


def nav(page: Page, name: str):
    """The app's sections: a tab bar at 390px, a sidebar at 1280px, the same links in both."""
    return page.get_by_role("navigation").get_by_role("link", name=name, exact=True)


def heading(page: Page, name: str):
    return page.get_by_role("heading", name=name, exact=True)


def connections(server) -> dict:
    """What config.yaml holds of CONNECTIONS: a setup or a restore must save all of it."""
    settings = server.config()["settings"]
    return {key: settings.get(key) for key in CONNECTIONS}


def jobs_for(server, episode: str) -> list[dict]:
    return [job for job in server.unshackle.jobs.values() if job["wanted"] == [episode]]


@pending(449, "setup")
def test_1_setup_from_a_new_install(downstream, screen):
    server = downstream(env={"SONARR_URL": SONARR_URL, "UNSHACKLE_URL": UNSHACKLE_URL})
    screen.goto(server.url)
    expect(heading(screen, "Set Up DownStream")).to_be_visible()
    screen.get_by_label("Setup Code").fill(SETUP_CODE)
    screen.get_by_role("button", name="Continue").click()
    expect(heading(screen, "Password")).to_be_visible()
    screen.get_by_label("Password", exact=True).fill(PASSWORD)
    screen.get_by_label("Confirm").fill(PASSWORD)
    screen.get_by_role("button", name="Continue").click()
    expect(heading(screen, "Sonarr")).to_be_visible()
    expect(screen.get_by_label("URL")).to_have_value(SONARR_URL)  # prefilled from the environment (setup/found)
    screen.get_by_label("API Key").fill(SONARR_KEY)
    screen.get_by_label("Downloads Folder").fill("/downloads")  # required (web.py setup)
    screen.get_by_role("button", name="Test").click()
    expect(screen.get_by_text("Connected")).to_be_visible()
    screen.get_by_role("button", name="Continue").click()
    expect(heading(screen, "Unshackle")).to_be_visible()
    expect(screen.get_by_role("radio", name="Remote")).to_be_checked()
    expect(screen.get_by_label("URL")).to_have_value(UNSHACKLE_URL)
    screen.get_by_label("API Key").fill(UNSHACKLE_KEY)
    screen.get_by_role("button", name="Finish Setup").click()
    expect(heading(screen, "Series")).to_be_visible()
    assert server.config()["auth"]["password"]
    assert connections(server) == CONNECTIONS
    assert_accessible(screen)


@pending(449, "setup")
def test_1_setup_restores_a_backup(downstream, tmp_path, screen):
    server = downstream(backup=configured(tmp_path))
    screen.goto(server.url)
    expect(heading(screen, "Set Up DownStream")).to_be_visible()
    screen.get_by_label("Setup Code").fill(SETUP_CODE)
    screen.get_by_role("button", name="Restore From Backup").click()
    expect(heading(screen, "Restore")).to_be_visible()
    screen.get_by_role("radio").first.check()
    screen.get_by_label("Password").fill(PASSWORD)
    screen.get_by_role("button", name="Restore").click()
    expect(heading(screen, "Restored")).to_be_visible()
    screen.get_by_role("button", name="Continue").click()
    expect(heading(screen, "Series")).to_be_visible()
    assert 900001 in server.config()["series"]
    assert connections(server) == CONNECTIONS
    assert_accessible(screen)


@pending(449, "login and logout")
def test_2_login_logout_and_an_expired_session(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    screen.goto(server.url)
    sign_in = screen.get_by_role("button", name="Sign In")
    expect(sign_in).to_be_visible()
    assert_accessible(screen)
    screen.get_by_label("Password").fill("wrong")
    sign_in.click()
    expect(screen.get_by_text("Wrong password")).to_be_visible()
    screen.get_by_label("Password").fill(PASSWORD)
    sign_in.click()
    nav(screen, "Settings").click()
    screen.get_by_role("button", name="Sign Out").click()
    expect(sign_in).to_be_visible()
    screen.get_by_label("Password").fill(PASSWORD)
    sign_in.click()
    expect(nav(screen, "Downloads")).to_be_visible()
    screen.context.clear_cookies()  # the session is gone: the next request is refused
    nav(screen, "Downloads").click()
    expect(sign_in).to_be_visible()


@pending(451, "series")
def test_3_series_set_up_and_stop_managing(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(server.url)
    expect(heading(screen, "Managed")).to_be_visible()
    expect(heading(screen, "Not Managed")).to_be_visible()
    screen.get_by_role("link", name=re.compile("The Long Field")).click()
    expect(heading(screen, "The Long Field")).to_be_visible()
    screen.get_by_role("button", name=re.compile("^Service")).click()
    screen.get_by_role("option", name=re.compile("ATVP|Apple TV")).click()
    screen.get_by_label("Series").fill("The Long Field")
    screen.get_by_role("button", name="Search").click()
    screen.get_by_role("radio", name=re.compile("The Long Field")).check()
    screen.get_by_role("button", name="Check").click()
    expect(screen.get_by_text(re.compile(r"\d+ episodes"))).to_be_visible()  # what the probe found
    screen.get_by_role("button", name="Manage Series").click()
    managed = lambda: server.config()["series"].get(900002) or {}
    wait_until(lambda: managed().get("service") == "ATVP" and "the-long-field" in str(managed().get("title")))
    assert_accessible(screen)
    nav(screen, "Series").click()
    screen.get_by_role("link", name=re.compile("Harbor Lights")).click()
    screen.get_by_role("button", name="Stop Managing").click()
    screen.get_by_role("alertdialog").get_by_role("button", name="Stop Managing").click()
    wait_until(lambda: 900001 not in server.config()["series"])


@pending(451, "episodes")
def test_4_episodes_download_the_missing_ones(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(server.url)
    expect(heading(screen, "Managed")).to_be_visible()  # the Series screen, where a signed-in visit lands
    screen.get_by_role("link", name=re.compile("Harbor Lights")).click()
    screen.get_by_role("link", name="All Episodes").click()
    expect(heading(screen, "Episodes")).to_be_visible()
    screen.get_by_role("checkbox", name=re.compile("S01E03")).check()
    expect(screen.get_by_text("1 Selected")).to_be_visible()
    screen.get_by_role("button", name="Download").click()
    wait_until(lambda: jobs_for(server, "S01E03"), 15)
    assert_accessible(screen)


@pending(452, "downloads")
def test_5_downloads(downstream, tmp_path, screen):
    seed_downloads(tmp_path)
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    api = {"X-Unshackle": "1"}
    paused = screen.request.post(f"{server.url}/api/download", data={"episodeIds": [1003]}, headers=api).json()["job_id"]
    screen.goto(server.url)
    expect(heading(screen, "Managed")).to_be_visible()  # the Series screen, where a signed-in visit lands
    nav(screen, "Downloads").click()
    expect(heading(screen, "Downloads")).to_be_visible()
    screen.get_by_role("button", name="Sync Now").click()
    screen.get_by_role("textbox", name=JOB_PROMPT).fill("123456")  # answer the download's question
    screen.get_by_role("button", name="Send").click()
    wait_until(lambda: "123456" in server.unshackle.answers, 15)
    screen.get_by_role("button", name=re.compile("Stop Harbor Lights S01E03")).click()
    wait_until(lambda: all(job["status"] == "cancelled" for job in server.unshackle.jobs.values()), 15)
    screen.request.post(f"{server.url}/api/jobs/{paused}/pause", headers=api)
    screen.get_by_role("button", name=re.compile("Resume")).click()
    tried = len(jobs_for(server, "S01E04"))
    screen.get_by_role("button", name=re.compile("Retry Harbor Lights S01E04")).click()
    wait_until(lambda: len(jobs_for(server, "S01E04")) > tried, 15)
    screen.get_by_role("link", name=re.compile("Harbor Lights S01E04")).click()  # its log, as plain text
    expect(screen.get_by_role("log")).to_contain_text("Download failed: session expired")  # FAILED_LOG
    expect(screen.get_by_role("log")).not_to_contain_text("\x1b[")
    screen.go_back()
    waiting = screen.get_by_role("region", name="Waiting to Import")
    waiting.get_by_role("button", name="Delete").click()
    screen.get_by_role("alertdialog").get_by_role("button", name="Delete").click()
    wait_until(lambda: not (tmp_path / "downloads" / WAITING_FOLDER).exists())
    assert_accessible(screen)


@pending(453, "services")
def test_6_services(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    server.web.UNSHACKLE.proxy_refused = "2026-12-01T00:00:00+00:00"  # serve refused its proxies to this key
    screen.goto(server.url)
    expect(heading(screen, "Managed")).to_be_visible()  # the Series screen, where a signed-in visit lands
    nav(screen, "Services").click()
    expect(heading(screen, "Services")).to_be_visible()
    apple = screen.get_by_role("region", name=re.compile("ATVP|Apple TV"))
    apple.get_by_role("button", name="Add Cookies").click()
    screen.get_by_role("dialog").get_by_label("Cookies").fill(".tv.apple.com\tTRUE\t/\tTRUE\t2000000000\tsession\tbeta\n")
    screen.get_by_role("dialog").get_by_role("button", name="Save").click()
    wait_until(lambda: list((tmp_path / "cookies").glob("*.txt")))
    apple.get_by_role("button", name=re.compile("Delete Cookies")).click()
    screen.get_by_role("alertdialog").get_by_role("button", name="Delete").click()
    wait_until(lambda: not list((tmp_path / "cookies").glob("*.txt")))
    apple.get_by_role("button", name="Sign In").click()
    screen.get_by_role("dialog").get_by_label(SIGN_IN_PROMPT).fill("654321")
    screen.get_by_role("dialog").get_by_role("button", name="Send").click()
    wait_until(lambda: "654321" in server.unshackle.answers, 15)
    apple.get_by_role("button", name="Sign In").click()
    screen.get_by_role("dialog").get_by_role("button", name="Cancel").click()
    wait_until(lambda: not server.unshackle.sessions, 15)
    apple.get_by_role("button", name="Check").click()
    expect(apple.get_by_text(re.compile("Passed|Failed"))).to_be_visible()
    screen.get_by_role("button", name="Allow").click()  # Unshackle's own proxies
    wait_until(lambda: "server_proxy: true" in (tmp_path / "unshackle" / "unshackle.yaml").read_text())
    assert_accessible(screen)


@pending(453, "settings")
def test_7_settings(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(server.url)
    expect(heading(screen, "Managed")).to_be_visible()  # the Series screen, where a signed-in visit lands
    nav(screen, "Settings").click()
    expect(heading(screen, "Settings")).to_be_visible()
    sonarr = screen.get_by_role("region", name="Sonarr")
    sonarr.get_by_role("button", name="Test").click()
    expect(sonarr.get_by_text("Connected")).to_be_visible()
    screen.get_by_role("button", name="Save").click()
    screen.get_by_role("button", name="Password").click()
    screen.get_by_role("dialog").get_by_label("Current Password").fill(PASSWORD)
    screen.get_by_role("dialog").get_by_label("New Password").fill("a-new-beta-password")
    screen.get_by_role("dialog").get_by_role("button", name="Save").click()
    screen.get_by_role("button", name="New API Key").click()
    screen.get_by_role("dialog").get_by_label("Password").fill("a-new-beta-password")
    screen.get_by_role("dialog").get_by_role("button", name="Create").click()
    expect(screen.get_by_role("dialog").get_by_role("textbox")).to_have_value(re.compile(r"\w{20,}"))
    screen.get_by_role("dialog").get_by_role("button", name="Done").click()
    screen.get_by_role("button", name="Delete API Key").click()
    screen.get_by_role("alertdialog").get_by_role("button", name="Delete").click()
    with screen.expect_download() as backup:
        screen.get_by_role("button", name="Download Backup").click()
    assert backup.value.suggested_filename.endswith(".yaml")
    screen.get_by_role("button", name="Restore From Backup").click()
    expect(screen.get_by_role("dialog").get_by_role("button", name="Choose File")).to_be_visible()
    assert_accessible(screen)

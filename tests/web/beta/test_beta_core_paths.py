"""The core paths of #447, each at 390px and 1280px."""

import base64
import re

import pytest
from playwright.sync_api import Locator, Page, expect

from beta_harness import (
    edit_listing,
    searchable_services,
    API_KEY,
    CONNECTIONS,
    HEADERS,
    JOB_PROMPT,
    MOVED_DOWNLOADS,
    OVERWRITING,
    OVERWRITTEN,
    PASSWORD,
    SETUP_CODE,
    SIGN_IN_PROMPT,
    SONARR_KEY,
    SONARR_URL,
    DOWNSTREAM_DL_URL,
    WAITING_TO_DELETE,
    WAITING_TO_IMPORT,
    assert_accessible,
    configured,
    connections,
    jobs_for,
    on_screen,
    save_config,
    seed_downloads,
    seed_history,
    wait_until,
)


def nav(page: Page, name: str):
    """The app's sections: a tab bar at 390px, a sidebar at 1280px, the same links in both."""
    return page.get_by_role("navigation").get_by_role("link", name=re.compile(rf"^{name}\b"))  # a count may follow


def heading(page: Page, name: str):
    return page.get_by_role("heading", name=name, exact=True)


# The share of a picture that is dark and the share that is light, counted by the browser: the tests carry no image decoder.
SHARES = """async png => {
  const bytes = Uint8Array.from(atob(png), c => c.charCodeAt(0));
  const picture = await createImageBitmap(new Blob([bytes], { type: 'image/png' }));
  const canvas = new OffscreenCanvas(picture.width, picture.height), pen = canvas.getContext('2d');
  pen.drawImage(picture, 0, 0);
  const data = pen.getImageData(0, 0, picture.width, picture.height).data;
  let dark = 0, light = 0;
  for (let i = 0; i < data.length; i += 4) data[i] < 64 ? dark++ : data[i] > 192 && light++;
  return [dark, light].map(count => count / (data.length / 4));
}"""
LETTERS = 0.2  # of the logo's box: its letters and the ground between them each fill about four tenths


def drawn(page: Page, logo: Locator) -> bool:
    """Whether the logo shows as letters: an empty box is all ground, a solid one all ink."""
    return min(page.evaluate(SHARES, base64.b64encode(logo.screenshot()).decode())) > LETTERS


@pytest.mark.browser_context_args(timezone_id="Australia/Melbourne")
def test_1_setup_from_a_new_install(downstream, screen):
    # TZ=UTC: a server that knows no better zone takes the browser's, and that zone's country
    server = downstream(env={"SONARR_URL": SONARR_URL, "DOWNSTREAM_DL_URL": DOWNSTREAM_DL_URL, "TZ": "UTC"})
    screen.goto(server.url)
    expect(heading(screen, "Set up DownStream")).to_be_visible()
    screen.get_by_label("Setup code").fill(SETUP_CODE)
    screen.get_by_role("button", name="Continue").click()
    expect(heading(screen, "Create a password")).to_be_visible()
    screen.get_by_label("Password", exact=True).fill(PASSWORD)
    screen.get_by_label("Confirm password").fill(PASSWORD)
    screen.get_by_role("button", name="Continue").click()
    expect(heading(screen, "Sonarr")).to_be_visible()
    expect(screen.get_by_label("Sonarr URL")).to_have_value(SONARR_URL)  # prefilled from the environment (setup/found)
    screen.get_by_label("API key").fill(SONARR_KEY)
    screen.get_by_label("Downloads folder").fill("/downloads")  # required (web.py setup)
    screen.get_by_role("button", name="Test Sonarr").click()
    expect(on_screen(screen, "Connected")).to_be_visible()
    screen.get_by_role("button", name="Continue").click()
    expect(heading(screen, "Downloader")).to_be_visible()
    expect(screen.get_by_label("Run downloader")).to_have_value("local")
    screen.get_by_role("button", name="Test Downloader").click()
    expect(on_screen(screen, "Connected")).to_be_visible()
    screen.get_by_role("button", name="Continue").click()
    expect(heading(screen, "Time zone")).to_be_visible()
    expect(screen.get_by_label("Time zone")).to_have_value("Australia/Melbourne")
    finish = screen.get_by_role("button", name="Finish setup")
    error = "The downloads folder is unavailable"
    screen.route(
        "**/api/setup", lambda route: route.fulfill(status=400, content_type="text/plain", body=error), times=1
    )
    finish.click()
    expect(screen.get_by_role("alert")).to_contain_text(error)
    expect(finish).to_be_focused()
    finish.click()
    expect(heading(screen, "Setup complete")).to_be_visible()
    screen.get_by_role("button", name="Open Home").click()
    expect(heading(screen, "Home")).to_be_visible()
    assert server.config()["auth"]["password"]
    assert connections(server) == CONNECTIONS
    settings = server.config()["settings"]
    assert (settings["timezone"], settings["country"]) == ("Australia/Melbourne", "AU")
    assert_accessible(screen)


def test_1_an_edit_while_a_test_runs_is_tested_again(downstream, screen):
    server = downstream(env={"SONARR_URL": SONARR_URL, "SONARR_API_KEY": SONARR_KEY})  # the empty key field passes too
    screen.goto(server.url)
    screen.get_by_label("Setup code").fill(SETUP_CODE)
    screen.get_by_role("button", name="Continue").click()
    screen.get_by_label("Password", exact=True).fill(PASSWORD)
    screen.get_by_label("Confirm password").fill(PASSWORD)
    screen.get_by_role("button", name="Continue").click()
    screen.get_by_label("Downloads folder").fill("/downloads")
    held = []
    screen.route("**/api/sonarr/test", lambda route: held.append(route))  # its answer waits until the key is edited
    test = screen.get_by_role("button", name="Test Sonarr")
    test.click()
    while not held:
        screen.wait_for_timeout(20)
    screen.get_by_label("API key").fill(SONARR_KEY)
    with screen.expect_response("**/api/sonarr/test"):
        held[0].fallback()
    expect(test).not_to_have_attribute("aria-disabled", "true")  # the answer came, about the key as it was
    expect(on_screen(screen, "Connected")).to_have_count(0)
    screen.unroute("**/api/sonarr/test")
    with screen.expect_request("**/api/sonarr/test"):  # Continue tests the key as it is now
        screen.get_by_role("button", name="Continue").click()
    expect(heading(screen, "Downloader")).to_be_visible()


def test_1_setup_restores_a_backup(downstream, tmp_path, screen):
    server = downstream(backup=configured(tmp_path))
    screen.goto(server.url)
    expect(heading(screen, "Set up DownStream")).to_be_visible()
    screen.get_by_label("Setup code").fill(SETUP_CODE)
    screen.get_by_role("button", name="Restore from backup").click()
    expect(heading(screen, "Restore backup")).to_be_visible()
    screen.get_by_role("radio").first.check()
    screen.get_by_label("Password").fill(PASSWORD)
    screen.get_by_role("button", name="Restore").click()
    expect(heading(screen, "Backup restored")).to_be_visible()
    screen.get_by_role("button", name="Open Home").click()
    expect(heading(screen, "Home")).to_be_visible()
    assert 900001 in server.config()["series"]
    restored = connections(server)
    assert restored["sonarr_url"] == CONNECTIONS["sonarr_url"]
    assert restored["sonarr_downloads"] == CONNECTIONS["sonarr_downloads"]
    assert restored["sonarr_api_key"] is None
    assert_accessible(screen)


def test_2_login_logout_and_an_expired_session(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    with screen.expect_response("**/wordmark.svg") as asked:  # the sign-in screen asks for its logo, and gets it
        screen.goto(server.url)
    assert asked.value.ok
    sign_in = screen.get_by_role("button", name="Sign in", exact=True)
    expect(sign_in).to_be_visible()
    expect(heading(screen, "Sign in")).to_be_visible()
    logo = screen.get_by_role("banner").get_by_role("img", name="DownStream")
    expect(logo).to_be_visible()  # the logo heads the screen,
    wait_until(lambda: drawn(screen, logo))  # as letters
    assert_accessible(screen)
    screen.get_by_label("Password").fill("wrong")
    sign_in.click()
    expect(on_screen(screen, "Wrong password")).to_be_visible()
    screen.get_by_label("Password").fill(PASSWORD)
    sign_in.click()
    expect(heading(screen, "Home")).to_be_visible()
    expect(screen.get_by_role("navigation", name="DownStream").get_by_role("link")).to_have_count(5)
    nav(screen, "Settings").click()
    screen.get_by_role("main").get_by_role("link", name=re.compile(r"^Account\b")).click()
    screen.get_by_role("button", name="Sign Out", exact=True).click()
    screen.get_by_role("alertdialog", name="Sign out of this browser?").get_by_role(
        "button", name="Sign out", exact=True
    ).click()
    expect(sign_in).to_be_visible()
    screen.get_by_label("Password").fill(PASSWORD)
    sign_in.click()
    downloads = nav(screen, "Downloads")
    expect(downloads).to_have_attribute("href", "#/downloads")
    # Only Downloads asks for leftovers. Hold other calls so a background 401 cannot sign us out first.
    held = []
    screen.route(f"{server.url}/api/**", lambda route: held.append(route))
    screen.route(f"{server.url}/api/leftovers", lambda route: route.continue_())
    screen.context.clear_cookies()
    with screen.expect_response(f"{server.url}/api/leftovers") as refused:
        downloads.click()
    assert refused.value.status == 401
    expect(heading(screen, "Session expired")).to_be_visible()
    expect(sign_in).to_be_visible()


def test_3_series_set_up_and_stop_managing(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    searchable_services(server)
    server.log_in(screen)
    screen.goto(server.url)
    expect(heading(screen, "Home")).to_be_visible()
    nav(screen, "Library").click()
    expect(heading(screen, "Library")).to_be_visible()
    screen.get_by_role("link", name=re.compile("The Long Field")).click()
    expect(heading(screen, "The Long Field")).to_be_visible()
    screen.get_by_role("button", name="Start Managing").click()
    panel = edit_listing(screen)
    assert not server.config()["series"][900002].get("service")
    panel.get_by_label("Listing URL or ID").fill("The Long Field")
    panel.get_by_role("button", name="Search", exact=True).click()
    panel.get_by_role("button", name=re.compile("The Long Field")).click()
    panel.get_by_role("button", name="Check match", exact=True).click()
    expect(panel.locator(".m31-good")).to_contain_text(re.compile(r"\d+ episodes"))  # what the probe found
    panel.get_by_role("button", name="Use suggested", exact=True).click()  # Sonarr's season 1 is the service's 2
    panel.get_by_role("button", name="Review changes", exact=True).click()
    panel.get_by_role("button", name="Save match", exact=True).click()
    managed = lambda: server.config()["series"].get(900002) or {}
    wait_until(
        lambda: (
            managed().get("service") == "ATVP"
            and "the-long-field" in str(managed().get("title"))
            and managed()["sources"][0].get("season_map") == {1: 2}
        )
    )
    expect(panel).to_be_hidden()
    assert_accessible(screen)

    before = managed()
    screen.get_by_role("button", name="Stop Managing", exact=True).click()
    screen.get_by_role("alertdialog").get_by_role("button", name="Stop Managing").click()
    expect(screen.get_by_role("button", name="Start Managing")).to_be_visible()
    assert managed() == {**before, "managed": False}
    screen.goto(f"{server.url}/#/series")
    expect(heading(screen, "Library")).to_be_visible()
    series_link = screen.get_by_role("link", name=re.compile(r"The Long Field.*Available to manage"))
    expect(series_link).to_be_visible()
    series_link.click()
    screen.get_by_role("button", name="Start Managing").click()
    expect(screen.get_by_role("button", name="Stop Managing")).to_be_visible()
    assert managed() == before


def test_4_episodes_download_the_missing_ones(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(server.url)
    expect(heading(screen, "Home")).to_be_visible()
    nav(screen, "Library").click()
    expect(heading(screen, "Library")).to_be_visible()
    screen.get_by_role("link", name=re.compile("Harbor Lights")).click()
    expect(heading(screen, "Harbor Lights")).to_be_visible()
    screen.get_by_role("checkbox", name=re.compile("S01E03")).check()
    review = screen.get_by_role("button", name="Review (1)", exact=True)
    expect(review).to_be_enabled()
    review.click()
    dialog = screen.get_by_role("dialog")
    dialog.get_by_role("button", name="Start 1 download", exact=True).click()
    wait_until(lambda: jobs_for(server, "S01E03"), 15)
    expect(dialog).to_be_hidden()
    assert_accessible(screen)


def test_5_downloads(downstream, tmp_path, screen):
    seed_downloads(tmp_path)
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    runs = lambda: screen.request.get(f"{server.url}/api/runs").json()
    screen.goto(server.url)
    nav(screen, "Downloads").click()
    expect(heading(screen, "Downloads")).to_be_visible()
    screen.get_by_role("link", name=re.compile("Harbor Lights S01E03")).click()  # the failed run's log, as plain text
    log = screen.get_by_role("log")
    expect(log).to_contain_text("Download failed: session expired")  # FAILED_LOG
    expect(log).to_contain_text(OVERWRITING)
    expect(log).not_to_contain_text(OVERWRITTEN)  # a bare \r wrote over it
    expect(log).not_to_contain_text("\x1b[")
    nav(screen, "Downloads").click()  # back to the list: a wide window opens the log in place, with no step to go back
    # Trigger library sync from the Notification Bell's Activity view (takes S01E04, aired within auto_days).
    screen.get_by_role("button", name=re.compile(r"^Notifications\b")).click()
    bell = screen.locator("dialog.bell-panel[open]")
    expect(bell).to_be_visible()
    bell.locator(".bell-sync-footer").click()
    bell.get_by_role("button", name="Sync now", exact=True).click()
    bell.get_by_role("button", name="Close", exact=True).click()
    expect(bell).to_have_count(0)
    screen.get_by_role("textbox", name=JOB_PROMPT).fill("123456")  # answer the download's question
    screen.get_by_role("button", name="Send").click()
    wait_until(lambda: "123456" in server.downloader.answers, 15)
    screen.get_by_role("button", name=re.compile("Stop Harbor Lights S01E04")).click()
    screen.get_by_role("button", name="Cancel job", exact=True).click()
    wait_until(lambda: jobs_for(server, "S01E04")[0]["status"] == "cancelled", 15)
    wait_until(lambda: not [run for run in runs() if run["outcome"] == "running"], 15)  # its run over too
    screen.get_by_role("button", name=re.compile("Retry Harbor Lights S01E03")).click()
    wait_until(lambda: jobs_for(server, "S01E03"), 15)
    expect(screen.get_by_role("textbox", name=JOB_PROMPT)).to_be_visible()  # the page shows it running, not queued
    screen.get_by_role("button", name=re.compile("Stop Harbor Lights S01E03")).click()
    screen.get_by_role("button", name="Cancel job", exact=True).click()
    wait_until(lambda: jobs_for(server, "S01E03")[0]["status"] == "cancelled", 15)
    wait_until(lambda: not [run for run in runs() if run["outcome"] == "running"], 15)  # its job over too
    # a job of two episodes, paused as the backend pauses one itself (a proxy that keeps failing): its waiting episode
    # shows it and does not start when the running one ends; Resume starts it
    job = screen.request.post(f"{server.url}/api/ui/download", data={"episodeIds": [1003, 1004]}, headers=HEADERS)
    assert job.ok, job.text()
    batch = job.json()["job_id"]
    wait_until(lambda: len(jobs_for(server, "S01E03")) == 2, 15)
    paused = lambda: [run for run in runs() if run.get("batch") == batch and run.get("waiting") and run.get("paused")]
    assert screen.request.post(f"{server.url}/api/jobs/{batch}/pause", headers=HEADERS).ok
    assert paused()
    screen.reload()  # paused behind the page's back: /api/runs/live says nothing of an episode that only waits
    screen.get_by_role("button", name=re.compile("Stop Harbor Lights S01E03")).click()
    screen.get_by_role("button", name="Cancel job", exact=True).click()
    wait_until(lambda: jobs_for(server, "S01E03")[-1]["status"] == "cancelled", 15)
    wait_until(
        lambda: not [run for run in runs() if run["sxxeyy"] == "S01E03" and run["outcome"] == "running"],
        15,
    )
    assert paused()  # its run over, and the next episode still held back
    held = len(jobs_for(server, "S01E04"))
    screen.get_by_role("button", name=re.compile("Resume")).click()
    wait_until(lambda: len(jobs_for(server, "S01E04")) > held, 15)  # the held episode downloads
    assert not paused()
    if screen.viewport_size["width"] == 390:  # a screen of its own there, behind a row of Downloads (the mockup)
        screen.get_by_role("link", name=re.compile("Ready to Import")).click()
    waiting = screen.get_by_role("region", name="Ready to Import")
    waiting.get_by_role("button", name=re.compile("Import Harbor Lights S01E02")).click()
    wait_until(
        lambda: 1002 in server.sonarr.files and not (tmp_path / "downloads" / WAITING_TO_IMPORT).exists(),
        15,
    )
    waiting.get_by_role("button", name=re.compile("Delete Harbor Lights S01E01")).click()
    screen.get_by_role("alertdialog").get_by_role("button", name="Delete").click()
    wait_until(lambda: not (tmp_path / "downloads" / WAITING_TO_DELETE).exists())
    expect(screen.get_by_role("alertdialog")).to_be_hidden()  # its fade out over: axe reads colours mid-fade
    assert_accessible(screen)


def test_6_services(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(server.url)
    nav(screen, "Settings").click()
    screen.get_by_role("main").get_by_role("link", name=re.compile(r"^Services\b")).click()
    expect(heading(screen, "Services")).to_be_visible()
    apple = screen.get_by_role("region", name=re.compile("ATVP|Apple TV"))
    apple.get_by_role("button", name="Add Cookies").click()
    screen.get_by_role("dialog").get_by_label("Cookies").fill(
        ".tv.apple.com\tTRUE\t/\tTRUE\t2000000000\tsession\tbeta\n"
    )
    screen.get_by_role("dialog").get_by_role("button", name="Save").click()
    wait_until(lambda: list((tmp_path / "cookies").glob("*.txt")))
    apple.get_by_role("button", name=re.compile("Delete Cookies")).click()
    screen.get_by_role("alertdialog").get_by_role("button", name="Delete").click()
    wait_until(lambda: not list((tmp_path / "cookies").glob("*.txt")))
    apple.get_by_role("button", name="Sign In").click()
    screen.get_by_role("dialog").get_by_label(SIGN_IN_PROMPT).fill("654321")
    screen.get_by_role("dialog").get_by_role("button", name="Send").click()
    wait_until(lambda: "654321" in server.downloader.answers, 15)
    expect(screen.get_by_role("dialog")).to_be_hidden()  # signed in: the next Sign In starts a new session
    apple.get_by_role("button", name="Sign In").click()
    expect(screen.get_by_role("dialog").get_by_label(SIGN_IN_PROMPT)).to_be_visible()
    screen.get_by_role("dialog").get_by_role("button", name="Cancel").click()
    wait_until(lambda: not server.downloader.sessions, 15)
    screen.get_by_role("button", name="Check All").click()  # POST /api/service-checks checks every service
    expect(apple.get_by_text("Passed")).to_be_visible(timeout=10_000)  # a check takes the server a few seconds
    assert_accessible(screen)


def test_7_settings(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(server.url)
    nav(screen, "Settings").click()  # from wherever a signed-in visit lands
    expect(heading(screen, "Settings")).to_be_visible()
    main = screen.get_by_role("main")
    main.get_by_role("link", name=re.compile(r"^Connections\b")).click()  # the index's places (#196)
    sonarr = screen.get_by_role("region", name="Sonarr")
    sonarr.get_by_role("button", name="Test").click()
    expect(sonarr.get_by_text("Connected")).to_be_visible()
    sonarr.get_by_label("Downloads Folder").fill(MOVED_DOWNLOADS)
    screen.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"]["sonarr_downloads"] == MOVED_DOWNLOADS)
    main.get_by_role("link", name="Settings", exact=True).click()
    main.get_by_role("link", name=re.compile(r"^Account\b")).click()
    screen.get_by_role("button", name="Password").click()
    screen.get_by_role("dialog").get_by_label("Current Password").fill(PASSWORD)
    screen.get_by_role("dialog").get_by_label("New Password").fill("a-new-beta-password")
    screen.get_by_role("dialog").get_by_role("button", name="Save").click()
    expect(screen.get_by_role("dialog")).to_be_hidden()  # saved, and the session renewed, before the next dialog
    screen.get_by_role("button", name="New API Key").click()
    screen.get_by_role("dialog").get_by_label("Password").fill("a-new-beta-password")
    screen.get_by_role("dialog").get_by_role("button", name="Create").click()
    expect(screen.get_by_role("dialog").get_by_role("textbox")).to_have_value(API_KEY)
    screen.get_by_role("dialog").get_by_role("button", name="Done").click()
    screen.get_by_role("button", name="Delete API Key").click()
    screen.get_by_role("alertdialog").get_by_role("button", name="Delete").click()
    wait_until(lambda: "api_key" not in server.config()["auth"])
    main.get_by_role("link", name="Settings", exact=True).click()
    main.get_by_role("link", name=re.compile(r"^Maintenance\b")).click()
    screen.get_by_role("button", name="Download Backup").click()  # POST /api/backup asks for the password again
    screen.get_by_role("dialog").get_by_label("Password").fill("a-new-beta-password")
    with screen.expect_download() as backup:
        screen.get_by_role("dialog").get_by_role("button", name="Download").click()
    assert backup.value.suggested_filename.endswith(".yaml")
    assert save_config(screen, server.url, {"series:900001": None}).ok  # changed since the backup
    screen.get_by_role("button", name="Restore From Backup").click()
    with screen.expect_file_chooser() as chooser:
        screen.get_by_role("dialog").get_by_role("button", name="Choose File").click()
    chooser.value.set_files(backup.value.path())
    screen.get_by_role("dialog").get_by_label("Password").fill("a-new-beta-password")
    screen.get_by_role("dialog").get_by_role("button", name="Restore").click()
    wait_until(lambda: 900001 in server.config()["series"])  # back, as the backup has it
    restored = connections(server)
    assert restored["sonarr_url"] == CONNECTIONS["sonarr_url"]
    assert restored["sonarr_api_key"] == CONNECTIONS["sonarr_api_key"]
    assert restored["sonarr_downloads"] == MOVED_DOWNLOADS
    expect(screen.get_by_role("dialog")).to_be_hidden()  # closed once the restored settings show: a scan mid-fade fails
    assert_accessible(screen)


@pytest.mark.browser_context_args(timezone_id="Australia/Melbourne")
def test_8_catch_up_and_stats(downstream, tmp_path, screen):
    seed_history(tmp_path)
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(server.url)
    expect(heading(screen, "Home")).to_be_visible()
    screen.get_by_role("main").get_by_role("link", name=re.compile(r"^Catch-up\b")).click()
    expect(heading(screen, "Catch-Up")).to_be_visible()
    screen.get_by_label("Aired", exact=True).select_option(label="Last 7 Days")
    screen.locator("[data-expand]").first.click()
    expect(screen.get_by_role("checkbox", name=re.compile("Episode 3"))).to_have_count(0)  # aired 20 days ago
    screen.get_by_role("checkbox", name=re.compile("^Harbor Lights Episode 4 S01E04")).check()
    expect(on_screen(screen, "1 Selected")).to_be_visible()
    with screen.expect_request(re.compile(r"/api/ui/download$")) as asked:
        screen.get_by_role("button", name="Review 1").click()
        screen.get_by_role("dialog", name="Review selection").get_by_role("button", name="Queue 1").click()
    assert asked.value.post_data_json == {"episodeIds": [1004]}
    expect(screen.locator("#live")).to_have_text("1 episode queued")
    expect(screen.get_by_role("checkbox", name=re.compile("Episode 4"))).to_have_count(0)  # queued: not offered again
    wait_until(lambda: jobs_for(server, "S01E04"), 15)
    screen.locator("main").evaluate("m => Promise.all(m.getAnimations().map(a => a.finished))")
    assert_accessible(screen)
    nav(screen, "Settings").click()
    screen.get_by_role("main").get_by_role("link", name=re.compile(r"^Statistics\b")).click()
    expect(heading(screen, "Stats")).to_be_visible()
    expect(screen.get_by_role("region", name="Last 30 Days")).to_contain_text("75%")
    expect(
        screen.get_by_role("region", name="By Service").get_by_role("row", name=re.compile(r"^Apple TV\+"))
    ).to_be_visible()
    screen.locator("main").evaluate("m => Promise.all(m.getAnimations().map(a => a.finished))")
    assert_accessible(screen)

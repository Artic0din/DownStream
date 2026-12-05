"""Services and Settings (#453): the states and refusals the core paths leave out, as a person sees them.

A refusal shows in the server's own words, so each test asks the server for them and looks for them on the page.
"""
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from playwright.sync_api import Page, expect

from beta_harness import (API_KEY, HEADERS, PASSWORD, SONARR_URL, UNSHACKLE_URL, assert_accessible, configured, save_config,
                          wait_until)
from unshacklarr import offsite

MELBOURNE = ZoneInfo("Australia/Melbourne")
PAIRING = "Approve this device\nOpen: https://www.stan.com.au/activate\nCode: 7KQ2-X9"
FOLDERS = {"Cookies Folder": "/srv/cookies", "Cache Folder": "/srv/cache", "Config Folder": "/srv/unshackle"}


def visit(downstream, tmp_path, page: Page, path: str, config: dict | None = None):
    server = downstream(config or configured(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/{path}")
    return server


def said(page: Page, path: str, body: dict) -> str:
    """What the server answers a refused request, word for word."""
    answer = page.request.post(page.url.split("#")[0].rstrip("/") + path, headers=HEADERS, data=body)
    assert not answer.ok, answer.status
    return answer.text()


def test_services_without_a_managed_series_say_so(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "services", {**configured(tmp_path), "series": {}})
    expect(page.get_by_role("heading", name="No Services in Use")).to_be_visible()
    expect(page.get_by_role("link", name="Go to Series")).to_be_visible()
    assert_accessible(page)


def test_unshackle_out_of_reach_is_the_screen(downstream, tmp_path, page: Page):
    error = "unshackle serve is unreachable at http://unshackle.test:8786: Connection refused"
    page.route(re.compile(r"/api/status\?auth=1$"), lambda route: route.fulfill(json={"unshackle": {"ok": False, "error": error}}))
    visit(downstream, tmp_path, page, "services")
    expect(page.get_by_role("heading", name="Can’t Reach Unshackle")).to_be_visible()
    expect(page.get_by_text(error)).to_be_visible()
    expect(page.get_by_role("button", name="Try Again")).to_be_visible()


def test_a_refused_cookie_file_keeps_the_sheet_open_with_the_reason(downstream, tmp_path, page: Page):
    pasted = "NetflixId=v%3D3%26ct%3DBgjHlOvc"
    visit(downstream, tmp_path, page, "services")
    page.get_by_role("region", name="Apple TV+").get_by_role("button", name="Add Cookies").click()
    page.get_by_role("dialog").get_by_label("Cookies").fill(pasted)
    page.get_by_role("dialog").get_by_role("button", name="Save").click()
    expect(page.get_by_role("dialog").get_by_text(said(page, "/api/cookies", {"service": "ATVP", "profile": "", "text": pasted}))).to_be_visible()
    assert not list((tmp_path / "cookies").glob("*.txt"))


def test_a_refused_proxy_shows_in_melbourne_time(downstream, tmp_path, page: Page):
    """The browser here is in Paris (TZ=Europe/Paris): the time is still Melbourne's, as the operator reads it."""
    at = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=2)
    server = downstream(configured(tmp_path))
    server.web.UNSHACKLE.proxy_refused = at.isoformat()
    server.log_in(page)
    page.goto(f"{server.url}/#/services")
    here = at.astimezone(MELBOURNE)
    expect(page.get_by_text(f"{here.day} {here:%b}", exact=True)).to_be_visible()


def waiting_on(page: Page, message: str) -> None:
    """/api/busy as it is while unshackle serve waits on a device approval: a service and no run."""
    def busy(route):
        setups = [{"service": "ATVP", "backend": "", "state": "authenticating", "approval": {"message": message}}]
        route.fulfill(json={**route.fetch().json(), "authentication_setups": setups, "approvals": [{"service": "ATVP", "message": message}]})
    page.route(re.compile(r"/api/busy$"), busy)


def test_a_sign_in_waiting_on_a_device_shows_its_link_and_code(downstream, tmp_path, page: Page):
    waiting_on(page, PAIRING)
    server = visit(downstream, tmp_path, page, "services")
    apple = page.get_by_role("region", name="Apple TV+")
    expect(apple.get_by_text("Sign-in waiting for you")).to_be_visible()
    apple.get_by_role("button", name="Sign In").click()
    sheet = page.get_by_role("dialog")
    expect(sheet.get_by_role("link", name="www.stan.com.au/activate")).to_have_attribute("href", "https://www.stan.com.au/activate")
    expect(sheet.get_by_text("7KQ2-X9", exact=True)).to_be_visible()
    expect(sheet.get_by_text("Waiting for approval")).to_be_visible()
    page.wait_for_function("document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)")  # faded in
    assert_accessible(page)
    sheet.get_by_role("button", name="Cancel").click()
    wait_until(lambda: not server.unshackle.sessions, 15)  # cancelled on the server too


def test_a_refused_connection_test_says_why_in_its_row(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings")
    sonarr = page.get_by_role("region", name="Sonarr")
    sonarr.get_by_label("API Key").fill("a-wrong-key")
    sonarr.get_by_role("button", name="Test Sonarr").click()
    expect(sonarr.get_by_text(said(page, "/api/sonarr/test", {"sonarr_url": SONARR_URL, "sonarr_api_key": "a-wrong-key"}))).to_be_visible()
    expect(sonarr.get_by_text("Connected")).to_have_count(0)


def test_a_refused_save_keeps_the_edits_and_says_why(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings")
    sonarr = page.get_by_role("region", name="Sonarr")
    sonarr.get_by_label("URL").fill("http://sonarr.elsewhere.test:8989")  # its key belongs to the old address
    page.get_by_role("button", name="Save").click()
    refusal = page.get_by_role("main").get_by_text("A new Sonarr URL needs its API key too")  # not the screen reader's copy
    expect(refusal).to_be_visible()
    assert server.config()["settings"]["sonarr_url"] == SONARR_URL
    expect(sonarr.get_by_label("URL")).to_have_value("http://sonarr.elsewhere.test:8989")
    sonarr.get_by_label("API Key").fill("the-new-sonarr-key")  # an edit takes the refusal back
    expect(refusal).to_be_hidden()
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"]["sonarr_url"] == "http://sonarr.elsewhere.test:8989")
    expect(sonarr.get_by_label("API Key")).to_have_value("")  # sent once, then masked, never shown


def test_every_folder_saves_and_each_mode_shows_its_own_fields(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings")
    unshackle = page.get_by_role("region", name="Unshackle")
    for label, folder in FOLDERS.items():
        unshackle.get_by_label(label).fill(folder)
    unshackle.get_by_label("Downloads Folder").fill("/srv/unshackle-downloads")
    page.get_by_role("region", name="DownStream").get_by_label("Downloads Folder").fill("/srv/downloads")
    expect(unshackle.get_by_label("Command")).to_be_hidden()
    unshackle.get_by_text("Local", exact=True).click()
    expect(unshackle.get_by_label("Command")).to_be_visible()
    expect(unshackle.get_by_label("URL")).to_be_hidden()
    unshackle.get_by_text("Remote", exact=True).click()
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"]["downloads"] == "/srv/downloads")
    settings = server.config()["settings"]
    assert {k: settings[k] for k in ("cookies_dir", "cache_dir", "unshackle_config_dir", "unshackle_downloads")} == {
        "cookies_dir": "/srv/cookies", "cache_dir": "/srv/cache", "unshackle_config_dir": "/srv/unshackle",
        "unshackle_downloads": "/srv/unshackle-downloads"}


def test_an_encrypted_backup_asks_for_its_passphrase(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings")
    backup = page.request.post(f"{server.url}/api/backup", headers=HEADERS, data={"password": PASSWORD}).json()
    sealed = tmp_path / "downstream.yaml.enc"
    sealed.write_text(offsite.encrypt(backup["text"], "a-beta-passphrase"))
    page.get_by_role("button", name="Restore From Backup").click()
    sheet = page.get_by_role("dialog")
    expect(sheet.get_by_role("button", name="Restore")).to_have_attribute("aria-disabled", "true")  # no file yet
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Choose File").click()
    chooser.value.set_files(sealed)
    expect(sheet.get_by_text("downstream.yaml.enc")).to_be_visible()
    sheet.get_by_label("Password").fill(PASSWORD)
    sheet.get_by_role("button", name="Restore").click()
    expect(sheet.get_by_text("This backup is encrypted: type its passphrase")).to_be_visible()
    sheet.get_by_label("Passphrase").fill("a-beta-passphrase")
    sheet.get_by_role("button", name="Restore").click()
    expect(sheet).to_be_hidden()


def test_an_approval_in_unshackles_own_words_shows_every_line(downstream, tmp_path, page: Page):
    """The current core words an approval itself, over lines of its own, with no Open: or Code: line."""
    waiting_on(page, "Sign in to Stan on your TV\nGo to stan.com.au/activate and enter 7KQ2-X9")
    visit(downstream, tmp_path, page, "services")
    page.get_by_role("region", name="Apple TV+").get_by_role("button", name="Sign In").click()
    sheet = page.get_by_role("dialog")
    expect(sheet.get_by_text("Sign in to Stan on your TV")).to_be_visible()
    expect(sheet.get_by_text("Go to stan.com.au/activate and enter 7KQ2-X9")).to_be_visible()
    expect(sheet.get_by_role("button", name="Copy Code")).to_have_count(0)


def live(page: Page):
    """What the screen reader was last told."""
    return page.locator("#live")


def test_a_save_keeps_what_another_tab_saved_meanwhile(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings")
    unshackle = page.get_by_role("region", name="Unshackle")
    expect(unshackle.get_by_label("Cache Folder")).to_have_value("")
    settings = page.request.get(f"{server.url}/api/state").json()["config"]["settings"]
    assert save_config(page, server.url, {"settings": {**settings, "cache_dir": "/srv/elsewhere"}}).ok  # another tab
    page.get_by_role("region", name="Sonarr").get_by_label("Downloads Folder").fill("/downloads-1")
    page.get_by_role("button", name="Save").click()
    expect(unshackle.get_by_label("Cache Folder")).to_have_value("/srv/elsewhere")  # drawn from what the save answered
    unshackle.get_by_label("Cookies Folder").fill("/srv/cookies-2")
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"]["cookies_dir"] == "/srv/cookies-2")
    assert server.config()["settings"]["cache_dir"] == "/srv/elsewhere"


def test_an_edit_made_while_saving_is_still_to_save(downstream, tmp_path, page: Page):
    held = []
    page.route(re.compile(r"/api/config$"), lambda route: held.append(route) if route.request.method == "PUT" else route.fallback())
    server = visit(downstream, tmp_path, page, "settings")
    unshackle = page.get_by_role("region", name="Unshackle")
    unshackle.get_by_label("Cookies Folder").fill("/srv/cookies-1")
    save = page.get_by_role("button", name="Save")
    save.click()
    while not held:
        page.wait_for_timeout(20)
    unshackle.get_by_label("Cache Folder").fill("/srv/cache-1")  # while the save is on its way
    page.unroute(re.compile(r"/api/config$"))
    held[0].continue_()
    wait_until(lambda: server.config()["settings"]["cookies_dir"] == "/srv/cookies-1")
    expect(unshackle.get_by_label("Cache Folder")).to_have_value("/srv/cache-1")
    expect(save).to_be_enabled()
    save.click()
    wait_until(lambda: server.config()["settings"].get("cache_dir") == "/srv/cache-1")
    expect(save).to_be_disabled()


def test_settings_open_while_sonarr_is_down(downstream, tmp_path, page: Page):
    page.route(re.compile(r"/api/state$"), lambda route: route.fulfill(status=502, content_type="text/plain", body="Sonarr is unreachable"))
    visit(downstream, tmp_path, page, "settings")
    expect(page.get_by_role("region", name="Sonarr").get_by_label("URL")).to_have_value(SONARR_URL)
    expect(page.get_by_role("button", name="Restore From Backup")).to_be_visible()


def test_a_version_unshackle_does_not_give_still_draws_settings(downstream, tmp_path, page: Page):
    page.route(re.compile(r"/api/status$"), lambda route: route.fulfill(
        json={"sonarr": {"ok": True, "version": "5.0.0.2997"}, "unshackle": {"ok": True, "version": None, "services": 2}}))
    visit(downstream, tmp_path, page, "settings")
    expect(page.get_by_role("region", name="Unshackle").get_by_text("Connected · 2 services")).to_be_visible()


def test_an_edit_takes_back_what_a_test_said(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings")
    sonarr = page.get_by_role("region", name="Sonarr")
    sonarr.get_by_role("button", name="Test Sonarr").click()
    expect(sonarr.get_by_text("Connected · 5.0.0")).to_be_visible()
    sonarr.get_by_label("URL").fill("http://sonarr.elsewhere.test:8989")
    expect(sonarr.get_by_text("Connected")).to_have_count(0)


def test_testing_unshackle_in_each_mode(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings")
    unshackle = page.get_by_role("region", name="Unshackle")
    unshackle.get_by_role("button", name="Test Unshackle").click()
    expect(unshackle.get_by_text("Connected · 2 services")).to_be_visible()
    unshackle.get_by_text("Local", exact=True).click()
    expect(unshackle.get_by_text("Connected")).to_have_count(0)  # the mode was tested too
    unshackle.get_by_label("Command").fill("/opt/unshackle/bin/unshackle")
    unshackle.get_by_role("button", name="Test Unshackle").click()
    expect(unshackle.get_by_text("Connected · 2 services")).to_be_visible()


def test_saving_in_local_mode_sends_only_its_own_fields(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings")
    unshackle = page.get_by_role("region", name="Unshackle")
    unshackle.get_by_label("URL").fill("http://unshackle.elsewhere.test:8786")  # needs its key, but Local leaves it
    unshackle.get_by_text("Local", exact=True).click()
    unshackle.get_by_label("Command").fill("/opt/unshackle/bin/unshackle")
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"].get("unshackle_mode") == "local")
    settings = server.config()["settings"]
    assert (settings["unshackle_command"], settings["unshackle_url"]) == ("/opt/unshackle/bin/unshackle", UNSHACKLE_URL)


def test_a_key_of_spaces_is_not_shown_as_saved(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"]["unshackle_api_key"] = ""
    server = visit(downstream, tmp_path, page, "settings", config)
    key = page.get_by_role("region", name="Unshackle").get_by_label("API Key")
    expect(key).not_to_have_attribute("placeholder", re.compile("•"))
    key.fill("   ")
    page.get_by_role("button", name="Save").click()
    expect(page.get_by_role("button", name="Save")).to_be_disabled()
    assert not server.config()["settings"].get("unshackle_api_key", "").strip()
    expect(key).not_to_have_attribute("placeholder", re.compile("•"))


def test_a_password_sheet_waits_for_its_password(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings")
    sheet = page.get_by_role("dialog")
    for row, action, fields in (("^Password", "Save", ("Current Password", "New Password")), ("^New API Key", "Create", ("Password",)),
                                ("^Download Backup", "Download", ("Password",))):
        page.get_by_role("button", name=re.compile(row)).click()
        for name in fields:
            expect(sheet.get_by_role("button", name=action)).to_have_attribute("aria-disabled", "true")  # each try counts toward the lockout
            sheet.get_by_label(name).fill("x")
        expect(sheet.get_by_role("button", name=action)).not_to_have_attribute("aria-disabled", "true")
        sheet.get_by_role("button", name="Cancel").click()
        expect(sheet).to_be_hidden()


def test_a_changed_account_shows_before_the_session_is_read_again(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings")
    expect(page.get_by_role("region", name="Account")).to_be_visible()
    page.route(re.compile(r"/api/session$"), lambda route: route.fulfill(status=503, content_type="text/plain", body="DownStream is restarting"))
    page.get_by_role("button", name="New API Key").click()
    sheet = page.get_by_role("dialog")
    sheet.get_by_label("Password").fill(PASSWORD)
    sheet.get_by_role("button", name="Create").click()
    expect(sheet.get_by_role("textbox")).to_have_value(API_KEY)  # the key, shown once, whatever follows
    sheet.get_by_role("button", name="Done").click()
    expect(page.get_by_role("main").get_by_role("alert")).to_have_text("DownStream is restarting")
    page.get_by_role("button", name=re.compile("^Password")).click()
    sheet.get_by_label("Current Password").fill(PASSWORD)
    sheet.get_by_label("New Password").fill("a-new-beta-password")
    sheet.get_by_role("button", name="Save").click()
    expect(sheet).to_be_hidden()  # changed: the sheet's work is done
    assert server.web.password_ok("a-new-beta-password", server.config()["auth"]["password"])


def test_account_changes_are_heard_and_focus_returns(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings")
    sheet = page.get_by_role("dialog")
    page.get_by_role("button", name=re.compile("^Password")).click()
    sheet.get_by_label("Current Password").fill(PASSWORD)
    sheet.get_by_label("New Password").fill("a-new-beta-password")
    sheet.get_by_role("button", name="Save").click()
    expect(live(page)).to_have_text("Password changed")
    expect(page.get_by_role("button", name=re.compile("^Password"))).to_be_focused()
    page.get_by_role("button", name="New API Key").click()
    sheet.get_by_label("Password").fill("a-new-beta-password")
    sheet.get_by_role("button", name="Create").click()
    sheet.get_by_role("button", name="Done").click()
    expect(page.get_by_role("button", name="New API Key")).to_be_focused()
    page.get_by_role("button", name="Delete API Key").click()
    page.get_by_role("alertdialog").get_by_role("button", name="Delete").click()
    expect(live(page)).to_have_text("API key deleted")
    expect(page.get_by_role("heading", name="Settings")).to_be_focused()  # its row is gone


def test_the_fields_of_each_section_are_named_by_it(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings")
    for name in ("Sonarr URL", "Sonarr API Key", "Sonarr Downloads Folder", "Unshackle URL", "Unshackle API Key",
                 "Unshackle Downloads Folder", "DownStream Downloads Folder"):
        expect(page.get_by_label(name, exact=True)).to_have_count(1)
    assert_accessible(page)


def test_restoring_another_file_starts_afresh(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings")
    text = page.request.post(f"{server.url}/api/backup", headers=HEADERS, data={"password": PASSWORD}).json()["text"]
    (tmp_path / "sealed.yaml.enc").write_text(offsite.encrypt(text, "a-beta-passphrase"))
    (tmp_path / "plain.yaml").write_text(text)
    page.get_by_role("button", name="Restore From Backup").click()
    sheet = page.get_by_role("dialog")
    page.wait_for_function("document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)")  # opened
    groups = sheet.locator(".group")
    first, second = groups.nth(0).bounding_box(), groups.nth(1).bounding_box()
    assert round(second["y"] - (first["y"] + first["height"])) == 16  # two cards, apart as the design has them
    page.evaluate("() => { File.prototype.text = () => Promise.reject(new DOMException('gone', 'NotReadableError')); }")  # moved meanwhile
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Choose File").click()
    chooser.value.set_files(tmp_path / "plain.yaml")
    expect(sheet.get_by_text("This file can’t be read")).to_be_visible()
    expect(sheet.get_by_role("button", name="Restore")).to_have_attribute("aria-disabled", "true")
    page.evaluate("delete File.prototype.text")  # Blob's own again
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Choose File").click()
    chooser.value.set_files(tmp_path / "sealed.yaml.enc")
    sheet.get_by_label("Password").fill(PASSWORD)
    sheet.get_by_role("button", name="Restore").click()
    expect(sheet.get_by_text("This backup is encrypted: type its passphrase")).to_be_visible()
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Choose File").click()
    chooser.value.set_files(tmp_path / "plain.yaml")
    expect(sheet.get_by_text("This backup is encrypted: type its passphrase")).to_have_count(0)
    expect(sheet.get_by_label("Passphrase")).to_have_count(0)
    sheet.get_by_role("button", name="Restore").click()
    expect(sheet).to_be_hidden()
    expect(live(page)).to_have_text("Backup restored")

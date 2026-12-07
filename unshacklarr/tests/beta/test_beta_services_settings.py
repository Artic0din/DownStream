"""Services and Settings (#453): the states and refusals the core paths leave out, as a person sees them.

A refusal shows in the server's own words, so each test asks the server for them and looks for them on the page.
"""

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import Page, expect

from beta_harness import (
    API_KEY,
    HEADERS,
    PASSWORD,
    SIGN_IN_PROMPT,
    SONARR_URL,
    UNSHACKLE_URL,
    FakeUnshackle,
    assert_accessible,
    configured,
    on_screen,
    save_config,
    wait_until,
)
from unshacklarr import offsite

MELBOURNE = ZoneInfo("Australia/Melbourne")
PAIRING = "Approve this device\nOpen: https://www.stan.com.au/activate\nCode: 7KQ2-X9"
FOLDERS = {
    "Cookies Folder": "/srv/cookies",
    "Cache Folder": "/srv/cache",
    "Config Folder": "/srv/unshackle",
}


def visit(downstream, tmp_path, page: Page, path: str, config: dict | None = None):
    server = downstream(config or configured(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/{path}")
    return server


def said(page: Page, path: str, body: dict) -> str:
    """What the server answers a refused request, word for word."""
    answer = page.request.post(
        page.url.split("#")[0].rstrip("/") + path, headers=HEADERS, data=body
    )
    assert not answer.ok, answer.status
    return answer.text()


def test_services_without_a_managed_series_say_so(downstream, tmp_path, page: Page):
    visit(
        downstream, tmp_path, page, "services", {**configured(tmp_path), "series": {}}
    )
    expect(page.get_by_role("heading", name="No Services in Use")).to_be_visible()
    expect(page.get_by_role("link", name="Go to Series")).to_be_visible()
    assert_accessible(page)


def test_unshackle_out_of_reach_is_the_screen(downstream, tmp_path, page: Page):
    error = "unshackle serve is unreachable at http://unshackle.test:8786: Connection refused"
    page.route(
        re.compile(r"/api/status\?auth=1$"),
        lambda route: route.fulfill(json={"unshackle": {"ok": False, "error": error}}),
    )
    visit(downstream, tmp_path, page, "services")
    expect(page.get_by_role("heading", name="Can’t Reach Unshackle")).to_be_visible()
    expect(on_screen(page, error)).to_be_visible()
    expect(page.get_by_role("button", name="Try Again")).to_be_visible()


def test_a_refused_cookie_file_keeps_the_sheet_open_with_the_reason(
    downstream, tmp_path, page: Page
):
    pasted = "NetflixId=v%3D3%26ct%3DBgjHlOvc"
    visit(downstream, tmp_path, page, "services")
    page.get_by_role("region", name="Apple TV+").get_by_role(
        "button", name="Add Cookies"
    ).click()
    page.get_by_role("dialog").get_by_label("Cookies").fill(pasted)
    page.get_by_role("dialog").get_by_role("button", name="Save").click()
    expect(
        on_screen(
            page.get_by_role("dialog"),
            said(
                page, "/api/cookies", {"service": "ATVP", "profile": "", "text": pasted}
            ),
        )
    ).to_be_visible()
    assert not list((tmp_path / "cookies").glob("*.txt"))


@pytest.mark.parametrize("days", [0, 2])
def test_a_refused_proxy_shows_in_melbourne_time(
    downstream, tmp_path, page: Page, days
):
    """The browser here is in Paris (TZ=Europe/Paris): 07:00 in Melbourne is the evening before there. Today it shows
    as a time, before today as a day, each as Melbourne has it."""
    now = datetime.now(MELBOURNE)
    here = (now - timedelta(days=days)).replace(
        hour=7, minute=0, second=0, microsecond=0
    )
    server = downstream(configured(tmp_path))
    server.web.UNSHACKLE.proxy_refused = here.astimezone(timezone.utc).isoformat()
    server.log_in(page)
    page.goto(f"{server.url}/#/services")
    shown = (
        "07:00"
        if not days
        else f"{here.day} {here:%b}"
        + (f" {here.year}" if here.year != now.year else "")
    )
    expect(page.locator(".proxies .s")).to_have_text(shown)


def waiting_on(page: Page, message: str) -> None:
    """/api/busy as it is while unshackle serve waits on a device approval: a service and no run. Answered here, not
    fetched: a poll after the test's server stopped would fail inside Playwright's route."""
    setups = [
        {
            "service": "ATVP",
            "backend": "",
            "state": "authenticating",
            "approval": {"message": message},
        }
    ]
    page.route(
        re.compile(r"/api/busy$"),
        lambda route: route.fulfill(
            json={
                "authentication_setups": setups,
                "approvals": [{"service": "ATVP", "message": message}],
            }
        ),
    )


def test_a_sign_in_waiting_on_a_device_shows_its_link_and_code(
    downstream, tmp_path, page: Page
):
    waiting_on(page, PAIRING)
    server = visit(downstream, tmp_path, page, "services")
    apple = page.get_by_role("region", name="Apple TV+")
    expect(apple.get_by_text("Sign-in waiting for you")).to_be_visible()
    apple.get_by_role("button", name="Sign In").click()
    sheet = page.get_by_role("dialog")
    expect(
        sheet.get_by_role("link", name="www.stan.com.au/activate")
    ).to_have_attribute("href", "https://www.stan.com.au/activate")
    expect(on_screen(sheet, "7KQ2-X9", exact=True)).to_be_visible()
    expect(on_screen(sheet, "7KQ2-X9", exact=True)).to_have_css(
        "font-variant-numeric", "tabular-nums"
    )  # digits in columns
    expect(on_screen(sheet, "Waiting for approval")).to_be_visible()
    page.wait_for_function(
        "document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"
    )  # faded in
    assert_accessible(page)
    sheet.get_by_role("button", name="Cancel").click()
    wait_until(lambda: not server.unshackle.sessions, 15)  # cancelled on the server too


def test_a_refused_connection_test_says_why_in_its_row(
    downstream, tmp_path, page: Page
):
    visit(downstream, tmp_path, page, "settings")
    sonarr = page.get_by_role("region", name="Sonarr")
    sonarr.get_by_label("API Key").fill("a-wrong-key")
    sonarr.get_by_role("button", name="Test Sonarr").click()
    expect(
        sonarr.get_by_text(
            said(
                page,
                "/api/sonarr/test",
                {"sonarr_url": SONARR_URL, "sonarr_api_key": "a-wrong-key"},
            )
        )
    ).to_be_visible()
    expect(sonarr.get_by_text("Connected")).to_have_count(0)


def test_a_refused_save_keeps_the_edits_and_says_why(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings")
    sonarr = page.get_by_role("region", name="Sonarr")
    sonarr.get_by_label("URL").fill(
        "http://sonarr.elsewhere.test:8989"
    )  # its key belongs to the old address
    page.get_by_role("button", name="Save").click()
    refusal = on_screen(
        page, "A new Sonarr URL needs its API key too"
    )  # not the screen reader's copy
    expect(refusal).to_be_visible()
    assert server.config()["settings"]["sonarr_url"] == SONARR_URL
    expect(sonarr.get_by_label("URL")).to_have_value(
        "http://sonarr.elsewhere.test:8989"
    )
    sonarr.get_by_label("API Key").fill(
        "the-new-sonarr-key"
    )  # an edit takes the refusal back
    expect(refusal).to_be_hidden()
    page.get_by_role("button", name="Save").click()
    wait_until(
        lambda: (
            server.config()["settings"]["sonarr_url"]
            == "http://sonarr.elsewhere.test:8989"
        )
    )
    expect(sonarr.get_by_label("API Key")).to_have_value(
        ""
    )  # sent once, then masked, never shown


def test_every_folder_saves_and_each_mode_shows_its_own_fields(
    downstream, tmp_path, page: Page
):
    server = visit(downstream, tmp_path, page, "settings")
    unshackle = page.get_by_role("region", name="Unshackle")
    for label, folder in FOLDERS.items():
        unshackle.get_by_label(label).fill(folder)
    unshackle.get_by_label("Downloads Folder").fill("/srv/unshackle-downloads")
    page.get_by_role("region", name="DownStream").get_by_label("Downloads Folder").fill(
        "/srv/downloads"
    )
    expect(unshackle.get_by_label("Command")).to_be_hidden()
    unshackle.get_by_text("Local", exact=True).click()
    expect(unshackle.get_by_label("Command")).to_be_visible()
    expect(unshackle.get_by_label("URL")).to_be_hidden()
    unshackle.get_by_text("Remote", exact=True).click()
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"]["downloads"] == "/srv/downloads")
    settings = server.config()["settings"]
    assert {
        k: settings[k]
        for k in (
            "cookies_dir",
            "cache_dir",
            "unshackle_config_dir",
            "unshackle_downloads",
        )
    } == {
        "cookies_dir": "/srv/cookies",
        "cache_dir": "/srv/cache",
        "unshackle_config_dir": "/srv/unshackle",
        "unshackle_downloads": "/srv/unshackle-downloads",
    }


def test_an_encrypted_backup_asks_for_its_passphrase(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings")
    backup = page.request.post(
        f"{server.url}/api/backup", headers=HEADERS, data={"password": PASSWORD}
    ).json()
    sealed = tmp_path / "downstream.yaml.enc"
    sealed.write_text(offsite.encrypt(backup["text"], "a-beta-passphrase"))
    page.get_by_role("button", name="Restore From Backup").click()
    sheet = page.get_by_role("dialog")
    expect(sheet.get_by_role("button", name="Restore")).to_have_attribute(
        "aria-disabled", "true"
    )  # no file yet
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Choose File").click()
    chooser.value.set_files(sealed)
    expect(on_screen(sheet, "downstream.yaml.enc")).to_be_visible()
    sheet.get_by_label("Password").fill(PASSWORD)
    sheet.get_by_role("button", name="Restore").click()
    expect(
        on_screen(sheet, "This backup is encrypted: type its passphrase")
    ).to_be_visible()
    sheet.get_by_label("Passphrase").fill("a-beta-passphrase")
    sheet.get_by_role("button", name="Restore").click()
    expect(sheet).to_be_hidden()


def test_an_approval_in_unshackles_own_words_shows_every_line(
    downstream, tmp_path, page: Page
):
    """The current core words an approval itself, over lines of its own, with no Open: or Code: line."""
    waiting_on(
        page, "Sign in to Stan on your TV\nGo to stan.com.au/activate and enter 7KQ2-X9"
    )
    server = visit(downstream, tmp_path, page, "services")
    page.get_by_role("region", name="Apple TV+").get_by_role(
        "button", name="Sign In"
    ).click()
    sheet = page.get_by_role("dialog")
    expect(on_screen(sheet, "Sign in to Stan on your TV")).to_be_visible()
    expect(
        on_screen(sheet, "Go to stan.com.au/activate and enter 7KQ2-X9")
    ).to_be_visible()
    expect(sheet.get_by_role("button", name="Copy Code")).to_have_count(0)
    sheet.get_by_role("button", name="Cancel").click()
    wait_until(lambda: not server.unshackle.sessions, 15)


def live(page: Page):
    """What the screen reader was last told."""
    return page.locator("#live")


def test_a_save_keeps_what_another_tab_saved_meanwhile(
    downstream, tmp_path, page: Page
):
    server = visit(downstream, tmp_path, page, "settings")
    unshackle = page.get_by_role("region", name="Unshackle")
    expect(unshackle.get_by_label("Cache Folder")).to_have_value("")
    settings = page.request.get(f"{server.url}/api/state").json()["config"]["settings"]
    assert save_config(
        page, server.url, {"settings": {**settings, "cache_dir": "/srv/elsewhere"}}
    ).ok  # another tab
    page.get_by_role("region", name="Sonarr").get_by_label("Downloads Folder").fill(
        "/downloads-1"
    )
    page.get_by_role("button", name="Save").click()
    expect(unshackle.get_by_label("Cache Folder")).to_have_value(
        "/srv/elsewhere"
    )  # drawn from what the save answered
    unshackle.get_by_label("Cookies Folder").fill("/srv/cookies-2")
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"]["cookies_dir"] == "/srv/cookies-2")
    assert server.config()["settings"]["cache_dir"] == "/srv/elsewhere"


def test_an_edit_made_while_saving_is_still_to_save(downstream, tmp_path, page: Page):
    held = []
    page.route(
        re.compile(r"/api/config$"),
        lambda route: (
            held.append(route) if route.request.method == "PUT" else route.fallback()
        ),
    )
    server = visit(downstream, tmp_path, page, "settings")
    unshackle = page.get_by_role("region", name="Unshackle")
    unshackle.get_by_label("Cookies Folder").fill("/srv/cookies-1")
    save = page.get_by_role("button", name="Save")
    save.click()
    while not held:
        page.wait_for_timeout(20)
    unshackle.get_by_label("Cache Folder").fill(
        "/srv/cache-1"
    )  # while the save is on its way
    page.unroute(re.compile(r"/api/config$"))
    held[0].continue_()
    wait_until(lambda: server.config()["settings"]["cookies_dir"] == "/srv/cookies-1")
    expect(unshackle.get_by_label("Cache Folder")).to_have_value("/srv/cache-1")
    expect(save).to_be_enabled()
    save.click()
    wait_until(lambda: server.config()["settings"].get("cache_dir") == "/srv/cache-1")
    expect(save).to_be_disabled()


def test_settings_open_while_sonarr_is_down(downstream, tmp_path, page: Page):
    page.route(
        re.compile(r"/api/state$"),
        lambda route: route.fulfill(
            status=502, content_type="text/plain", body="Sonarr is unreachable"
        ),
    )
    visit(downstream, tmp_path, page, "settings")
    expect(page.get_by_role("region", name="Sonarr").get_by_label("URL")).to_have_value(
        SONARR_URL
    )
    expect(page.get_by_role("button", name="Restore From Backup")).to_be_visible()


def test_a_version_unshackle_does_not_give_still_draws_settings(
    downstream, tmp_path, page: Page
):
    page.route(
        re.compile(r"/api/status$"),
        lambda route: route.fulfill(
            json={
                "sonarr": {"ok": True, "version": "5.0.0.2997"},
                "unshackle": {"ok": True, "version": None, "services": 2},
            }
        ),
    )
    visit(downstream, tmp_path, page, "settings")
    expect(
        page.get_by_role("region", name="Unshackle").get_by_text(
            "Connected · 2 services"
        )
    ).to_be_visible()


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
    expect(unshackle.get_by_text("Connected")).to_have_count(
        0
    )  # the mode was tested too
    unshackle.get_by_label("Command").fill("/opt/unshackle/bin/unshackle")
    with page.expect_request(re.compile(r"/api/unshackle/test$")) as asked:
        unshackle.get_by_role("button", name="Test Unshackle").click()
    tested = asked.value.post_data_json
    assert (tested["unshackle_mode"], tested["unshackle_command"]) == (
        "local",
        "/opt/unshackle/bin/unshackle",
    )
    expect(unshackle.get_by_text("Connected · 2 services")).to_be_visible()


def test_a_test_answered_after_settings_was_left_stays_quiet(
    downstream, tmp_path, page: Page
):
    held = []
    page.route(re.compile(r"/api/sonarr/test$"), lambda route: held.append(route))
    visit(downstream, tmp_path, page, "settings")
    page.get_by_role("region", name="Sonarr").get_by_role(
        "button", name="Test Sonarr"
    ).click()
    page.get_by_role("navigation").get_by_role(
        "link", name=re.compile(r"^Services\b")
    ).click()
    expect(page.get_by_role("region", name="Apple TV+")).to_be_visible()
    held[0].fulfill(status=502, content_type="text/plain", body="Sonarr is restarting")
    page.wait_for_timeout(300)
    expect(live(page)).not_to_have_text("Sonarr is restarting")


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {
            "status": 502,
            "content_type": "text/plain",
            "body": "DownStream is restarting",
        },
    ],
)
def test_a_save_answered_after_settings_was_left_stays_quiet(
    downstream, tmp_path, page: Page, answer
):
    held = []
    page.route(
        re.compile(r"/api/config$"),
        lambda route: (
            held.append(route) if route.request.method == "PUT" else route.fallback()
        ),
    )
    visit(downstream, tmp_path, page, "settings")
    page.get_by_role("region", name="Unshackle").get_by_label("Cache Folder").fill(
        "/srv/cache-1"
    )
    page.get_by_role("button", name="Save").click()
    while not held:
        page.wait_for_timeout(20)
    page.get_by_role("navigation").get_by_role(
        "link", name=re.compile(r"^Services\b")
    ).click()
    expect(page.get_by_role("region", name="Apple TV+")).to_be_visible()
    if answer:
        held[0].fulfill(**answer)
    else:
        held[0].continue_()
    page.wait_for_timeout(300)
    expect(live(page)).to_have_text("")


def test_the_heading_keeps_focus_once_its_screen_has_loaded(
    downstream, tmp_path, page: Page
):
    visit(downstream, tmp_path, page, "settings")
    expect(page.get_by_role("region", name="Sonarr")).to_be_visible()
    for link, loaded in (("Services", "Apple TV+"), ("Settings", "Sonarr")):
        page.get_by_role("navigation").get_by_role(
            "link", name=re.compile(rf"^{link}\b")
        ).click()
        expect(page.get_by_role("region", name=loaded)).to_be_visible()
        expect(page.get_by_role("heading", name=link, exact=True)).to_be_focused()


def test_saving_in_local_mode_sends_only_its_own_fields(
    downstream, tmp_path, page: Page
):
    server = visit(downstream, tmp_path, page, "settings")
    unshackle = page.get_by_role("region", name="Unshackle")
    unshackle.get_by_label("URL").fill(
        "http://unshackle.elsewhere.test:8786"
    )  # needs its key, but Local leaves it
    unshackle.get_by_text("Local", exact=True).click()
    unshackle.get_by_label("Command").fill("/opt/unshackle/bin/unshackle")
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"].get("unshackle_mode") == "local")
    settings = server.config()["settings"]
    assert (settings["unshackle_command"], settings["unshackle_url"]) == (
        "/opt/unshackle/bin/unshackle",
        UNSHACKLE_URL,
    )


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
    for row, action, fields in (
        ("^Password", "Save", ("Current Password", "New Password")),
        ("^New API Key", "Create", ("Password",)),
        ("^Download Backup", "Download", ("Password",)),
    ):
        page.get_by_role("button", name=re.compile(row)).click()
        for name in fields:
            expect(sheet.get_by_role("button", name=action)).to_have_attribute(
                "aria-disabled", "true"
            )  # each try counts toward the lockout
            sheet.get_by_label(name).fill("x")
        expect(sheet.get_by_role("button", name=action)).not_to_have_attribute(
            "aria-disabled", "true"
        )
        sheet.get_by_role("button", name="Cancel").click()
        expect(sheet).to_be_hidden()


def test_a_changed_account_shows_before_the_session_is_read_again(
    downstream, tmp_path, page: Page
):
    server = visit(downstream, tmp_path, page, "settings")
    expect(page.get_by_role("region", name="Account")).to_be_visible()
    page.route(
        re.compile(r"/api/session$"),
        lambda route: route.fulfill(
            status=503, content_type="text/plain", body="DownStream is restarting"
        ),
    )
    page.get_by_role("button", name="New API Key").click()
    sheet = page.get_by_role("dialog")
    sheet.get_by_label("Password").fill(PASSWORD)
    sheet.get_by_role("button", name="Create").click()
    expect(sheet.get_by_role("textbox")).to_have_value(
        API_KEY
    )  # the key, shown once, whatever follows
    sheet.get_by_role("button", name="Done").click()
    expect(page.get_by_role("main").get_by_role("alert")).to_have_text(
        "DownStream is restarting"
    )
    page.get_by_role("button", name=re.compile("^Password")).click()
    sheet.get_by_label("Current Password").fill(PASSWORD)
    sheet.get_by_label("New Password").fill("a-new-beta-password")
    sheet.get_by_role("button", name="Save").click()
    expect(sheet).to_be_hidden()  # changed: the sheet's work is done
    assert server.web.password_ok(
        "a-new-beta-password", server.config()["auth"]["password"]
    )
    page.unroute(re.compile(r"/api/session$"))
    page.get_by_role("button", name="New API Key").click()
    sheet.get_by_label("Password").fill("a-new-beta-password")
    sheet.get_by_role("button", name="Create").click()
    sheet.get_by_role("button", name="Done").click()
    expect(page.get_by_role("main").get_by_role("alert")).to_have_text(
        ""
    )  # read again: what went wrong before is over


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
    expect(
        page.get_by_role("heading", name="Settings")
    ).to_be_focused()  # its row is gone


def test_signing_out_other_devices_keeps_this_one(
    downstream, tmp_path, page: Page, browser
):
    server = visit(downstream, tmp_path, page, "settings")
    other = browser.new_context()
    elsewhere = other.new_page()
    server.log_in(elsewhere)
    signed_in = lambda where: where.request.get(
        f"{server.url}/api/session", headers=HEADERS
    ).json()["logged_in"]
    page.get_by_role("button", name="Sign Out Other Devices").click()
    confirm = page.get_by_role("alertdialog")
    expect(confirm).to_contain_text(
        "Every other browser signed in to DownStream has to sign in again."
    )
    confirm.get_by_role("button", name="Cancel").click()
    assert signed_in(elsewhere)  # cancelled: nobody signed out
    page.get_by_role("button", name="Sign Out Other Devices").click()
    confirm.get_by_role("button", name="Sign Out").click()
    expect(live(page)).to_have_text("Other devices signed out")
    assert not signed_in(elsewhere)
    assert signed_in(page)  # this one stays signed in
    other.close()


def test_the_fields_of_each_section_are_named_by_it(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings")
    for name in (
        "Sonarr URL",
        "Sonarr API Key",
        "Sonarr Downloads Folder",
        "Unshackle URL",
        "Unshackle API Key",
        "Unshackle Downloads Folder",
        "DownStream Downloads Folder",
    ):
        expect(page.get_by_label(name, exact=True)).to_have_count(1)
    assert_accessible(page)


def test_restoring_another_file_starts_afresh(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings")
    text = page.request.post(
        f"{server.url}/api/backup", headers=HEADERS, data={"password": PASSWORD}
    ).json()["text"]
    (tmp_path / "sealed.yaml.enc").write_text(
        offsite.encrypt(text, "a-beta-passphrase")
    )
    (tmp_path / "plain.yaml").write_text(text)
    page.get_by_role("button", name="Restore From Backup").click()
    sheet = page.get_by_role("dialog")
    page.wait_for_function(
        "document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"
    )  # opened
    groups = sheet.locator(".group")
    first, second = groups.nth(0).bounding_box(), groups.nth(1).bounding_box()
    assert (
        round(second["y"] - (first["y"] + first["height"])) == 16
    )  # two cards, apart as the design has them
    page.evaluate(
        "() => { File.prototype.text = () => Promise.reject(new DOMException('gone', 'NotReadableError')); }"
    )  # moved meanwhile
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Choose File").click()
    chooser.value.set_files(tmp_path / "plain.yaml")
    expect(on_screen(sheet, "This file can’t be read")).to_be_visible()
    expect(sheet.get_by_role("button", name="Restore")).to_have_attribute(
        "aria-disabled", "true"
    )
    page.evaluate("delete File.prototype.text")  # Blob's own again
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Choose File").click()
    chooser.value.set_files(tmp_path / "sealed.yaml.enc")
    sheet.get_by_label("Password").fill(PASSWORD)
    sheet.get_by_role("button", name="Restore").click()
    expect(
        on_screen(sheet, "This backup is encrypted: type its passphrase")
    ).to_be_visible()
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Choose File").click()
    chooser.value.set_files(tmp_path / "plain.yaml")
    expect(
        on_screen(sheet, "This backup is encrypted: type its passphrase")
    ).to_have_count(0)
    expect(sheet.get_by_label("Passphrase")).to_have_count(0)
    sheet.get_by_role("button", name="Restore").click()
    expect(sheet).to_be_hidden()
    expect(live(page)).to_have_text("Backup restored")


def test_the_same_file_chosen_again_is_read_again(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings")
    (tmp_path / "plain.yaml").write_text(
        page.request.post(
            f"{server.url}/api/backup", headers=HEADERS, data={"password": PASSWORD}
        ).json()["text"]
    )
    page.get_by_role("button", name="Restore From Backup").click()
    sheet = page.get_by_role("dialog")
    page.evaluate(
        "() => { File.prototype.text = () => Promise.reject(new DOMException('gone', 'NotReadableError')); }"
    )  # on a drive not mounted yet
    for unreadable in (True, False):
        with page.expect_file_chooser() as chooser:
            sheet.get_by_role("button", name="Choose File").click()
        chooser.value.set_files(tmp_path / "plain.yaml")
        expect(sheet.locator("[data-file]")).to_contain_text(
            "This file can’t be read" if unreadable else " KB"
        )
        page.evaluate(
            "delete File.prototype.text"
        )  # mounted: the same file can be read now
    sheet.get_by_label("Password").fill(PASSWORD)
    expect(sheet.get_by_role("button", name="Restore")).not_to_have_attribute(
        "aria-disabled", "true"
    )


def test_a_slow_file_does_not_take_the_place_of_the_one_chosen_after_it(
    downstream, tmp_path, page: Page
):
    server = visit(downstream, tmp_path, page, "settings")
    text = page.request.post(
        f"{server.url}/api/backup", headers=HEADERS, data={"password": PASSWORD}
    ).json()["text"]
    (tmp_path / "slow.yaml").write_text("an: older backup\n")
    (tmp_path / "plain.yaml").write_text(text)
    page.get_by_role("button", name="Restore From Backup").click()
    sheet = page.get_by_role("dialog")
    page.evaluate("""() => { const read = File.prototype.text; window.slow = [];  // slow.yaml is on a drive that stalls
      File.prototype.text = function () { return this.name === 'slow.yaml' ? new Promise(go => window.slow.push(go)).then(() => read.call(this)) : read.call(this); }; }""")
    for name in ("slow.yaml", "plain.yaml"):
        with page.expect_file_chooser() as chooser:
            sheet.get_by_role("button", name="Choose File").click()
        chooser.value.set_files(tmp_path / name)
    expect(on_screen(sheet, "plain.yaml")).to_be_visible()
    page.evaluate("window.slow.forEach(go => go())")  # the stalled read ends last
    page.wait_for_timeout(200)
    expect(on_screen(sheet, "plain.yaml")).to_be_visible()
    sheet.get_by_label("Password").fill(PASSWORD)
    with page.expect_request(re.compile(r"/api/restore$")) as sent:
        sheet.get_by_role("button", name="Restore").click()
    assert (
        sent.value.post_data_json["text"] == text
    )  # the file the sheet names is the one restored


def with_fallback(tmp_path) -> dict:
    """Harbor Lights on Apple TV+, falling back to Disney+, which no series has as its own."""
    config = configured(tmp_path)
    config["series"][900001]["fallback"] = {
        "service": "DSNP",
        "title": "https://www.disneyplus.com/series/harbor-lights",
    }
    return config


def test_a_service_used_only_as_a_fallback_has_its_card(
    downstream, tmp_path, page: Page
):
    visit(downstream, tmp_path, page, "services", with_fallback(tmp_path))
    expect(
        page.get_by_role("region", name="Disney+").get_by_role("button", name="Sign In")
    ).to_be_visible()


def test_services_show_while_the_cookies_folder_is_unseen(
    downstream, tmp_path, page: Page
):
    """Straight after a remote set-up: no cookies folder yet, and the rest of the screen still works."""
    config = configured(tmp_path)
    del config["settings"]["cookies_dir"], config["settings"]["unshackle_config_dir"]
    server = visit(downstream, tmp_path, page, "services", config)
    apple = page.get_by_role("region", name="Apple TV+")
    expect(apple.get_by_role("button", name="Sign In")).to_be_visible()
    expect(page.get_by_role("button", name="Check All")).not_to_have_attribute(
        "aria-disabled", "true"
    )
    apple.get_by_role("button", name="Add Cookies").click()
    unseen = page.request.get(f"{server.url}/api/cookies").json()["error"]
    expect(on_screen(page.get_by_role("dialog"), unseen)).to_be_visible()


def test_a_cookie_file_that_cannot_be_read_is_shown_as_such(
    downstream, tmp_path, page: Page
):
    unreadable = {
        "profile": "",
        "count": 0,
        "updated": None,
        "expires": None,
        "session": 0,
        "expired": False,
        "unreadable": True,
    }
    page.route(
        re.compile(r"/api/cookies$"),
        lambda route: route.fulfill(
            json={
                "folder": str(tmp_path / "cookies"),
                "files": {"ATVP": [unreadable]},
                "used": ["ATVP"],
                "wants": ["ATVP"],
                "unwritable": [],
            }
        ),
    )
    visit(downstream, tmp_path, page, "services")
    apple = page.get_by_role("region", name="Apple TV+")
    expect(apple.locator(".ck .s.bad")).to_have_text("Unreadable")


def test_check_all_holds_from_the_press_and_shows_what_it_found(
    downstream, tmp_path, page: Page
):
    server = visit(downstream, tmp_path, page, "services")
    started = []
    page.on(
        "request",
        lambda r: (
            started.append(r)
            if r.method == "POST" and r.url.endswith("/api/service-checks")
            else None
        ),
    )
    check = page.get_by_role("button", name="Check All")
    check.dblclick()
    server.web.UNSHACKLE.proxy_refused = datetime.now(
        timezone.utc
    ).isoformat()  # found by the check
    expect(
        page.get_by_role("region", name="Apple TV+").get_by_text("Passed")
    ).to_be_visible(timeout=10_000)
    expect(on_screen(page, "Unshackle Refused Its Proxies")).to_be_visible()
    assert len(started) == 1
    expect(page.get_by_role("main").get_by_role("alert")).to_have_text("")


def test_a_failed_poll_keeps_the_check_running(downstream, tmp_path, page: Page):
    gets = []

    def checks(route):
        if route.request.method == "POST":
            return route.fulfill(json={"running": True, "services": {}})
        gets.append(route)
        if len(gets) == 2:
            return route.fulfill(
                status=503, content_type="text/plain", body="DownStream is restarting"
            )
        route.fulfill(json={"running": len(gets) == 3, "services": {}})

    page.route(re.compile(r"/api/service-checks$"), checks)
    visit(downstream, tmp_path, page, "services")
    page.get_by_role("button", name="Check All").click()
    for _ in range(80):  # the failed poll, then the one after it
        if len(gets) >= 3:
            break
        page.wait_for_timeout(100)
    expect(page.get_by_role("button", name="Checking")).to_have_attribute(
        "aria-busy", "true"
    )
    expect(page.get_by_role("button", name="Check All")).not_to_have_attribute(
        "aria-disabled", "true", timeout=5_000
    )  # ended


def answered_with(server, authentication: dict) -> None:
    """The fake Unshackle's sign-in, its answer leading to this state of its session."""

    def session(method, rest, body):
        if method == "POST":
            server.unshackle.answers.append(body.get("response"))
            server.unshackle.sessions[rest.split("/")[0]] = authentication
        return FakeUnshackle.session(
            server.unshackle, "GET" if method == "POST" else method, rest, body
        )

    server.unshackle.session = session


def test_a_sign_in_that_fails_says_why(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "services")
    answered_with(
        server,
        {
            "authentication": {
                "state": "error",
                "failure": "authentication_rejected",
                "method": "credentials",
            }
        },
    )
    apple = page.get_by_role("region", name="Apple TV+")
    apple.get_by_role("button", name="Sign In").click()
    sheet = page.get_by_role("dialog")
    sheet.get_by_label(SIGN_IN_PROMPT).fill("000000")
    sheet.get_by_role("button", name="Send").click()
    expect(sheet.get_by_role("alert")).to_have_text(
        "Authentication rejected", timeout=5_000
    )  # the server's reason
    sheet.get_by_role("button", name="Done").click()
    expect(sheet).to_be_hidden()
    expect(apple.get_by_role("button", name="Sign In")).to_be_focused()


def test_a_sign_in_that_fails_says_why_on_a_poll_that_crossed_the_answer(
    downstream, tmp_path, page: Page
):
    held = []
    page.route(
        re.compile(r"/api/busy$"),
        lambda route: held.append(route) if held == [None] else route.continue_(),
    )
    server = visit(downstream, tmp_path, page, "services")
    answered_with(
        server,
        {
            "authentication": {
                "state": "error",
                "failure": "authentication_rejected",
                "method": "credentials",
            }
        },
    )
    page.get_by_role("region", name="Apple TV+").get_by_role(
        "button", name="Sign In"
    ).click()
    sheet = page.get_by_role("dialog")
    sheet.get_by_label(SIGN_IN_PROMPT).fill("000000")
    held.append(None)  # the next poll is asked before the answer and answered after it
    for _ in range(50):
        if len(held) == 2:
            break
        page.wait_for_timeout(100)
    with page.expect_response(re.compile(r"/authentication/ATVP/input$")):
        sheet.get_by_role("button", name="Send").click()
    held.pop().continue_()
    held.clear()
    expect(sheet.get_by_role("alert")).to_have_text(
        "Authentication rejected", timeout=5_000
    )  # the server says it once


def test_a_sign_in_that_goes_on_after_an_answer_can_still_be_cancelled(
    downstream, tmp_path, page: Page
):
    server = visit(downstream, tmp_path, page, "services")
    answered_with(
        server, {"authentication": {"state": "authenticating", "method": "credentials"}}
    )  # accepted: now it signs in
    apple = page.get_by_role("region", name="Apple TV+")
    apple.get_by_role("button", name="Sign In").click()
    sheet = page.get_by_role("dialog")
    sheet.get_by_label(SIGN_IN_PROMPT).fill("000000")
    sheet.get_by_role("button", name="Send").click()
    expect(on_screen(sheet, "Signing in")).to_be_visible(timeout=5_000)
    expect(sheet.get_by_label(SIGN_IN_PROMPT)).to_have_count(0)
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    wait_until(
        lambda: not server.unshackle.sessions, 15
    )  # Esc ended it on the server too
    expect(apple.get_by_role("button", name="Sign In")).to_be_focused()


def test_the_same_question_again_can_be_answered_again_or_cancelled(
    downstream, tmp_path, page: Page
):
    server = visit(downstream, tmp_path, page, "services")
    answered_with(
        server,
        {
            "prompt": SIGN_IN_PROMPT,
            "authentication": {"state": "waiting", "method": "credentials"},
        },
    )  # a wrong code
    apple = page.get_by_role("region", name="Apple TV+")
    apple.get_by_role("button", name="Sign In").click()
    sheet = page.get_by_role("dialog")
    sheet.get_by_label(SIGN_IN_PROMPT).fill("000000")
    sheet.get_by_role("button", name="Send").click()
    wait_until(lambda: server.unshackle.answers == ["000000"])
    expect(sheet.get_by_label(SIGN_IN_PROMPT)).to_have_value(
        "", timeout=5_000
    )  # asked again
    expect(sheet.get_by_role("button", name="Send")).not_to_have_attribute(
        "aria-busy", "true"
    )
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    wait_until(
        lambda: not server.unshackle.sessions, 15
    )  # Esc ended it on the server too
    expect(apple.get_by_role("button", name="Sign In")).to_be_focused()


def test_one_sign_in_at_a_time(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "services", with_fallback(tmp_path))
    disney = page.get_by_role("region", name="Disney+").get_by_role(
        "button", name="Sign In"
    )
    expect(disney).not_to_have_attribute("aria-disabled", "true")
    page.get_by_role("region", name="Apple TV+").get_by_role(
        "button", name="Sign In"
    ).click()
    expect(disney).to_have_attribute("aria-disabled", "true")
    page.get_by_role("dialog").get_by_role("button", name="Cancel").click()
    wait_until(lambda: not server.unshackle.sessions, 15)
    expect(disney).not_to_have_attribute("aria-disabled", "true")


def test_an_ended_sign_in_is_not_waiting(downstream, tmp_path, page: Page):
    page.route(
        re.compile(r"/api/busy$"),
        lambda route: route.fulfill(
            json={
                "authentication_setups": [
                    {"service": "ATVP", "backend": "", "state": "authenticated"}
                ],
                "approvals": [],
            }
        ),
    )
    visit(downstream, tmp_path, page, "services")
    expect(
        page.get_by_role("region", name="Apple TV+").get_by_role(
            "button", name="Sign In"
        )
    ).to_be_visible()
    expect(on_screen(page, "Sign-in waiting for you")).to_have_count(0)


def test_a_redraw_keeps_focus_on_the_screen_and_leaves_it_elsewhere(
    downstream, tmp_path, page: Page
):
    running = []
    page.route(
        re.compile(r"/api/service-checks$"),
        lambda route: route.fulfill(
            json={
                "running": route.request.method == "POST" or bool(running),
                "services": {},
            }
        ),
    )
    visit(downstream, tmp_path, page, "services")
    add = page.get_by_role("region", name="Apple TV+").get_by_role(
        "button", name="Add Cookies"
    )
    series = (
        page.get_by_role("navigation")
        .get_by_role("link", name=re.compile(r"^Series\b"))
        .first
    )
    expect(add).to_be_visible()  # loaded, with no check running
    # a button the redraw takes away leaves focus on the heading; a link outside the screen keeps it
    for focused, kept in (
        (add, page.get_by_role("heading", name="Services")),
        (series, series),
    ):
        running.append(True)
        with page.expect_request(
            lambda r: r.method == "GET" and r.url.endswith("/api/service-checks")
        ):  # the first poll
            page.get_by_role("button", name="Check All").click()
        focused.focus()
        running.clear()
        expect(page.locator("[data-checkall]")).to_have_text(
            "Check All", timeout=5_000
        )  # drawn again
        expect(kept).to_be_focused()


def test_leaving_the_screen_ends_its_sign_in_and_loads_nothing_more(
    downstream, tmp_path, page: Page
):
    server = visit(downstream, tmp_path, page, "services")
    errors = []
    page.on("pageerror", lambda error: errors.append(error))
    page.get_by_role("region", name="Apple TV+").get_by_role(
        "button", name="Sign In"
    ).click()
    expect(page.get_by_role("dialog").get_by_label(SIGN_IN_PROMPT)).to_be_visible()
    after = []
    page.evaluate(
        "() => { location.hash = '#/settings'; }"
    )  # Back, or an address typed: the open sheet holds the page
    heading = page.get_by_role("heading", name="Settings")
    expect(heading).to_be_visible()  # Services has been left
    page.on(
        "request",
        lambda r: (
            after.append(r.url)
            if re.search(r"/api/(cookies|service-checks|busy|status\?auth)", r.url)
            else None
        ),
    )
    expect(page.locator("form.settings")).to_be_visible()
    heading.focus()  # where a person is when the sign-in they left ends
    wait_until(lambda: not server.unshackle.sessions, 15)
    page.wait_for_timeout(1500)  # a poll's wait and more
    assert after == [] and errors == []
    expect(heading).to_be_focused()


def test_a_refused_cancel_says_why(downstream, tmp_path, page: Page):
    page.route(
        re.compile(r"/api/unshackle/authentication/ATVP$"),
        lambda route: (
            route.fulfill(
                status=502, content_type="text/plain", body="Unshackle did not answer"
            )
            if route.request.method == "DELETE"
            else route.fallback()
        ),
    )
    server = visit(downstream, tmp_path, page, "services")
    page.get_by_role("region", name="Apple TV+").get_by_role(
        "button", name="Sign In"
    ).click()
    expect(page.get_by_role("dialog").get_by_label(SIGN_IN_PROMPT)).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.get_by_role("main").get_by_role("alert")).to_have_text(
        "Unshackle did not answer"
    )
    page.unroute(re.compile(r"/api/unshackle/authentication/ATVP$"))
    page.request.delete(
        f"{server.url}/api/unshackle/authentication/ATVP", headers=HEADERS
    )


def test_what_services_did_is_heard_and_focus_returns(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "services")
    server.web.UNSHACKLE.proxy_refused = datetime.now(timezone.utc).isoformat()
    page.reload()
    apple = page.get_by_role("region", name="Apple TV+")
    apple.get_by_role("button", name="Add Cookies").click()
    page.get_by_role("dialog").get_by_label("Cookies").fill(
        ".tv.apple.com\tTRUE\t/\tTRUE\t2000000000\tsession\tbeta\n"
    )
    page.get_by_role("dialog").get_by_role("button", name="Save").click()
    expect(live(page)).to_have_text("Cookies saved")
    expect(apple.get_by_role("button", name="Add Cookies")).to_be_focused()
    apple.get_by_role("button", name=re.compile("Delete Cookies")).click()
    page.get_by_role("alertdialog").get_by_role("button", name="Delete").click()
    expect(live(page)).to_have_text("Cookies deleted")
    expect(
        page.get_by_role("heading", name="Services")
    ).to_be_focused()  # its row is gone
    apple.get_by_role("button", name="Sign In").click()
    page.get_by_role("dialog").get_by_label(SIGN_IN_PROMPT).fill("654321")
    page.get_by_role("dialog").get_by_role("button", name="Send").click()
    expect(live(page)).to_have_text("Signed in", timeout=5_000)
    expect(apple.get_by_role("button", name="Sign In")).to_be_focused()
    page.get_by_role("button", name="Allow").click()
    expect(live(page)).to_have_text("Proxies allowed")

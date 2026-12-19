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
    RADARR_KEY,
    RADARR_URL,
    SETTLED,
    SIGN_IN_PROMPT,
    SONARR_URL,
    assert_accessible,
    configured,
    on_screen,
    save_config,
    wait_until,
)
from downstream.web import offsite

MELBOURNE = ZoneInfo("Australia/Melbourne")
PAIRING = "Approve this device\nOpen: https://www.stan.com.au/activate\nCode: 7KQ2-X9"
FOLDERS = {
    "Cookies Folder": "/srv/cookies",
    "Cache Folder": "/srv/cache",
    "Config Folder": "/srv/downloader",
}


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


def test_services_without_a_managed_series_can_be_connected(downstream, tmp_path, page: Page):
    checks = []
    page.on("request", lambda r: r.method == "POST" and r.url.endswith("/api/service-checks") and checks.append(r.url))
    visit(downstream, tmp_path, page, "services", {**configured(tmp_path), "series": {}})
    available, connected = (page.get_by_role("region", name=n) for n in ("Available Services", "Connected"))
    expect(available.get_by_role("region", name="Disney+")).to_be_visible()  # a fresh install: nothing connected yet
    expect(connected).to_have_count(0)
    expect(page.get_by_role("button", name="Check All")).to_have_attribute("aria-disabled", "true")
    page.get_by_role("button", name="Check All").click(force=True)
    assert not checks
    assert_accessible(page)
    available.get_by_role("region", name="Disney+").get_by_role("button", name="Sign In").click()
    sheet = page.get_by_role("dialog")
    expect(sheet.get_by_label(SIGN_IN_PROMPT)).to_be_visible()  # no series needed to sign in
    sheet.get_by_role("button", name="Cancel").click()
    expect(page.get_by_role("dialog")).to_have_count(0)
    available.get_by_role("region", name="Apple TV+").get_by_role("button", name="Add Cookies").click()
    page.get_by_role("dialog").get_by_label("Cookies").fill(".tv.apple.com\tTRUE\t/\tTRUE\t2000000000\tsession\tbeta\n")
    page.get_by_role("dialog").get_by_role("button", name="Save").click()
    expect(page.get_by_role("dialog")).to_have_count(0)
    expect(connected.get_by_role("region", name="Apple TV+")).to_be_visible()  # its cookies saved, it moves
    expect(connected.get_by_role("region", name="Apple TV+")).to_contain_text("Connected")
    expect(connected.get_by_role("region", name="Apple TV+")).not_to_contain_text("Not Checked")
    expect(page.get_by_role("button", name="Check All")).to_have_attribute("aria-disabled", "true")
    expect(available.get_by_role("region", name="Apple TV+")).to_have_count(0)
    assert_accessible(page)


def test_backend_service_key_and_unconnected_statuses(downstream, tmp_path, page: Page):
    page.route(
        re.compile(r"/api/status\?auth=1$"),
        lambda route: route.fulfill(
            json={
                "downloader": {"ok": True},
                "authentication": {
                    "DSNP@alt": {"needs_user_action": True},
                    "ATVP": {"state": "anonymous"},
                },
                "authentication_methods": {"DSNP@alt": ["credentials"], "ATVP": []},
            }
        ),
    )
    auth_calls = []

    def start_auth(route):
        auth_calls.append((route.request.url, route.request.post_data_json))
        route.fulfill(status=400, body="No credentials", content_type="text/plain")

    page.route(re.compile(r"/api/downloader/authentication/DSNP$"), start_auth)
    visit(downstream, tmp_path, page, "services", {**configured(tmp_path), "series": {}})
    available = page.get_by_role("region", name="Available Services")
    expect(available.get_by_role("region", name="Disney+ (alt)")).to_contain_text("Needs Sign-In")
    expect(available.get_by_role("region", name="Apple TV+")).to_contain_text("No sign-in needed")
    available.get_by_role("region", name="Disney+ (alt)").get_by_role("button", name="Sign In").click()
    expect(page.get_by_role("dialog")).to_contain_text("Sign in to Disney+ on the alt worker")
    assert not auth_calls  # the server refuses a backend's sign-in: none is sent


def test_a_sign_in_asked_by_address_explains_that_backend_once(downstream, tmp_path, page: Page):
    page.route(
        re.compile(r"/api/status\?auth=1$"),
        lambda route: route.fulfill(
            json={
                "downloader": {"ok": True},
                "authentication": {"DSNP": {"state": "validated"}, "DSNP@alt": {"needs_user_action": True}},
                "authentication_methods": {"DSNP": ["credentials"], "DSNP@alt": ["credentials"]},
            }
        ),
    )
    starts = []
    page.on(
        "request", lambda r: r.method == "POST" and "/api/downloader/authentication/" in r.url and starts.append(r.url)
    )
    visit(
        downstream, tmp_path, page, "services?signin=DSNP&return=%23%2Fseries", {**configured(tmp_path), "series": {}}
    )
    # the backend that needs it, not the first key: a worker's, so said where to sign in, not started here
    expect(page.get_by_role("dialog")).to_contain_text("Sign in to Disney+ on the alt worker")
    assert not starts
    expect(page).to_have_url(re.compile(r"#/services$"))  # asked once: a reload does not ask again
    expect(page.get_by_role("navigation").get_by_role("link", name="Settings").first).to_have_attribute(
        "aria-current", "page"
    )


def test_downloader_out_of_reach_is_the_screen(downstream, tmp_path, page: Page):
    error = "downloader serve is unreachable at http://downloader.test:8786: Connection refused"
    page.route(
        re.compile(r"/api/status\?auth=1$"),
        lambda route: route.fulfill(json={"downloader": {"ok": False, "error": error}}),
    )
    visit(downstream, tmp_path, page, "services")
    expect(page.get_by_role("heading", name="Can’t Reach Downloader")).to_be_visible()
    expect(on_screen(page, error)).to_be_visible()
    expect(page.get_by_role("button", name="Try Again")).to_be_visible()


def test_a_refused_cookie_file_keeps_the_sheet_open_with_the_reason(downstream, tmp_path, page: Page):
    pasted = "NetflixId=v%3D3%26ct%3DBgjHlOvc"
    visit(downstream, tmp_path, page, "services")
    page.get_by_role("region", name="Apple TV+").get_by_role("button", name="Add Cookies").click()
    page.get_by_role("dialog").get_by_label("Cookies").fill(pasted)
    page.get_by_role("dialog").get_by_role("button", name="Save").click()
    expect(
        on_screen(
            page.get_by_role("dialog"),
            said(page, "/api/cookies", {"service": "ATVP", "profile": "", "text": pasted}),
        )
    ).to_be_visible()
    assert not list((tmp_path / "cookies").glob("*.txt"))


@pytest.mark.browser_context_args(timezone_id="Australia/Melbourne")
@pytest.mark.parametrize("days", [0, 2])
def test_a_refused_proxy_shows_in_melbourne_time(downstream, tmp_path, page: Page, days):
    """In a Melbourne browser, today shows as a time and earlier days show as a calendar date."""
    now = datetime.now(MELBOURNE)
    here = (now - timedelta(days=days)).replace(hour=7, minute=0, second=0, microsecond=0)
    server = downstream(configured(tmp_path))
    server.downloader.proxy_refused = here.astimezone(timezone.utc).isoformat()
    server.log_in(page)
    page.goto(f"{server.url}/#/services")
    shown = "07:00" if not days else f"{here.day} {here:%b}" + (f" {here.year}" if here.year != now.year else "")
    expect(page.locator(".proxies .s")).to_have_text(shown)


def waiting_on(page: Page, message: str) -> None:
    """/api/busy as it is while downloader serve waits on a device approval: a service and no run. Answered here, not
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


def test_a_sign_in_waiting_on_a_device_shows_its_link_and_code(downstream, tmp_path, page: Page):
    waiting_on(page, PAIRING)
    server = visit(downstream, tmp_path, page, "services")
    apple = page.get_by_role("region", name="Apple TV+")
    expect(apple.get_by_text("Sign-in waiting for you")).to_be_visible()
    apple.get_by_role("button", name="Sign In").click()
    sheet = page.get_by_role("dialog")
    expect(sheet.get_by_role("link", name="www.stan.com.au/activate")).to_have_attribute(
        "href", "https://www.stan.com.au/activate"
    )
    expect(on_screen(sheet, "7KQ2-X9", exact=True)).to_be_visible()
    expect(on_screen(sheet, "7KQ2-X9", exact=True)).to_have_css(
        "font-variant-numeric", "tabular-nums"
    )  # digits in columns
    expect(on_screen(sheet, "Waiting for approval")).to_be_visible()
    page.wait_for_function(
        "() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"
    )  # faded in
    assert_accessible(page)
    sheet.get_by_role("button", name="Cancel").click()
    wait_until(lambda: not server.downloader.sessions, 15)  # cancelled on the server too


def test_a_refused_connection_test_says_why_in_its_row(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings/connections")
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
    server = visit(downstream, tmp_path, page, "settings/connections")
    sonarr = page.get_by_role("region", name="Sonarr")
    sonarr.get_by_label("URL").fill("http://sonarr.elsewhere.test:8989")  # its key belongs to the old address
    page.get_by_role("button", name="Save").click()
    refusal = on_screen(page, "A new Sonarr URL needs its API key too")  # not the screen reader's copy
    expect(refusal).to_be_visible()
    assert server.config()["settings"]["sonarr_url"] == SONARR_URL
    expect(sonarr.get_by_label("URL")).to_have_value("http://sonarr.elsewhere.test:8989")
    sonarr.get_by_label("API Key").fill("the-new-sonarr-key")  # an edit takes the refusal back
    expect(refusal).to_be_hidden()
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"]["sonarr_url"] == "http://sonarr.elsewhere.test:8989")
    expect(sonarr.get_by_label("API Key")).to_have_value("")  # sent once, then masked, never shown


def test_every_folder_saves_and_each_mode_shows_its_own_fields(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/connections")
    downloader = page.get_by_role("region", name="Downloader")
    for label, folder in FOLDERS.items():
        downloader.get_by_label(label).fill(folder)
    expect(downloader.get_by_label("Command")).to_be_visible()
    expect(downloader.get_by_label("URL")).to_be_hidden()
    downloader.get_by_text("Remote", exact=True).click()
    expect(downloader.get_by_label("Command")).to_be_hidden()
    downloader.get_by_label("Downloads Folder").fill("/srv/downloader-downloads")
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"].get("downloader_downloads") == "/srv/downloader-downloads")
    page.goto(f"{server.url}/#/settings/downloads")  # DownStream's own folder: a place of its own (#196)
    page.get_by_role("region", name="DownStream").get_by_label("Downloads Folder").fill("/srv/downloads")
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"]["downloads"] == "/srv/downloads")
    settings = server.config()["settings"]
    assert {
        k: settings[k]
        for k in (
            "cookies_dir",
            "cache_dir",
            "downloader_config_dir",
            "downloader_downloads",
        )
    } == {
        "cookies_dir": "/srv/cookies",
        "cache_dir": "/srv/cache",
        "downloader_config_dir": "/srv/downloader",
        "downloader_downloads": "/srv/downloader-downloads",
    }


def test_an_encrypted_backup_asks_for_its_passphrase(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/maintenance")
    backup = page.request.post(f"{server.url}/api/backup", headers=HEADERS, data={"password": PASSWORD}).json()
    sealed = tmp_path / "downstream.yaml.enc"
    sealed.write_text(offsite.encrypt(backup["text"], "a-beta-passphrase"))
    page.get_by_role("button", name="Restore From Backup").click()
    sheet = page.get_by_role("dialog")
    expect(sheet.get_by_role("button", name="Restore")).to_have_attribute("aria-disabled", "true")  # no file yet
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Choose File").click()
    chooser.value.set_files(sealed)
    expect(on_screen(sheet, "downstream.yaml.enc")).to_be_visible()
    sheet.get_by_label("Password").fill(PASSWORD)
    sheet.get_by_role("button", name="Restore").click()
    expect(on_screen(sheet, "This backup is encrypted: type its passphrase")).to_be_visible()
    sheet.get_by_label("Passphrase").fill("a-beta-passphrase")
    sheet.get_by_role("button", name="Restore").click()
    expect(sheet).to_be_hidden()


def test_an_approval_in_downloaders_own_words_shows_every_line(downstream, tmp_path, page: Page):
    """The current core words an approval itself, over lines of its own, with no Open: or Code: line."""
    waiting_on(page, "Sign in to Stan on your TV\nGo to stan.com.au/activate and enter 7KQ2-X9")
    server = visit(downstream, tmp_path, page, "services")
    page.get_by_role("region", name="Apple TV+").get_by_role("button", name="Sign In").click()
    sheet = page.get_by_role("dialog")
    expect(on_screen(sheet, "Sign in to Stan on your TV")).to_be_visible()
    expect(on_screen(sheet, "Go to stan.com.au/activate and enter 7KQ2-X9")).to_be_visible()
    expect(sheet.get_by_role("button", name="Copy Code")).to_have_count(0)
    sheet.get_by_role("button", name="Cancel").click()
    wait_until(lambda: not server.downloader.sessions, 15)


def live(page: Page):
    """What the screen reader was last told."""
    return page.locator("#live")


def test_a_save_keeps_what_another_tab_saved_meanwhile(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/connections")
    downloader = page.get_by_role("region", name="Downloader")
    expect(downloader.get_by_label("Cache Folder")).to_have_value("")
    settings = page.request.get(f"{server.url}/api/state").json()["config"]["settings"]
    assert save_config(page, server.url, {"settings": {**settings, "cache_dir": "/srv/elsewhere"}}).ok  # another tab
    page.get_by_role("region", name="Sonarr").get_by_label("Downloads Folder").fill("/downloads-1")
    page.get_by_role("button", name="Save").click()
    expect(downloader.get_by_label("Cache Folder")).to_have_value("/srv/elsewhere")  # drawn from what the save answered
    downloader.get_by_label("Cookies Folder").fill("/srv/cookies-2")
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"]["cookies_dir"] == "/srv/cookies-2")
    assert server.config()["settings"]["cache_dir"] == "/srv/elsewhere"


def test_an_edit_made_while_saving_is_still_to_save(downstream, tmp_path, page: Page):
    held = []
    page.route(
        re.compile(r"/api/ui/config$"),
        lambda route: held.append(route) if route.request.method == "PUT" else route.fallback(),
    )
    server = visit(downstream, tmp_path, page, "settings/connections")
    downloader = page.get_by_role("region", name="Downloader")
    downloader.get_by_label("Cookies Folder").fill("/srv/cookies-1")
    save = page.get_by_role("button", name="Save")
    save.click()
    while not held:
        page.wait_for_timeout(20)
    downloader.get_by_label("Cache Folder").fill("/srv/cache-1")  # while the save is on its way
    page.unroute(re.compile(r"/api/ui/config$"))
    held[0].continue_()
    wait_until(lambda: server.config()["settings"]["cookies_dir"] == "/srv/cookies-1")
    expect(downloader.get_by_label("Cache Folder")).to_have_value("/srv/cache-1")
    expect(save).to_be_enabled()
    save.click()
    wait_until(lambda: server.config()["settings"].get("cache_dir") == "/srv/cache-1")
    expect(save).to_be_disabled()


def elsewhere_in_settings(page: Page):
    """Settings left for another of its places, then Connections open again: no leave prompt within Settings."""
    main = page.get_by_role("main")
    main.get_by_role("link", name="Settings", exact=True).click()
    main.get_by_role("link", name=re.compile(r"^Automation\b")).click()
    expect(page.get_by_role("heading", name="Automation", exact=True)).to_be_visible()
    main.get_by_role("link", name="Settings", exact=True).click()
    main.get_by_role("link", name=re.compile(r"^Connections\b")).click()


def sign_out_from_account(page: Page):
    """Sign out from Settings › Account and confirm the dialog."""
    page.get_by_role("main").get_by_role("button", name="Sign Out", exact=True).click()
    page.get_by_role("alertdialog").get_by_role("button", name="Sign out", exact=True).click()


def test_a_draft_outlives_a_visit_to_another_settings_screen(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/connections")
    sonarr = page.get_by_role("region", name="Sonarr")
    url = sonarr.get_by_label("URL")
    url.fill("http://sonarr.elsewhere.test:8989")  # its key belongs to the old address
    page.get_by_role("button", name="Save").click()
    refusal = on_screen(sonarr, "A new Sonarr URL needs its API key too")  # beside the field it is about
    expect(refusal).to_be_visible()
    expect(url).to_have_attribute("aria-invalid", "true")
    elsewhere_in_settings(page)
    expect(url).to_have_value("http://sonarr.elsewhere.test:8989")
    expect(refusal).to_be_visible()
    expect(url).to_have_attribute("aria-invalid", "true")
    expect(page.locator("#set-sonarr")).to_have_attribute("data-edited", "")
    expect(page.locator("#set-downloader")).not_to_have_attribute("data-edited", "")
    expect(page.get_by_role("button", name="Save")).to_be_enabled()
    sonarr.get_by_label("API Key").fill("the-new-sonarr-key")
    expect(refusal).to_have_count(0)
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"]["sonarr_url"] == "http://sonarr.elsewhere.test:8989")
    expect(page.locator("#set-sonarr")).not_to_have_attribute("data-edited", "")


def test_leaving_settings_with_edits_not_yet_saved_asks_first(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/connections")
    cache = page.get_by_role("region", name="Downloader").get_by_label("Cache Folder")
    unloading = "() => !dispatchEvent(new Event('beforeunload', { cancelable: true }))"  # true: the browser asks first
    assert not page.evaluate(unloading)
    cache.fill("/srv/cache-1")
    assert page.evaluate(unloading)
    library = page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b"))
    sheet = page.get_by_role("dialog")
    library.click()
    sheet.get_by_role("button", name="Continue Editing").click()
    expect(sheet).to_have_count(0)
    expect(page).to_have_url(re.compile(r"#/settings/connections$"))
    expect(cache).to_have_value("/srv/cache-1")
    library.click()
    sheet.get_by_role("button", name="Discard Changes").click()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    assert not page.evaluate(unloading)
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Settings\b")).click()
    page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b")).click()
    expect(cache).to_have_value("")
    cache.fill("/srv/cache-2")
    page.get_by_role("main").get_by_role("link", name="Settings", exact=True).click()  # within Settings: nothing asked
    expect(page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b"))).to_contain_text("Unsaved")
    library.click()
    sheet.get_by_role("button", name="Save Changes").click()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    assert server.config()["settings"]["cache_dir"] == "/srv/cache-2"
    assert not page.evaluate(unloading)


def test_an_option_typed_while_saving_is_still_to_save(downstream, tmp_path, page: Page):
    held = []
    page.route(
        re.compile(r"/api/ui/config$"),
        lambda route: held.append(route) if route.request.method == "PUT" else route.fallback(),
    )
    server = visit(downstream, tmp_path, page, "settings/options")
    defaults = page.get_by_role("region", name="Global Defaults").get_by_label(re.compile(r"^Download Options"))
    per_service = page.get_by_role("region", name="Per-Service Options")
    per_service.get_by_label("Service", exact=True).select_option("ATVP")
    service = per_service.get_by_label(re.compile(r"Download Options$"))
    defaults.fill("--quality 1080")
    save = page.get_by_role("button", name="Save")
    save.click()
    while not held:
        page.wait_for_timeout(20)
    defaults.fill("--quality 720")  # while the save is on its way
    service.fill("--quality 2160")
    page.unroute(re.compile(r"/api/ui/config$"))
    held[0].continue_()
    wait_until(lambda: server.config().get("defaults", {}).get("--quality") == "1080")
    expect(defaults).to_have_value("--quality 720")
    expect(service).to_have_value("--quality 2160")
    expect(service).to_be_focused()
    expect(save).to_be_enabled()
    save.click()
    wait_until(lambda: server.config()["defaults"].get("--quality") == "720")
    assert server.config()["service_defaults"]["ATVP"]["options"] == {"--quality": "2160"}
    expect(save).to_be_disabled()


def hold_saves(page: Page) -> list:
    """Each config save the page sends, held until the test answers it."""
    held = []
    page.route(
        re.compile(r"/api/ui/config$"),
        lambda route: held.append(route) if route.request.method == "PUT" else route.fallback(),
    )
    return held


def held_one(page: Page, held: list):
    while not held:
        page.wait_for_timeout(20)
    page.unroute(re.compile(r"/api/ui/config$"))  # the saves after it go through
    return held[0]


UNLOADING = "() => !dispatchEvent(new Event('beforeunload', { cancelable: true }))"  # true: the browser asks first


def test_a_save_refused_after_settings_was_left_comes_back_as_a_draft(downstream, tmp_path, page: Page):
    held = hold_saves(page)
    server = visit(downstream, tmp_path, page, "settings/connections")
    cache = page.get_by_role("region", name="Downloader").get_by_label("Cache Folder")
    cache.fill("/srv/cache-1")
    page.get_by_role("button", name="Save").click()
    sent = held_one(page, held)
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).click()
    expect(
        page.get_by_role("heading", name="Library", exact=True)
    ).to_be_visible()  # left at once: a save on its way is not asked about
    assert not page.evaluate(UNLOADING)
    sent.fulfill(status=502, content_type="text/plain", body="DownStream is restarting")
    wait_until(lambda: page.evaluate(UNLOADING))  # refused: still to save
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Settings\b")).click()
    expect(page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b"))).to_contain_text("Unsaved")
    page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b")).click()
    expect(cache).to_have_value("/srv/cache-1")
    expect(on_screen(page, "DownStream is restarting")).to_be_visible()
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"].get("cache_dir") == "/srv/cache-1")


def test_an_edit_undone_while_saving_is_asked_about_on_leaving(downstream, tmp_path, page: Page):
    held = hold_saves(page)
    server = visit(downstream, tmp_path, page, "settings/connections")
    cache = page.get_by_role("region", name="Downloader").get_by_label("Cache Folder")
    cache.fill("/srv/cache-1")
    page.get_by_role("button", name="Save").click()
    sent = held_one(page, held)
    cache.fill("")  # back to what is saved, while the save that sets it is on its way
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).click()
    sheet = page.get_by_role("dialog")
    sheet.get_by_role("button", name="Save Changes").click()  # waits for the save on its way, then saves over it
    sent.continue_()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    wait_until(lambda: not server.config()["settings"].get("cache_dir"))


def test_a_draft_typed_over_a_value_changed_elsewhere_says_so(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/connections")
    downloader = page.get_by_role("region", name="Downloader")
    cache = downloader.get_by_label("Cache Folder")
    cache.fill("/srv/cache-1")
    page.get_by_role("main").get_by_role("link", name="Settings", exact=True).click()
    expect(page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b"))).to_contain_text("Unsaved")
    settings = page.request.get(f"{server.url}/api/state").json()["config"]["settings"]
    assert save_config(page, server.url, {"settings": {**settings, "cache_dir": "/srv/elsewhere"}}).ok  # another tab
    page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b")).click()
    expect(cache).to_have_value("/srv/cache-1")
    expect(on_screen(downloader, "Changed elsewhere since you typed this")).to_be_visible()
    expect(cache).to_have_attribute("aria-invalid", "true")


def test_a_leave_prompt_save_on_its_way_is_answered_before_another_prompt(downstream, tmp_path, page: Page):
    held = hold_saves(page)
    server = visit(downstream, tmp_path, page, "settings/connections")
    page.get_by_role("region", name="Downloader").get_by_label("Cache Folder").fill("/srv/cache-1")
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).click()
    page.get_by_role("dialog").get_by_role("button", name="Save Changes").click()
    sent = held_one(page, held)
    page.evaluate(
        "location.hash = '#/downloads'"
    )  # a second place asked for while the first prompt's save is on its way
    page.wait_for_timeout(200)
    expect(page.get_by_role("dialog")).to_have_count(1)
    sent.continue_()
    expect(page.get_by_role("heading", name="Downloads", exact=True)).to_be_visible()
    expect(page.get_by_role("dialog")).to_have_count(0)
    assert server.config()["settings"]["cache_dir"] == "/srv/cache-1"
    assert not page.evaluate(UNLOADING)


def test_service_routing_and_worker_saves_keep_the_draft(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"]["workers"] = [{"name": "eu-worker", "url": "http://eu-worker.test:8788", "enabled": True}]
    server = visit(downstream, tmp_path, page, "settings/connections", config)
    cache = page.get_by_role("region", name="Downloader").get_by_label("Cache Folder")
    route = page.get_by_role("region", name="Service Routing").get_by_label("Apple TV+")
    route.select_option("eu-worker")
    expect(page.locator("#set-wk-svc")).to_have_attribute("data-edited", "")
    expect(page.get_by_role("button", name="Save")).to_be_enabled()
    cache.fill("/srv/cache-1")
    page.get_by_role("region", name="Workers").get_by_role("button", name="Add Worker").click()
    sheet = page.get_by_role("dialog", name="Add Worker")
    sheet.get_by_label("Name").fill("us-worker")
    sheet.get_by_label("URL").fill("http://us-worker.test:8788")
    sheet.get_by_role("button", name="Save").click()
    expect(sheet).to_have_count(0)
    expect(
        page.get_by_role("region", name="Workers").get_by_role("button", name=re.compile("us-worker"))
    ).to_be_visible()
    expect(cache).to_have_value("/srv/cache-1")
    expect(route).to_have_value("eu-worker")
    elsewhere_in_settings(page)
    expect(route).to_have_value("eu-worker")
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).click()
    page.get_by_role("dialog").get_by_role("button", name="Save Changes").click()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    assert server.config()["service_defaults"]["ATVP"]["worker"] == "eu-worker"
    assert server.config()["settings"]["cache_dir"] == "/srv/cache-1"


def saving_then_back(page: Page):
    """Settings saving the Cache Folder typed, left for another of its places and open again before the save is answered."""
    held = hold_saves(page)
    cache = page.get_by_role("region", name="Downloader").get_by_label("Cache Folder")
    cache.fill("/srv/cache-1")
    page.get_by_role("button", name="Save").click()
    sent = held_one(page, held)
    elsewhere_in_settings(page)
    expect(cache).to_have_value("")  # drawn again from what is saved: the save on its way is not answered yet
    return cache, sent


def test_a_save_refused_once_settings_is_open_again_comes_back_into_its_form(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/connections")
    cache, sent = saving_then_back(page)
    sent.fulfill(status=502, content_type="text/plain", body="DownStream is restarting")
    expect(cache).to_have_value("/srv/cache-1")
    expect(on_screen(page, "DownStream is restarting")).to_be_visible()
    expect(page.locator("#set-downloader")).to_have_attribute("data-edited", "")
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"].get("cache_dir") == "/srv/cache-1")


def test_a_save_refused_after_signing_out_is_not_kept(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings/connections")
    cache, sent = saving_then_back(page)
    page.get_by_role("main").get_by_role("link", name="Settings", exact=True).click()
    page.get_by_role("main").get_by_role("link", name=re.compile(r"^Account\b")).click()
    sign_out_from_account(page)
    expect(page.get_by_role("button", name="Sign In")).to_be_visible()
    sent.fulfill(status=502, content_type="text/plain", body="DownStream is restarting")
    page.wait_for_timeout(200)
    assert not page.evaluate(UNLOADING)
    page.get_by_label("Password").fill(PASSWORD)
    page.get_by_role("button", name="Sign In").click()
    page.get_by_role("main").get_by_role("link", name="Settings", exact=True).click()
    page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b")).click()
    expect(cache).to_have_value("")
    expect(page.get_by_role("button", name="Save")).to_be_disabled()


def test_places_change_after_a_leave_prompt_save_found_the_session_over(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings/connections")
    cache = page.get_by_role("region", name="Downloader").get_by_label("Cache Folder")
    cache.fill("/srv/cache-1")
    page.route(
        re.compile(r"/api/ui/config$"),
        lambda route: route.fulfill(status=401) if route.request.method == "PUT" else route.fallback(),
    )
    library = page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b"))
    library.click()
    page.get_by_role("dialog").get_by_role("button", name="Save Changes").click()
    expect(page.get_by_role("button", name="Sign In")).to_be_visible()
    page.unroute(re.compile(r"/api/ui/config$"))
    page.get_by_label("Password").fill(PASSWORD)
    page.get_by_role("button", name="Sign In").click()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Settings\b")).click()
    page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b")).click()
    expect(cache).to_have_value("")
    library.click()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()


DRAWN_BEFORE = "document.querySelector('main').dataset.before = ''"  # a mark the screen loses when drawn again


def test_series_settings_saved_draws_the_series_again_once_settings_was_visited(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/connections")
    expect(page.get_by_role("region", name="Downloader").get_by_label("Cache Folder")).to_be_visible()
    page.evaluate("location.hash = '#/series/900001'")
    page.get_by_role("button", name="Series Settings").click()
    sheet = page.get_by_role("dialog")
    sheet.get_by_text("Release Schedule", exact=True).click()
    sheet.get_by_label("Release Time", exact=True).fill("23:30")
    page.evaluate(DRAWN_BEFORE)
    sheet.get_by_role("button", name="Save").click()
    expect(sheet).to_have_count(0)
    expect(page.locator("main[data-before]")).to_have_count(0)
    expect(page.get_by_role("button", name="Series Settings")).to_be_visible()
    assert server.config()["series"][900001]["release_time"] == "23:30"


def test_back_to_settings_before_the_next_screen_is_drawn_draws_settings_again(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/connections")
    cache = page.get_by_role("region", name="Downloader").get_by_label("Cache Folder")
    cache.fill("/srv/cache-1")
    # the next change of screen is left before its transition draws it: Back comes first
    page.evaluate(
        "() => { document.startViewTransition = update => { if (window.late) window.late = false; else update(); }; }"
    )
    page.evaluate(f"window.late = true; {DRAWN_BEFORE}")
    page.get_by_role("main").get_by_role("link", name="Settings", exact=True).click()
    page.wait_for_function("() => !window.late")
    page.evaluate("history.back()")
    expect(page.locator("main[data-before]")).to_have_count(0)
    expect(cache).to_have_value("/srv/cache-1")
    cache.fill("/srv/cache-2")
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).click()
    page.get_by_role("dialog").get_by_role("button", name="Save Changes").click()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    assert server.config()["settings"]["cache_dir"] == "/srv/cache-2"


def test_a_worker_renamed_or_removed_takes_its_routing_choice_with_it(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"]["workers"] = [
        {"name": name, "url": f"http://{name}.test:8788", "enabled": True} for name in ("eu-worker", "us-worker")
    ]
    server = visit(downstream, tmp_path, page, "settings/connections", config)
    route = page.get_by_role("region", name="Service Routing").get_by_label("Apple TV+")
    workers, sheet = page.get_by_role("region", name="Workers"), page.get_by_role("dialog")
    route.select_option("eu-worker")
    workers.get_by_role("button", name=re.compile("eu-worker")).click()
    sheet.get_by_label("Name").fill("de-worker")
    sheet.get_by_role("button", name="Save").click()
    expect(sheet).to_have_count(0)
    expect(route).to_have_value("de-worker")
    workers.get_by_role("button", name=re.compile("de-worker")).click()
    sheet.get_by_role("button", name="Remove Worker").click()
    page.get_by_role("alertdialog").get_by_role("button", name="Remove").click()
    expect(sheet).to_have_count(0)
    expect(route).to_have_value("")
    page.get_by_role("region", name="Downloader").get_by_label("Cache Folder").fill("/srv/cache-1")
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"].get("cache_dir") == "/srv/cache-1")
    assert not server.config().get("service_defaults", {}).get("ATVP", {}).get("worker")


def test_service_hints_arriving_before_typing_keep_download_options_focused(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings/options")
    per_service = page.get_by_role("region", name="Per-Service Options")
    service = per_service.get_by_label(re.compile(r"Download Options$"))
    held = []
    page.route("**/api/profiles/ATVP", lambda route: held.append(route))
    with page.expect_request("**/api/profiles/ATVP"):
        per_service.get_by_label("Service", exact=True).select_option("ATVP")
    service.focus()
    held[0].fulfill(json={"profiles": ["Cinema"]})
    expect(per_service.get_by_text("Profiles: Cinema")).to_be_visible()
    expect(service).to_be_focused()
    page.keyboard.insert_text("--quality 2160")
    expect(service).to_have_value("--quality 2160")
    expect(page.get_by_role("button", name="Save")).to_be_enabled()


def test_options_saved_with_an_edit_on_its_way_show_defaults_another_tab_saved(downstream, tmp_path, page: Page):
    held = hold_saves(page)
    server = visit(downstream, tmp_path, page, "settings/options")
    defaults = page.get_by_role("region", name="Global Defaults").get_by_label(re.compile(r"^Download Options"))
    per_service = page.get_by_role("region", name="Per-Service Options")
    per_service.get_by_label("Service", exact=True).select_option("ATVP")
    service = per_service.get_by_label(re.compile(r"Download Options$"))
    service.fill("--quality 2160")
    page.get_by_role("button", name="Save").click()
    sent = held_one(page, held)
    assert save_config(page, server.url, {"defaults": {"--quality": "480"}}).ok  # another tab
    service.fill("--quality 1440")  # while the save is on its way
    sent.continue_()
    expect(defaults).to_have_value("--quality 480")
    expect(service).to_have_value("--quality 1440")
    expect(service).to_be_focused()
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["service_defaults"]["ATVP"]["options"] == {"--quality": "1440"})
    assert server.config()["defaults"] == {"--quality": "480"}


def test_settings_open_while_sonarr_is_down(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 480})
    page.route(
        re.compile(r"/api/state$"),
        lambda route: route.fulfill(status=502, content_type="text/plain", body="Sonarr is unreachable"),
    )
    server = visit(downstream, tmp_path, page, "settings/connections")
    expect(page.get_by_role("region", name="Sonarr").get_by_label("URL")).to_have_value(SONARR_URL)
    expect(page.get_by_role("region", name="Downloader")).to_be_visible()
    radarr = page.get_by_role("region", name="Radarr")
    radarr.get_by_label("URL").fill(RADARR_URL)
    radarr.get_by_label("API Key").fill(RADARR_KEY)
    save = page.get_by_role("button", name="Save", exact=True)
    save.click()
    expect(save).to_be_disabled()
    wait_until(lambda: server.config()["settings"].get("radarr_url") == RADARR_URL)
    nav = page.get_by_role("navigation", name="DownStream")
    expect(nav.get_by_role("link", name="Settings")).to_be_in_viewport(ratio=1)


def test_a_version_downloader_does_not_give_still_draws_settings(downstream, tmp_path, page: Page):
    page.route(
        re.compile(r"/api/status$"),
        lambda route: route.fulfill(
            json={
                "sonarr": {"ok": True, "version": "5.0.0.2997"},
                "downloader": {"ok": True, "version": None, "services": 2},
            }
        ),
    )
    visit(downstream, tmp_path, page, "settings/connections")
    expect(page.get_by_role("region", name="Downloader").get_by_text("Connected · 2 services")).to_be_visible()


def test_an_edit_takes_back_what_a_test_said(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings/connections")
    sonarr = page.get_by_role("region", name="Sonarr")
    sonarr.get_by_role("button", name="Test Sonarr").click()
    expect(sonarr.get_by_text("Connected · 5.0.0")).to_be_visible()
    sonarr.get_by_label("URL").fill("http://sonarr.elsewhere.test:8989")
    expect(sonarr.get_by_text("Connected")).to_have_count(0)


def test_testing_downloader_in_each_mode(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings/connections")
    downloader = page.get_by_role("region", name="Downloader")
    downloader.get_by_role("button", name="Test Downloader").click()
    expect(downloader.get_by_text("Connected · 2 services")).to_be_visible()
    downloader.get_by_label("Command").fill("/opt/downloader/bin/downloader")
    with page.expect_request(re.compile(r"/api/downloader/test$")) as asked:
        downloader.get_by_role("button", name="Test Downloader").click()
    tested = asked.value.post_data_json
    assert (tested["downloader_mode"], tested["downloader_command"]) == (
        "local",
        "/opt/downloader/bin/downloader",
    )
    expect(downloader.get_by_text("Connected · 2 services")).to_be_visible()


def test_a_test_answered_after_settings_was_left_stays_quiet(downstream, tmp_path, page: Page):
    held = []
    page.route(re.compile(r"/api/sonarr/test$"), lambda route: held.append(route))
    visit(downstream, tmp_path, page, "settings/connections")
    page.get_by_role("region", name="Sonarr").get_by_role("button", name="Test Sonarr").click()
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).click()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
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
def test_a_save_answered_after_settings_was_left_stays_quiet(downstream, tmp_path, page: Page, answer):
    held = []
    page.route(
        re.compile(r"/api/ui/config$"),
        lambda route: held.append(route) if route.request.method == "PUT" else route.fallback(),
    )
    visit(downstream, tmp_path, page, "settings/connections")
    page.get_by_role("region", name="Downloader").get_by_label("Cache Folder").fill("/srv/cache-1")
    page.get_by_role("button", name="Save").click()
    while not held:
        page.wait_for_timeout(20)
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).click()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    if answer:
        held[0].fulfill(**answer)
    else:
        held[0].continue_()
    page.wait_for_timeout(300)
    expect(live(page)).to_have_text("")


def test_the_heading_keeps_focus_once_its_screen_has_loaded(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings")
    index = page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b"))
    expect(index).to_be_visible()
    for link, loaded in (("Library", page.locator("article").first), ("Settings", index)):
        page.get_by_role("navigation").get_by_role("link", name=re.compile(rf"^{link}\b")).click()
        expect(loaded).to_be_visible()
        expect(page.get_by_role("heading", name=link, exact=True)).to_be_focused()


def test_a_key_of_spaces_is_not_shown_as_saved(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"]["sonarr_api_key"] = ""
    server = visit(downstream, tmp_path, page, "settings/connections", config)
    key = page.get_by_role("region", name="Sonarr").get_by_label("API Key")
    expect(key).not_to_have_attribute("placeholder", re.compile("•"))
    key.fill("   ")
    page.get_by_role("button", name="Save").click()
    expect(page.get_by_role("button", name="Save")).to_be_disabled()
    assert not server.config()["settings"].get("sonarr_api_key", "").strip()
    expect(key).not_to_have_attribute("placeholder", re.compile("•"))


def test_a_password_sheet_waits_for_its_password(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/account")
    sheet = page.get_by_role("dialog")
    for part, row, action, fields in (
        ("account", "^Password", "Save", ("Current Password", "New Password")),
        ("account", "^New API Key", "Create", ("Password",)),
        ("maintenance", "^Download Backup", "Download", ("Password",)),
    ):
        page.goto(f"{server.url}/#/settings/{part}")
        page.get_by_role("button", name=re.compile(row)).click()
        for name in fields:
            expect(sheet.get_by_role("button", name=action)).to_have_attribute(
                "aria-disabled", "true"
            )  # each try counts toward the lockout
            sheet.get_by_label(name).fill("x")
        expect(sheet.get_by_role("button", name=action)).not_to_have_attribute("aria-disabled", "true")
        sheet.get_by_role("button", name="Cancel").click()
        expect(sheet).to_be_hidden()


def test_a_changed_account_shows_before_the_session_is_read_again(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/account")
    expect(page.get_by_role("region", name="Account")).to_be_visible()
    page.route(
        re.compile(r"/api/session$"),
        lambda route: route.fulfill(status=503, content_type="text/plain", body="DownStream is restarting"),
    )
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
    page.unroute(re.compile(r"/api/session$"))
    page.get_by_role("button", name="New API Key").click()
    sheet.get_by_label("Password").fill("a-new-beta-password")
    sheet.get_by_role("button", name="Create").click()
    sheet.get_by_role("button", name="Done").click()
    expect(page.get_by_role("main").get_by_role("alert")).to_have_text("")  # read again: what went wrong before is over


def test_account_changes_are_heard_and_focus_returns(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings/account")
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
    expect(page.get_by_role("heading", name="Account & Security")).to_be_focused()  # its row is gone


def test_signing_out_other_devices_keeps_this_one(downstream, tmp_path, page: Page, new_context):
    server = visit(downstream, tmp_path, page, "settings/account")
    other = new_context()
    elsewhere = other.new_page()
    server.log_in(elsewhere)
    signed_in = lambda where: where.request.get(f"{server.url}/api/session", headers=HEADERS).json()["logged_in"]
    page.get_by_role("button", name="Sign Out Other Devices").click()
    confirm = page.get_by_role("alertdialog")
    expect(confirm).to_contain_text("Every other browser signed in to DownStream has to sign in again.")
    confirm.get_by_role("button", name="Cancel").click()
    assert signed_in(elsewhere)  # cancelled: nobody signed out
    page.get_by_role("button", name="Sign Out Other Devices").click()
    confirm.get_by_role("button", name="Sign Out").click()
    expect(live(page)).to_have_text("Other devices signed out")
    assert not signed_in(elsewhere)
    assert signed_in(page)  # this one stays signed in
    other.close()


def test_the_index_sums_up_each_place_and_keeps_what_was_typed(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 375, "height": 812})
    server = visit(downstream, tmp_path, page, "settings")
    main = page.get_by_role("main")
    place = lambda name: main.get_by_role("link", name=re.compile(rf"^{name}\b"))
    expect(place("Connections")).to_contain_text(
        re.compile(r"Sonarr (Connected|Not Connected|Not Checked) · Downloader ")
    )
    expect(place("Automation")).to_contain_text(re.compile(r"Sync Every \d+ Hours?"))
    expect(place("Maintenance")).to_contain_text("Automatic Backups")
    for hub_item in ("Account", "Devices", "Languages", "Services", "Statistics"):
        expect(place(hub_item)).to_be_visible()
    place("Automation").click()
    page.get_by_label("Late Warning (hours)").fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()  # left unsaved
    expect(place("Automation")).to_contain_text("Unsaved")
    expect(place("Connections")).not_to_contain_text("Unsaved")
    place("Automation").click()
    expect(page.get_by_label("Late Warning (hours)")).to_have_value("37")  # put back
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"].get("late_warning_hours") == 37)
    main.get_by_role("link", name="Settings", exact=True).click()
    expect(place("Automation")).not_to_contain_text("Unsaved")
    page.wait_for_function(SETTLED)
    assert_accessible(page)


def test_signing_out_forgets_what_was_typed_and_not_saved(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings/connections")
    main = page.get_by_role("main")
    main.get_by_label("Sonarr API Key").fill("typed-by-the-last-user")
    main.get_by_role("link", name="Settings", exact=True).click()
    connections = main.get_by_role("link", name=re.compile(r"^Connections\b"))
    expect(connections).to_contain_text("Unsaved")
    main.get_by_role("link", name=re.compile(r"^Account\b")).click()
    sign_out_from_account(page)
    page.get_by_label("Password").fill(PASSWORD)
    page.get_by_role("button", name="Sign in", exact=True).click()
    main.get_by_role("link", name="Settings", exact=True).click()
    expect(connections).not_to_contain_text("Unsaved")
    connections.click()
    expect(main.get_by_label("Sonarr API Key")).to_have_value("")


def test_a_sign_out_the_server_could_not_keep_lands_on_sign_in_and_says_so(downstream, tmp_path, page: Page):
    not_kept = "Signed out of this browser, but DownStream couldn’t save the sign-out."
    page.route(
        re.compile(r"/api/logout$"),
        lambda route: route.fulfill(status=503, content_type="text/plain", body=not_kept),
    )
    visit(downstream, tmp_path, page, "settings/account")
    sign_out_from_account(page)
    expect(page.get_by_role("button", name="Sign in", exact=True)).to_be_visible()
    password = page.get_by_label("Password")
    expect(password).to_have_accessible_description(not_kept)  # a note on the screen, not a wrong password
    expect(password).not_to_have_attribute("aria-invalid", "true")
    page.wait_for_function("() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)")
    assert_accessible(page)


def test_a_save_answered_after_leaving_leaves_nothing_unsaved(downstream, tmp_path, page: Page):
    held = []
    page.route(
        re.compile(r"/api/ui/config$"),
        lambda route: held.append(route) if route.request.method == "PUT" else route.fallback(),
    )
    server = visit(downstream, tmp_path, page, "settings/connections")
    main = page.get_by_role("main")
    main.get_by_label("Cache Folder").fill("/srv/cache-1")
    page.get_by_role("button", name="Save").click()
    while not held:
        page.wait_for_timeout(20)
    main.get_by_role("link", name="Settings", exact=True).click()  # left while the save is on its way
    connections = main.get_by_role("link", name=re.compile(r"^Connections\b"))
    expect(connections).to_be_visible()
    expect(connections).not_to_contain_text("Unsaved")  # a save on its way counts as made (#145)
    held[0].continue_()
    wait_until(lambda: server.config()["settings"].get("cache_dir") == "/srv/cache-1")
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).click()
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Settings\b")).click()
    expect(connections).not_to_contain_text("Unsaved")
    connections.click()
    expect(main.get_by_label("Cache Folder")).to_have_value("/srv/cache-1")
    expect(page.get_by_role("button", name="Save")).to_be_disabled()


def test_a_key_saved_after_leaving_downloads_leaves_nothing_unsaved(downstream, tmp_path, page: Page):
    held = []
    page.route(
        re.compile(r"/api/ui/config$"),
        lambda route: held.append(route) if route.request.method == "PUT" else route.fallback(),
    )
    server = visit(downstream, tmp_path, page, "settings/downloads")
    main = page.get_by_role("main")
    main.get_by_label("TMDB API Key").fill("a-new-tmdb-key")
    page.get_by_role("button", name="Save").click()
    while not held:
        page.wait_for_timeout(20)
    main.get_by_role("link", name="Settings", exact=True).click()  # left while the key is on its way
    expect(main.get_by_role("link", name=re.compile(r"^Connections\b"))).to_be_visible()
    held[0].continue_()
    wait_until(lambda: server.config()["settings"].get("tmdb_api_key") == "a-new-tmdb-key")
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).click()  # no leave prompt
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    page.goto(f"{server.url}/#/settings/downloads")
    expect(main.get_by_label("TMDB API Key")).to_have_value("")  # saved: the key is not typed back in
    expect(page.get_by_role("button", name="Save")).to_be_disabled()


def test_a_restore_answered_after_going_back_leaves_no_draft(downstream, tmp_path, page: Page):
    held = []
    page.route(re.compile(r"/api/restore$"), lambda route: held.append(route))
    server = visit(downstream, tmp_path, page, "settings/connections")
    text = page.request.post(f"{server.url}/api/backup", headers=HEADERS, data={"password": PASSWORD}).json()["text"]
    (tmp_path / "plain.yaml").write_text(text)
    main = page.get_by_role("main")
    main.get_by_label("Cache Folder").fill("/srv/cache-before-restore")
    main.get_by_role("link", name="Settings", exact=True).click()
    main.get_by_role("link", name=re.compile(r"^Maintenance\b")).click()
    page.get_by_role("button", name="Restore From Backup").click()
    sheet = page.get_by_role("dialog")
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Choose File").click()
    chooser.value.set_files(tmp_path / "plain.yaml")
    expect(sheet.locator("[data-file]")).to_contain_text(" KB")
    sheet.get_by_label("Password").fill(PASSWORD)
    sheet.get_by_role("button", name="Restore").click()
    while not held:
        page.wait_for_timeout(20)
    page.go_back()  # Back to the index while the restore is on its way
    connections = main.get_by_role("link", name=re.compile(r"^Connections\b"))
    expect(connections).to_contain_text("Unsaved")
    held[0].continue_()
    expect(connections).not_to_contain_text("Unsaved")  # typed over the config the backup replaced
    connections.click()
    expect(main.get_by_label("Cache Folder")).not_to_have_value("/srv/cache-before-restore")
    expect(page.get_by_role("button", name="Save")).to_be_disabled()


def test_a_kept_draft_says_what_was_changed_elsewhere_before_it_is_saved(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/automation")
    main = page.get_by_role("main")
    main.get_by_label("Late Warning (hours)").fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    settings = page.request.get(f"{server.url}/api/state").json()["config"]["settings"]
    assert save_config(page, server.url, {"settings": {**settings, "late_warning_hours": 50}}).ok  # another tab
    main.get_by_role("link", name=re.compile(r"^Automation\b")).click()
    late = main.get_by_label("Late Warning (hours)")
    expect(late).to_have_value("37")
    expect(on_screen(main, "Changed elsewhere since you typed this")).to_be_visible()  # not put over it unseen
    expect(late).to_have_attribute("aria-invalid", "true")
    assert server.config()["settings"]["late_warning_hours"] == 50
    page.get_by_role("button", name="Save").click()  # seen: Save puts it in place
    wait_until(lambda: server.config()["settings"]["late_warning_hours"] == 37)


def test_a_kept_draft_keeps_what_it_was_typed_over_through_another_place(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/automation")
    main = page.get_by_role("main")
    main.get_by_label("Late Warning (hours)").fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    settings = page.request.get(f"{server.url}/api/state").json()["config"]["settings"]
    assert save_config(page, server.url, {"settings": {**settings, "late_warning_hours": 50}}).ok  # another tab
    main.get_by_role("link", name=re.compile(r"^Maintenance\b")).click()  # loaded after that change
    main.get_by_label("History Days").fill("45")
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).click()
    dialog = page.get_by_role("dialog")
    with page.expect_response(lambda r: r.url.endswith("/api/ui/config") and r.request.method == "PUT") as answer:
        dialog.get_by_role("button", name="Save Changes").click()
    assert answer.value.status == 409  # refused, not put over the other tab's change
    assert server.config()["settings"]["late_warning_hours"] == 50
    dialog.get_by_role("button", name="Continue Editing").click()
    main.get_by_role("link", name="Settings", exact=True).click()
    main.get_by_role("link", name=re.compile(r"^Automation\b")).click()
    expect(main.get_by_label("Late Warning (hours)")).to_have_value("37")
    expect(on_screen(main, "Changed elsewhere since you typed this")).to_be_visible()


TAKEN_IN = "() => new Promise(done => setTimeout(done, 50))"  # the page has acted on an answer it just got


def another_tab_saves(page: Page, server, **changed) -> None:
    now = page.request.get(f"{server.url}/api/state").json()["config"]["settings"]
    assert save_config(page, server.url, {"settings": {**now, **changed}}).ok


def open_place(page: Page, name: str) -> None:
    """Another place in Settings, by way of its index, once the page has read the settings for it.

    A place seen before is drawn at once and read again behind it, and that answer must not land while a test types."""
    main = page.get_by_role("main")
    if page.evaluate("location.hash") != "#/settings":
        main.get_by_role("link", name="Settings", exact=True).click()
    link = main.get_by_role("link", name=re.compile(rf"^{name}\b"))
    expect(link).to_be_visible()
    with page.expect_request(lambda r: r.url.endswith("/api/ui/config") and r.method == "GET") as read:
        link.click()
    read.value.response().finished()
    expect(page.get_by_role("heading", name=name, exact=True)).to_be_visible()
    page.evaluate(TAKEN_IN)


def leave_settings(page: Page) -> None:
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).click()


def save_on_leaving(page: Page, held=None, answer_held=None) -> int:
    """Save Changes in the leave prompt. Returns what the server answered, which the page has read too.

    It waits for a save on its way: `answer_held` answers that one, the request `held`, once it was asked for."""
    leave_settings(page)
    dialog = page.get_by_role("dialog")
    with page.expect_response(
        lambda r: (
            r.url.endswith("/api/ui/config")
            and r.request.method == "PUT"
            and (held is None or r.request != held.request)
        )
    ) as answer:
        dialog.get_by_role("button", name="Save Changes").click()
        if answer_held:
            expect(dialog.get_by_role("button", name="Saving")).to_be_visible()
            answer_held()
    if answer.value.ok:
        expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    else:
        expect(on_screen(dialog, "These settings were changed elsewhere")).to_be_visible()
    return answer.value.status


def saved(server, *names: str) -> tuple:
    return tuple(server.config()["settings"].get(name) for name in names)


def restorable(downstream, tmp_path, page: Page, place: str = "maintenance"):
    """A place in Settings, and in plain.yaml a backup with a Late Warning of 37. It is 24 by the time the page opens.

    History Days is 60 in both, so the server sees no conflict in a save of what was typed over the old one."""
    config = configured(tmp_path)
    config["settings"].update(late_warning_hours=37, history_days=60)
    server = downstream(config)
    server.log_in(page)
    answer = page.request.post(f"{server.url}/api/backup", headers=HEADERS, data={"password": PASSWORD})
    (tmp_path / "plain.yaml").write_text(answer.json()["text"])
    another_tab_saves(page, server, late_warning_hours=24)
    page.goto(f"{server.url}/#/settings/{place}")
    return server


def ask_to_restore(tmp_path, page: Page) -> None:
    page.get_by_role("button", name="Restore From Backup").click()
    sheet = page.get_by_role("dialog")
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Choose File").click()
    chooser.value.set_files(tmp_path / "plain.yaml")
    expect(sheet.locator("[data-file]")).to_contain_text(" KB")
    sheet.get_by_label("Password").fill(PASSWORD)
    sheet.get_by_role("button", name="Restore").click()


def hold(page: Page, path: str, method: str) -> list:
    """Each such request the page sends from now on, held until the test answers it."""
    held = []
    page.route(
        re.compile(rf"{path}$"),
        lambda route: held.append(route) if route.request.method == method else route.fallback(),
    )
    return held


def next_held(page: Page, held: list):
    for _ in range(250):
        if held:
            return held.pop(0)
        page.wait_for_timeout(20)
    raise AssertionError("the page sent no such request in 5 s")


def test_a_restore_left_before_settings_is_read_again_keeps_nothing_typed(downstream, tmp_path, page: Page):
    server = restorable(downstream, tmp_path, page)
    main = page.get_by_role("main")
    main.get_by_label("History Days").fill("45")
    loads = hold(page, "/api/ui/config", "GET")
    ask_to_restore(tmp_path, page)
    late = next_held(page, loads)  # restored, and not read again yet
    assert saved(server, "late_warning_hours", "history_days") == (37, 60)
    assert not page.evaluate(UNLOADING)
    page.evaluate("location.hash = '#/settings/automation'")
    load = next_held(page, loads)
    expect(page.get_by_role("heading", name="Automation", exact=True)).to_be_visible()
    warning = main.get_by_label("Late Warning (hours)")
    expect(warning).to_have_count(0)  # not the 24 from before the restore
    page.unroute(re.compile("/api/ui/config$"))
    load.continue_()
    expect(warning).to_have_value("37")
    late.continue_()
    main.get_by_role("link", name="Settings", exact=True).click()
    maintenance = main.get_by_role("link", name=re.compile(r"^Maintenance\b"))
    expect(maintenance).to_be_visible()
    expect(maintenance).not_to_contain_text("Unsaved")
    open_place(page, "Maintenance")
    expect(main.get_by_label("History Days")).to_have_value("60")
    expect(page.get_by_role("button", name="Save")).to_be_disabled()
    leave_settings(page)
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()  # nothing to ask about
    expect(page.get_by_role("dialog")).to_have_count(0)
    assert saved(server, "late_warning_hours", "history_days") == (37, 60)


@pytest.mark.parametrize("answer", ["late", "refused"])
def test_a_save_after_a_restore_writes_nothing_typed_before_it(downstream, tmp_path, page: Page, answer):
    server = restorable(downstream, tmp_path, page)
    main = page.get_by_role("main")
    main.get_by_label("History Days").fill("45")
    loads = hold(page, "/api/ui/config", "GET")
    ask_to_restore(tmp_path, page)
    load = next_held(page, loads)
    page.unroute(re.compile("/api/ui/config$"))
    if answer == "refused":
        load.fulfill(status=502, content_type="text/plain", body="DownStream is restarting")
        expect(on_screen(page, "DownStream is restarting")).to_be_visible()
        assert not page.evaluate(UNLOADING)
    page.evaluate("location.hash = '#/settings'")
    open_place(page, "Automation")
    expect(main.get_by_label("Late Warning (hours)")).to_have_value("37")  # what the backup brought
    main.get_by_label("Frequent Release Checks For (minutes)").fill("12")
    assert save_on_leaving(page) == 200
    assert saved(server, "late_warning_hours", "burst_minutes", "history_days") == (37, 12, 60)


def test_settings_read_again_after_a_failed_read_show_the_restored_values(downstream, tmp_path, page: Page):
    server = restorable(downstream, tmp_path, page)
    history = page.get_by_role("main").get_by_label("History Days")
    history.fill("45")
    loads = hold(page, "/api/ui/config", "GET")
    ask_to_restore(tmp_path, page)
    next_held(page, loads).fulfill(status=502, content_type="text/plain", body="DownStream is restarting")
    expect(on_screen(page, "DownStream is restarting")).to_be_visible()
    page.unroute(re.compile("/api/ui/config$"))
    page.get_by_role("button", name="Try Again").click()
    expect(history).to_have_value("60")
    assert saved(server, "late_warning_hours", "history_days") == (37, 60)


@pytest.mark.parametrize("read_again", ["answered", "refused"])
def test_a_restore_answered_while_settings_is_being_read_brings_no_draft_back(
    downstream, tmp_path, page: Page, read_again
):
    server = restorable(downstream, tmp_path, page, "automation")
    main = page.get_by_role("main")
    main.get_by_label("Frequent Release Checks For (minutes)").fill("12")
    open_place(page, "Maintenance")
    restores = hold(page, "/api/restore", "POST")
    ask_to_restore(tmp_path, page)
    restore = next_held(page, restores)
    loads = hold(page, "/api/ui/config", "GET")
    page.evaluate("location.hash = '#/settings'")  # the index, with the draft, while the restore is on its way
    before = next_held(page, loads)
    old = before.fetch()  # read before the restore, answered after it
    with page.expect_response(re.compile("/api/restore$")):
        restore.continue_()
    wait_until(lambda: saved(server, "late_warning_hours") == (37,))
    expect(live(page)).to_have_text("Backup restored")
    if read_again == "refused":
        next_held(page, loads).fulfill(status=502, content_type="text/plain", body="DownStream is restarting")
    page.unroute(re.compile("/api/ui/config$"))
    before.fulfill(response=old)
    for load in loads:
        load.continue_()
    if read_again == "refused":
        page.get_by_role("button", name="Try Again").click()
    automation = main.get_by_role("link", name=re.compile(r"^Automation\b"))
    expect(automation).to_be_visible()
    expect(automation).not_to_contain_text("Unsaved")
    leave_settings(page)
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    assert saved(server, "burst_minutes") == (None,)


def test_a_leave_prompt_open_when_a_restore_is_answered_saves_nothing_typed_before_it(downstream, tmp_path, page: Page):
    server = restorable(downstream, tmp_path, page, "automation")
    page.get_by_role("main").get_by_label("Frequent Release Checks For (minutes)").fill("12")
    open_place(page, "Maintenance")
    restores = hold(page, "/api/restore", "POST")
    ask_to_restore(tmp_path, page)
    restore = next_held(page, restores)
    page.evaluate("location.hash = '#/settings'")
    leave_settings(page)
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_role("button", name="Save Changes")).to_be_visible()
    restore.continue_()
    expect(live(page)).to_have_text("Backup restored")
    dialog.get_by_role("button", name="Save Changes").click()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    assert saved(server, "late_warning_hours", "burst_minutes") == (37, None)


@pytest.mark.parametrize("place", ["settings", "settings/automation"], ids=["index", "section"])
def test_a_restore_answered_while_leaving_saves_nothing_typed_before_it(downstream, tmp_path, page: Page, place):
    server = restorable(downstream, tmp_path, page, "automation")
    page.get_by_role("main").get_by_label("Frequent Release Checks For (minutes)").fill("12")
    open_place(page, "Maintenance")
    restores = hold(page, "/api/restore", "POST")
    ask_to_restore(tmp_path, page)
    restore = next_held(page, restores)
    page.evaluate(f"location.hash = '#/{place}'")
    expect(page.get_by_role("main").get_by_text("Automation", exact=True).first).to_be_visible()
    loads, saves = hold(page, "/api/ui/config", "GET"), hold(page, "/api/ui/config", "PUT")
    leave_settings(page)
    page.get_by_role("dialog").get_by_role("button", name="Save Changes").click()
    load = next_held(page, loads)  # the settings read again for the save
    page.unroute(re.compile("/api/ui/config$"))
    page.on("request", lambda r: saves.append(r) if r.method == "PUT" and r.url.endswith("/api/ui/config") else None)
    restore.continue_()
    expect(live(page)).to_have_text("Backup restored")
    load.continue_()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    assert saves == []
    assert saved(server, "late_warning_hours", "burst_minutes") == (37, None)


def test_a_save_refused_after_a_restore_does_not_come_back_as_a_draft(downstream, tmp_path, page: Page):
    server = restorable(downstream, tmp_path, page, "automation")
    main = page.get_by_role("main")
    main.get_by_label("Frequent Release Checks For (minutes)").fill("12")
    saves = hold(page, "/api/ui/config", "PUT")
    page.get_by_role("button", name="Save").click()
    save = next_held(page, saves)
    open_place(page, "Maintenance")
    ask_to_restore(tmp_path, page)
    expect(page.get_by_role("dialog")).to_have_count(0)
    with page.expect_response(re.compile("/api/ui/config$")):
        save.fulfill(status=502, content_type="text/plain", body="DownStream is restarting")
    main.get_by_role("link", name="Settings", exact=True).click()
    automation = main.get_by_role("link", name=re.compile(r"^Automation\b"))
    expect(automation).to_be_visible()
    expect(automation).not_to_contain_text("Unsaved")
    assert not page.evaluate(UNLOADING)
    assert saved(server, "late_warning_hours", "burst_minutes") == (37, None)


def test_a_save_answered_after_a_restore_does_not_bring_the_old_form_back(downstream, tmp_path, page: Page):
    server = restorable(downstream, tmp_path, page)
    history = page.get_by_role("main").get_by_label("History Days")
    history.fill("45")
    saves = hold(page, "/api/ui/config", "PUT")
    page.get_by_role("button", name="Save").click()
    save = next_held(page, saves)
    answer = save.fetch()  # saved before the restore, answered after it
    assert saved(server, "history_days") == (45,)
    history.fill("46")
    loads = hold(page, "/api/ui/config", "GET")
    ask_to_restore(tmp_path, page)
    load = next_held(page, loads)
    with page.expect_response(re.compile("/api/ui/config$")):
        save.fulfill(response=answer)
    page.evaluate(TAKEN_IN)
    assert not page.evaluate(UNLOADING)
    load.continue_()
    expect(history).to_have_value("60")
    assert not page.evaluate(UNLOADING)
    assert saved(server, "late_warning_hours", "history_days") == (37, 60)


def test_a_worker_saved_across_a_restore_does_not_bring_the_old_form_back(downstream, tmp_path, page: Page):
    server = restorable(downstream, tmp_path, page, "connections")
    cache = page.get_by_role("region", name="Downloader").get_by_label("Cache Folder")
    cache.fill("/srv/cache-before-restore")
    open_place(page, "Maintenance")
    restores = hold(page, "/api/restore", "POST")
    ask_to_restore(tmp_path, page)
    restore = next_held(page, restores)
    page.evaluate("location.hash = '#/settings/connections'")
    expect(cache).to_have_value("/srv/cache-before-restore")
    workers, sheet = page.get_by_role("region", name="Workers"), page.get_by_role("dialog")
    workers.get_by_role("button", name="Add Worker").click()
    sheet.get_by_label("Name").fill("eu-worker")
    sheet.get_by_label("URL").fill("http://eu-worker.test:8788")
    saves = hold(page, "/api/ui/config", "PUT")
    sheet.get_by_role("button", name="Save").click()
    save = next_held(page, saves)
    restore.continue_()
    expect(live(page)).to_have_text("Backup restored")
    save.continue_()
    expect(sheet).to_have_count(0)
    expect(workers.get_by_role("button", name=re.compile("eu-worker"))).to_be_visible()
    expect(cache).to_have_value("")
    assert not page.evaluate(UNLOADING)
    assert saved(server, "late_warning_hours", "cache_dir") == (37, "")


@pytest.mark.parametrize("by_way_of", ["Automation", "Settings", "Maintenance"])
def test_a_draft_seen_again_is_still_refused_over_another_tabs_change(downstream, tmp_path, page: Page, by_way_of):
    server = visit(downstream, tmp_path, page, "settings/automation")
    main = page.get_by_role("main")
    late = main.get_by_label("Late Warning (hours)")
    late.fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, late_warning_hours=50)
    for _ in range(2):  # however many times it is seen
        open_place(page, "Automation")
        expect(late).to_have_value("37")
        expect(on_screen(main, "Changed elsewhere since you typed this")).to_be_visible()
    if by_way_of == "Settings":
        main.get_by_role("link", name="Settings", exact=True).click()
        expect(main.get_by_role("link", name=re.compile(r"^Automation\b"))).to_contain_text("Unsaved")
    elif by_way_of == "Maintenance":  # edits in two places
        open_place(page, "Maintenance")
        main.get_by_label("History Days").fill("45")
    assert save_on_leaving(page) == 409
    assert saved(server, "late_warning_hours", "history_days") == (50, 60)
    page.get_by_role("dialog").get_by_role("button", name="Continue Editing").click()
    open_place(page, "Automation")
    expect(on_screen(main, "Changed elsewhere since you typed this")).to_be_visible()
    page.get_by_role("button", name="Save").click()  # seen: Save puts it in place
    wait_until(lambda: saved(server, "late_warning_hours") == (37,))


def test_a_routing_choice_seen_again_is_still_refused_over_another_tabs_change(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"]["workers"] = [
        {"name": name, "url": f"http://{name}.test:8788", "enabled": True} for name in ("eu-worker", "us-worker")
    ]
    server = visit(downstream, tmp_path, page, "settings/connections", config)
    main = page.get_by_role("main")
    route = page.get_by_role("region", name="Service Routing").get_by_label("Apple TV+")
    route.select_option("eu-worker")
    main.get_by_role("link", name="Settings", exact=True).click()
    entry = {"options": {}, "service_options": {}, "worker": "us-worker"}
    assert save_config(page, server.url, {"service_defaults": {"ATVP": entry}}).ok  # another tab
    open_place(page, "Connections")
    expect(route).to_have_value("eu-worker")
    assert save_on_leaving(page) == 409
    assert server.config()["service_defaults"]["ATVP"]["worker"] == "us-worker"


def test_a_worker_renamed_here_is_not_another_tabs_change(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"]["workers"] = [
        {"name": name, "url": f"http://{name}.test:8788", "enabled": True} for name in ("eu-worker", "us-worker")
    ]
    config["service_defaults"] = {"ATVP": {"options": {}, "service_options": {}, "worker": "eu-worker"}}
    server = visit(downstream, tmp_path, page, "settings/connections", config)
    route = page.get_by_role("region", name="Service Routing").get_by_label("Apple TV+")
    route.select_option("us-worker")
    page.get_by_role("region", name="Workers").get_by_role("button", name=re.compile("eu-worker")).click()
    sheet = page.get_by_role("dialog")
    sheet.get_by_label("Name").fill("de-worker")
    sheet.get_by_role("button", name="Save").click()
    expect(sheet).to_have_count(0)
    expect(route).to_have_value("us-worker")
    assert server.config()["service_defaults"]["ATVP"]["worker"] == "de-worker"
    assert save_on_leaving(page) == 200
    assert server.config()["service_defaults"]["ATVP"]["worker"] == "us-worker"


@pytest.mark.parametrize("picked", ["us-worker", ""], ids=["another-worker", "this-server"])
def test_a_worker_removed_here_is_not_another_tabs_change(downstream, tmp_path, page: Page, picked):
    server = visit(downstream, tmp_path, page, "settings/connections", with_workers(tmp_path))
    route = page.get_by_role("region", name="Service Routing").get_by_label("Apple TV+")
    route.select_option(picked)
    page.get_by_role("region", name="Downloader").get_by_label("Cache Folder").fill("/srv/cache-1")
    workers, sheet = page.get_by_role("region", name="Workers"), page.get_by_role("dialog")
    workers.get_by_role("button", name=re.compile("eu-worker")).click()
    sheet.get_by_role("button", name="Remove Worker").click()
    page.get_by_role("alertdialog").get_by_role("button", name="Remove").click()
    expect(workers.get_by_role("button", name=re.compile("eu-worker"))).to_have_count(0)
    expect(route).to_have_value(picked)
    assert save_on_leaving(page) == 200
    assert (server.config().get("service_defaults", {}).get("ATVP", {}).get("worker") or "") == picked
    assert saved(server, "cache_dir") == ("/srv/cache-1",)


def test_a_draft_is_saved_beside_what_another_tab_changed_meanwhile(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/automation")
    main = page.get_by_role("main")
    main.get_by_label("Late Warning (hours)").fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, burst_minutes=20, history_days=90)
    open_place(page, "Maintenance")
    expect(main.get_by_label("History Days")).to_have_value("90")
    main.get_by_label("History Days").fill("45")  # typed over the other tab's 90, in plain sight
    open_place(page, "Automation")
    expect(main.get_by_label("Late Warning (hours)")).to_have_value("37")
    expect(main.get_by_label("Frequent Release Checks For (minutes)")).to_have_value("20")
    expect(on_screen(main, "Changed elsewhere since you typed this")).to_have_count(0)
    assert save_on_leaving(page) == 200
    assert saved(server, "late_warning_hours", "burst_minutes", "history_days") == (37, 20, 45)


def test_an_edit_after_a_save_starts_from_what_was_saved(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/automation")
    main = page.get_by_role("main")
    late, history = main.get_by_label("Late Warning (hours)"), main.get_by_label("History Days")
    late.fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, late_warning_hours=50)
    open_place(page, "Automation")
    expect(on_screen(main, "Changed elsewhere since you typed this")).to_be_visible()
    page.get_by_role("button", name="Save").click()  # over the other tab's change, on purpose
    wait_until(lambda: saved(server, "late_warning_hours") == (37,))
    expect(page.get_by_role("button", name="Save")).to_be_disabled()
    late.fill("38")
    open_place(page, "Maintenance")
    history.fill("45")
    page.get_by_role("button", name="Save").click()  # this place only: 38 is still a draft
    wait_until(lambda: saved(server, "late_warning_hours", "history_days") == (37, 45))
    expect(page.get_by_role("button", name="Save")).to_be_disabled()
    history.fill("46")
    assert save_on_leaving(page) == 200
    assert saved(server, "late_warning_hours", "history_days") == (38, 46)


def test_an_edit_after_a_discard_starts_from_the_latest_settings(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/automation")
    main = page.get_by_role("main")
    late = main.get_by_label("Late Warning (hours)")
    late.fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, late_warning_hours=50)
    open_place(page, "Automation")
    expect(on_screen(main, "Changed elsewhere since you typed this")).to_be_visible()
    leave_settings(page)
    page.get_by_role("dialog").get_by_role("button", name="Discard Changes").click()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    assert saved(server, "late_warning_hours") == (50,)
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Settings\b")).click()
    open_place(page, "Automation")
    expect(late).to_have_value("50")
    late.fill("40")
    assert save_on_leaving(page) == 200
    assert saved(server, "late_warning_hours") == (40,)


def test_a_refused_save_joining_a_draft_keeps_what_the_draft_was_typed_over(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/automation")
    main = page.get_by_role("main")
    main.get_by_label("Late Warning (hours)").fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, late_warning_hours=50)
    open_place(page, "Maintenance")
    main.get_by_label("History Days").fill("45")
    saves = hold(page, "/api/ui/config", "PUT")
    page.get_by_role("button", name="Save").click()
    save = next_held(page, saves)
    page.unroute(re.compile("/api/ui/config$"))
    main.get_by_role("link", name="Settings", exact=True).click()
    maintenance = main.get_by_role("link", name=re.compile(r"^Maintenance\b"))
    expect(maintenance).not_to_contain_text("Unsaved")  # on its way
    save.fulfill(status=502, content_type="text/plain", body="DownStream is restarting")
    expect(maintenance).to_contain_text("Unsaved")
    assert save_on_leaving(page) == 409
    assert saved(server, "late_warning_hours", "history_days") == (50, 60)


@pytest.mark.parametrize("then", ["stayed", "typed on and left", "opened Maintenance"])
def test_a_save_that_failed_settles_no_conflict(downstream, tmp_path, page: Page, then):
    server = visit(downstream, tmp_path, page, "settings/automation")
    main = page.get_by_role("main")
    late = main.get_by_label("Late Warning (hours)")
    late.fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, late_warning_hours=50)
    open_place(page, "Automation")
    expect(on_screen(main, "Changed elsewhere since you typed this")).to_be_visible()
    saves = hold(page, "/api/ui/config", "PUT")
    page.get_by_role("button", name="Save").click()
    save = next_held(page, saves)
    page.unroute(re.compile("/api/ui/config$"))
    if then == "stayed":
        save.fulfill(status=502, content_type="text/plain", body="DownStream is restarting")
        expect(on_screen(main, "DownStream is restarting")).to_be_visible()
    else:
        if then == "opened Maintenance":
            open_place(page, "Maintenance")
            expect(main.get_by_label("History Days")).to_have_value("60")
        else:
            late.fill("38")
            main.get_by_role("link", name="Settings", exact=True).click()
            expect(main.get_by_role("link", name=re.compile(r"^Automation\b"))).to_contain_text("Unsaved")
        with page.expect_response(re.compile("/api/ui/config$")):
            save.fulfill(status=502, content_type="text/plain", body="DownStream is restarting")
        page.evaluate(TAKEN_IN)
    assert save_on_leaving(page) == 409
    assert saved(server, "late_warning_hours") == (50,)


def test_an_edit_typed_beside_a_conflict_is_not_part_of_it(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"].update(late_warning_hours=24, burst_minutes=10)
    server = visit(downstream, tmp_path, page, "settings/automation", config)
    main = page.get_by_role("main")
    late = main.get_by_label("Late Warning (hours)")
    burst = main.get_by_label("Frequent Release Checks For (minutes)")
    late.fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, late_warning_hours=50, burst_minutes=20)
    open_place(page, "Automation")
    expect(burst).to_have_value("20")
    burst.fill("12")  # over the other tab's 20, in plain sight
    open_place(page, "Automation")
    expect(on_screen(main, "Changed elsewhere since you typed this")).to_have_count(1)  # Late Warning only
    late.fill("50")  # the other tab's value after all
    assert save_on_leaving(page) == 200
    assert saved(server, "late_warning_hours", "burst_minutes") == (50, 12)


def test_an_edit_typed_beside_a_conflict_is_refused_when_its_own_setting_changes(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"].update(late_warning_hours=24, burst_minutes=20)
    server = visit(downstream, tmp_path, page, "settings/automation", config)
    main = page.get_by_role("main")
    late = main.get_by_label("Late Warning (hours)")
    burst = main.get_by_label("Frequent Release Checks For (minutes)")
    late.fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, late_warning_hours=50, burst_minutes=10)
    open_place(page, "Automation")
    expect(burst).to_have_value("10")
    burst.fill("12")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, burst_minutes=20)  # back to what it was when Late Warning was typed
    open_place(page, "Automation")
    late.fill("50")
    assert save_on_leaving(page) == 409
    assert saved(server, "late_warning_hours", "burst_minutes") == (50, 20)


def test_an_unrelated_conflict_the_other_tab_undid_hides_no_other(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"].update(late_warning_hours=24, burst_minutes=20)
    server = visit(downstream, tmp_path, page, "settings/automation", config)
    main = page.get_by_role("main")
    main.get_by_label("Late Warning (hours)").fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, late_warning_hours=50, burst_minutes=10)
    open_place(page, "Automation")
    main.get_by_label("Frequent Release Checks For (minutes)").fill("12")
    another_tab_saves(page, server, late_warning_hours=24, burst_minutes=20)  # all as it was at first
    assert save_on_leaving(page) == 409
    assert saved(server, "late_warning_hours", "burst_minutes") == (24, 20)


def with_workers(tmp_path) -> dict:
    """Three workers besides Built-in, and Apple TV+ on the first."""
    config = configured(tmp_path)
    config["settings"]["workers"] = [
        {"name": name, "url": f"http://{name}.test:8788", "enabled": True}
        for name in ("eu-worker", "us-worker", "uk-worker")
    ]
    config["service_defaults"] = {"ATVP": {"options": {}, "service_options": {}, "worker": "eu-worker"}}
    return config


@pytest.mark.parametrize("edit", ["field", "route"])
def test_an_edit_in_another_section_is_saved_once_the_conflict_is_settled(downstream, tmp_path, page: Page, edit):
    config = with_workers(tmp_path)
    config["settings"].update(late_warning_hours=24, history_days=60)
    server = visit(downstream, tmp_path, page, "settings/automation", config)
    main = page.get_by_role("main")
    route = page.get_by_role("region", name="Service Routing").get_by_label("Apple TV+")

    def other() -> tuple:
        return *saved(server, "history_days"), server.config()["service_defaults"]["ATVP"]["worker"]

    main.get_by_label("Late Warning (hours)").fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, late_warning_hours=50, history_days=90)
    entry = {"options": {}, "service_options": {}, "worker": "us-worker"}
    assert save_config(page, server.url, {"service_defaults": {"ATVP": entry}}).ok
    if edit == "field":
        open_place(page, "Maintenance")
        expect(main.get_by_label("History Days")).to_have_value("90")
        main.get_by_label("History Days").fill("45")
    else:
        open_place(page, "Connections")
        expect(route).to_have_value("us-worker")
        route.select_option("uk-worker")
    assert save_on_leaving(page) == 409  # Late Warning still conflicts, so neither is written
    assert (*saved(server, "late_warning_hours"), *other()) == (50, 90, "us-worker")
    page.get_by_role("dialog").get_by_role("button", name="Continue Editing").click()
    open_place(page, "Automation")
    expect(on_screen(main, "Changed elsewhere since you typed this")).to_be_visible()
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: saved(server, "late_warning_hours") == (37,))
    expect(page.get_by_role("button", name="Save")).to_be_disabled()
    assert save_on_leaving(page) == 200
    assert (*saved(server, "late_warning_hours"), *other()) == (
        (37, 45, "us-worker") if edit == "field" else (37, 90, "uk-worker")
    )


def test_an_edit_typed_over_the_same_value_from_another_tab_is_saved(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/automation")
    main = page.get_by_role("main")
    late = main.get_by_label("Late Warning (hours)")
    late.fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, late_warning_hours=37)
    open_place(page, "Automation")
    expect(late).to_have_value("37")
    expect(page.get_by_role("button", name="Save")).to_be_disabled()  # nothing left to save
    late.fill("40")
    assert save_on_leaving(page) == 200
    assert saved(server, "late_warning_hours") == (40,)


@pytest.mark.parametrize("read", [True, False], ids=["read", "not read"])
def test_a_draft_another_tab_saved_too_is_refused_over_its_next_change(downstream, tmp_path, page: Page, read):
    server = visit(downstream, tmp_path, page, "settings/automation")
    main = page.get_by_role("main")
    main.get_by_label("Late Warning (hours)").fill("37")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, late_warning_hours=37)
    open_place(page, "Maintenance")
    main.get_by_label("History Days").fill("45")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, late_warning_hours=50)
    if read:
        open_place(page, "Maintenance")
    assert save_on_leaving(page) == 409
    assert saved(server, "late_warning_hours", "history_days") == (50, 60)


def test_an_original_value_typed_back_is_refused_over_another_tabs_change(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"].update(late_warning_hours=24, history_days=60)
    server = visit(downstream, tmp_path, page, "settings/automation", config)
    main = page.get_by_role("main")
    late = main.get_by_label("Late Warning (hours)")
    late.fill("37")
    open_place(page, "Maintenance")
    main.get_by_label("History Days").fill("45")
    main.get_by_role("link", name="Settings", exact=True).click()
    another_tab_saves(page, server, late_warning_hours=50)
    open_place(page, "Automation")
    late.fill("24")  # the 50 was never shown
    open_place(page, "Automation")
    expect(on_screen(main, "Changed elsewhere since you typed this")).to_be_visible()
    assert save_on_leaving(page) == 409
    assert saved(server, "late_warning_hours", "history_days") == (50, 60)


def test_an_original_route_picked_again_is_refused_over_another_tabs_change(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/connections", with_workers(tmp_path))
    route = page.get_by_role("region", name="Service Routing").get_by_label("Apple TV+")
    route.select_option("us-worker")
    page.get_by_role("main").get_by_role("link", name="Settings", exact=True).click()
    entry = {"options": {}, "service_options": {}, "worker": "uk-worker"}
    assert save_config(page, server.url, {"service_defaults": {"ATVP": entry}}).ok
    open_place(page, "Connections")
    route.select_option("eu-worker")
    assert save_on_leaving(page) == 409
    assert server.config()["service_defaults"]["ATVP"]["worker"] == "uk-worker"


@pytest.mark.parametrize(("second", "third"), [("45", "46"), ("90", "60")], ids=["another", "the first again"])
def test_an_edit_is_saved_when_an_older_save_is_answered_last(downstream, tmp_path, page: Page, second, third):
    config = configured(tmp_path)
    config["settings"].update(late_warning_hours=24, history_days=60)
    server = visit(downstream, tmp_path, page, "settings/automation", config)
    main = page.get_by_role("main")
    main.get_by_label("Late Warning (hours)").fill("37")
    saves = hold(page, "/api/ui/config", "PUT")
    page.get_by_role("button", name="Save").click()
    first = next_held(page, saves)
    page.unroute(re.compile("/api/ui/config$"))
    answer = first.fetch()  # saved, and the page not told yet
    open_place(page, "Maintenance")
    history = main.get_by_label("History Days")
    history.fill(second)
    page.get_by_role("button", name="Save").click()
    expect(page.get_by_role("button", name="Save")).to_be_disabled()
    history.fill(third)
    main.get_by_role("link", name="Settings", exact=True).click()
    with page.expect_response(re.compile("/api/ui/config$")):
        first.fulfill(response=answer)
    page.evaluate(TAKEN_IN)
    assert save_on_leaving(page) == 200
    assert saved(server, "late_warning_hours", "history_days") == (37, int(third))


def test_the_newest_save_of_a_setting_is_what_the_next_edit_is_typed_over(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"]["late_warning_hours"] = 24
    server = visit(downstream, tmp_path, page, "settings/automation", config)
    main = page.get_by_role("main")
    late = main.get_by_label("Late Warning (hours)")
    late.fill("37")
    saves = hold(page, "/api/ui/config", "PUT")
    page.get_by_role("button", name="Save").click()
    first = next_held(page, saves)
    page.unroute(re.compile("/api/ui/config$"))
    answer = first.fetch()
    open_place(page, "Automation")
    late.fill("38")
    page.get_by_role("button", name="Save").click()
    expect(page.get_by_role("button", name="Save")).to_be_disabled()
    late.fill("39")
    main.get_by_role("link", name="Settings", exact=True).click()
    with page.expect_response(re.compile("/api/ui/config$")):
        first.fulfill(response=answer)
    page.evaluate(TAKEN_IN)
    assert save_on_leaving(page) == 200
    assert saved(server, "late_warning_hours") == (39,)


def test_an_edit_over_a_save_the_server_tidied_is_saved(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/connections")
    cache = page.get_by_role("region", name="Downloader").get_by_label("Cache Folder")
    cache.fill("/srv/cache/")
    saves = hold(page, "/api/ui/config", "PUT")
    page.get_by_role("button", name="Save").click()
    save = next_held(page, saves)
    page.unroute(re.compile("/api/ui/config$"))
    cache.fill("/srv/cache-2")
    answer = save.fetch()
    assert saved(server, "cache_dir") == ("/srv/cache",)
    open_place(page, "Connections")
    expect(cache).to_have_value("/srv/cache-2")
    assert save_on_leaving(page, save, lambda: save.fulfill(response=answer)) == 200
    assert saved(server, "cache_dir") == ("/srv/cache-2",)


def test_an_edit_typed_during_a_save_is_kept_in_another_section(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"]["late_warning_hours"] = 24
    server = visit(downstream, tmp_path, page, "settings/automation", config)
    late = page.get_by_role("main").get_by_label("Late Warning (hours)")
    late.fill("37")
    saves = hold(page, "/api/ui/config", "PUT")
    page.get_by_role("button", name="Save").click()
    save = next_held(page, saves)
    page.unroute(re.compile("/api/ui/config$"))
    late.fill("38")
    open_place(page, "Maintenance")  # reads the 24
    with page.expect_response(re.compile("/api/ui/config$")):
        save.continue_()
    page.evaluate(TAKEN_IN)
    assert save_on_leaving(page) == 200
    assert saved(server, "late_warning_hours") == (38,)


def test_an_edit_typed_while_a_save_runs_is_refused_if_its_setting_changed(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"].update(late_warning_hours=24, burst_minutes=10)
    server = visit(downstream, tmp_path, page, "settings/automation", config)
    main = page.get_by_role("main")
    main.get_by_label("Late Warning (hours)").fill("37")
    saves = hold(page, "/api/ui/config", "PUT")
    page.get_by_role("button", name="Save").click()
    save = next_held(page, saves)
    page.unroute(re.compile("/api/ui/config$"))
    main.get_by_label("Frequent Release Checks For (minutes)").fill("12")
    another_tab_saves(page, server, burst_minutes=20)
    with page.expect_response(re.compile("/api/ui/config$")):
        save.continue_()
    expect(live(page)).to_have_text("Saved")
    expect(on_screen(main, "Changed elsewhere since you typed this")).to_have_count(1)  # before Save goes over it
    assert save_on_leaving(page) == 409
    assert saved(server, "late_warning_hours", "burst_minutes") == (37, 20)


@pytest.mark.parametrize("then", ["answered", "section opened before it is taken in", "section opened after"])
def test_a_save_made_here_is_not_another_tabs_change(downstream, tmp_path, page: Page, then):
    config = configured(tmp_path)
    config["settings"]["late_warning_hours"] = 24
    server = visit(downstream, tmp_path, page, "settings/automation", config)
    main = page.get_by_role("main")
    late = main.get_by_label("Late Warning (hours)")
    late.fill("37")
    saves = hold(page, "/api/ui/config", "PUT")
    page.get_by_role("button", name="Save").click()
    save = next_held(page, saves)
    page.unroute(re.compile("/api/ui/config$"))
    late.fill("38")  # typed on while the 37 is on its way
    main.get_by_role("link", name="Settings", exact=True).click()
    expect(main.get_by_role("link", name=re.compile(r"^Automation\b"))).to_contain_text("Unsaved")
    if then == "answered":
        with page.expect_response(re.compile("/api/ui/config$")):
            save.continue_()
        page.evaluate(TAKEN_IN)
        assert saved(server, "late_warning_hours") == (37,)
    else:
        answer = save.fetch() if then == "section opened after" else None
        open_place(page, "Automation")
        expect(late).to_have_value("38")
        expect(on_screen(main, "Changed elsewhere since you typed this")).to_have_count(0)
    if then == "answered":
        assert save_on_leaving(page) == 200
    else:
        assert save_on_leaving(page, save, lambda: save.fulfill(response=answer) if answer else save.abort()) == 200
    assert saved(server, "late_warning_hours") == (38,)


@pytest.mark.parametrize("then", ["stayed", "left", "opened again first"])
@pytest.mark.parametrize("renamed", ["eu-worker", "us-worker"])
def test_a_save_that_fails_after_a_worker_is_renamed_follows_the_rename(
    downstream, tmp_path, page: Page, renamed, then
):
    server = visit(downstream, tmp_path, page, "settings/connections", with_workers(tmp_path))
    main = page.get_by_role("main")
    cache = page.get_by_role("region", name="Downloader").get_by_label("Cache Folder")
    route = page.get_by_role("region", name="Service Routing").get_by_label("Apple TV+")
    workers, sheet = page.get_by_role("region", name="Workers"), page.get_by_role("dialog")
    route.select_option("us-worker")
    open_place(page, "Connections")
    expect(route).to_have_value("us-worker")
    cache.fill("/srv/cache-typed")
    saves = hold(page, "/api/ui/config", "PUT")
    page.get_by_role("button", name="Save").click()
    save = next_held(page, saves)
    page.unroute(re.compile("/api/ui/config$"))
    if then == "opened again first":
        open_place(page, "Connections")
    workers.get_by_role("button", name=re.compile(renamed)).click()
    sheet.get_by_label("Name").fill("de-worker")
    sheet.get_by_role("button", name="Save").click()
    expect(sheet).to_have_count(0)
    expect(workers.get_by_role("button", name=re.compile("de-worker"))).to_be_visible()
    if then == "left":
        main.get_by_role("link", name="Settings", exact=True).click()
        expect(main.get_by_role("link", name=re.compile(r"^Connections\b"))).to_be_visible()
    with page.expect_response(re.compile("/api/ui/config$")):
        save.fulfill(status=502, content_type="text/plain", body="DownStream is restarting")
    page.evaluate(TAKEN_IN)
    picked = "de-worker" if renamed == "us-worker" else "us-worker"
    if then == "left":
        expect(main.get_by_role("link", name=re.compile(r"^Connections\b"))).to_contain_text("Unsaved")
    else:
        expect(cache).to_have_value("/srv/cache-typed")
        expect(route).to_have_value(picked)
    assert saved(server, "cache_dir") == ("",)
    assert save_on_leaving(page) == 200
    assert saved(server, "cache_dir") == ("/srv/cache-typed",)
    assert server.config()["service_defaults"]["ATVP"]["worker"] == picked


def test_a_worker_renamed_while_connections_is_left_is_not_another_tabs_change(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/connections", with_workers(tmp_path))
    page.get_by_role("region", name="Service Routing").get_by_label("Apple TV+").select_option("us-worker")
    page.get_by_role("region", name="Workers").get_by_role("button", name=re.compile("eu-worker")).click()
    sheet = page.get_by_role("dialog")
    sheet.get_by_label("Name").fill("de-worker")
    saves = hold(page, "/api/ui/config", "PUT")
    sheet.get_by_role("button", name="Save").click()
    save = next_held(page, saves)
    page.unroute(re.compile("/api/ui/config$"))
    page.evaluate("location.hash = '#/settings'")  # as the browser's Back does
    connections = page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b"))
    expect(connections).to_contain_text("Unsaved")
    with page.expect_response(re.compile("/api/ui/config$")):
        save.continue_()
    page.evaluate(TAKEN_IN)
    assert server.config()["service_defaults"]["ATVP"]["worker"] == "de-worker"
    assert save_on_leaving(page) == 200
    assert server.config()["service_defaults"]["ATVP"]["worker"] == "us-worker"


def test_a_failed_save_keeps_its_conflict_when_another_save_is_answered_first(downstream, tmp_path, page: Page):
    config = configured(tmp_path)
    config["settings"].update(late_warning_hours=24, history_days=60)
    server = visit(downstream, tmp_path, page, "settings/maintenance", config)
    main = page.get_by_role("main")
    main.get_by_label("History Days").fill("45")
    open_place(page, "Automation")
    another_tab_saves(page, server, history_days=90)
    main.get_by_label("Late Warning (hours)").fill("37")
    saves = hold(page, "/api/ui/config", "PUT")
    page.get_by_role("button", name="Save").click()
    first = next_held(page, saves)
    open_place(page, "Maintenance")
    expect(on_screen(main, "Changed elsewhere since you typed this")).to_be_visible()
    page.get_by_role("button", name="Save").click()
    second = next_held(page, saves)
    page.unroute(re.compile("/api/ui/config$"))
    with page.expect_response(re.compile("/api/ui/config$")):
        first.continue_()
    page.evaluate(TAKEN_IN)
    second.fulfill(status=502, content_type="text/plain", body="DownStream is restarting")
    expect(on_screen(main, "DownStream is restarting")).to_be_visible()
    assert save_on_leaving(page) == 409
    assert saved(server, "late_warning_hours", "history_days") == (37, 90)


def test_the_fields_of_each_section_are_named_by_it(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/connections")
    for name in (
        "Sonarr URL",
        "Sonarr API Key",
        "Sonarr Downloads Folder",
        "Downloader URL",
        "Downloader API Key",
        "Downloader Downloads Folder",
    ):
        expect(page.get_by_label(name, exact=True)).to_have_count(1)
    assert_accessible(page)
    page.goto(f"{server.url}/#/settings/downloads")
    expect(page.get_by_label("DownStream Downloads Folder", exact=True)).to_have_count(1)


def test_restoring_another_file_starts_afresh(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/maintenance")
    text = page.request.post(f"{server.url}/api/backup", headers=HEADERS, data={"password": PASSWORD}).json()["text"]
    (tmp_path / "sealed.yaml.enc").write_text(offsite.encrypt(text, "a-beta-passphrase"))
    (tmp_path / "plain.yaml").write_text(text)
    page.get_by_role("button", name="Restore From Backup").click()
    sheet = page.get_by_role("dialog")
    page.wait_for_function(
        "() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"
    )  # opened
    groups = sheet.locator(".group")
    first, second = groups.nth(0).bounding_box(), groups.nth(1).bounding_box()
    assert round(second["y"] - (first["y"] + first["height"])) == 16  # two cards, apart as the design has them
    page.evaluate(
        "() => { File.prototype.text = () => Promise.reject(new DOMException('gone', 'NotReadableError')); }"
    )  # moved meanwhile
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Choose File").click()
    chooser.value.set_files(tmp_path / "plain.yaml")
    expect(on_screen(sheet, "This file can’t be read")).to_be_visible()
    expect(sheet.get_by_role("button", name="Restore")).to_have_attribute("aria-disabled", "true")
    page.evaluate("delete File.prototype.text")  # Blob's own again
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Choose File").click()
    chooser.value.set_files(tmp_path / "sealed.yaml.enc")
    sheet.get_by_label("Password").fill(PASSWORD)
    sheet.get_by_role("button", name="Restore").click()
    expect(on_screen(sheet, "This backup is encrypted: type its passphrase")).to_be_visible()
    with page.expect_file_chooser() as chooser:
        sheet.get_by_role("button", name="Choose File").click()
    chooser.value.set_files(tmp_path / "plain.yaml")
    expect(on_screen(sheet, "This backup is encrypted: type its passphrase")).to_have_count(0)
    expect(sheet.get_by_label("Passphrase")).to_have_count(0)
    sheet.get_by_role("button", name="Restore").click()
    expect(sheet).to_be_hidden()
    expect(live(page)).to_have_text("Backup restored")


def test_the_same_file_chosen_again_is_read_again(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/maintenance")
    (tmp_path / "plain.yaml").write_text(
        page.request.post(f"{server.url}/api/backup", headers=HEADERS, data={"password": PASSWORD}).json()["text"]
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
        expect(sheet.locator("[data-file]")).to_contain_text("This file can’t be read" if unreadable else " KB")
        page.evaluate("delete File.prototype.text")  # mounted: the same file can be read now
    sheet.get_by_label("Password").fill(PASSWORD)
    expect(sheet.get_by_role("button", name="Restore")).not_to_have_attribute("aria-disabled", "true")


def test_a_slow_file_does_not_take_the_place_of_the_one_chosen_after_it(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/maintenance")
    text = page.request.post(f"{server.url}/api/backup", headers=HEADERS, data={"password": PASSWORD}).json()["text"]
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
    assert sent.value.post_data_json["text"] == text  # the file the sheet names is the one restored


def with_fallback(tmp_path) -> dict:
    """Harbor Lights on Apple TV+, falling back to Disney+, which no series has as its own."""
    config = configured(tmp_path)
    config["series"][900001]["fallback"] = {
        "service": "DSNP",
        "title": "https://www.disneyplus.com/series/harbor-lights",
    }
    return config


def test_a_service_used_only_as_a_fallback_has_its_card(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "services", with_fallback(tmp_path))
    expect(page.get_by_role("region", name="Disney+").get_by_role("button", name="Sign In")).to_be_visible()


def test_services_show_while_the_cookies_folder_is_unseen(downstream, tmp_path, page: Page):
    """When the cookies folder cannot be resolved, the rest of the Services screen still works."""
    from downstream.downloader.core.api.errors import EngineError
    from downstream.downloader.core.remote_protocol import APIErrorCode

    config = configured(tmp_path)
    del config["settings"]["cookies_dir"], config["settings"]["downloader_config_dir"]
    server = downstream(config)
    server.web.cookies_folder = lambda: (_ for _ in ()).throw(
        EngineError(APIErrorCode.SERVICE_UNAVAILABLE, "Cookies folder is not mounted")
    )
    server.log_in(page)
    page.goto(f"{server.url}/#/services")
    apple = page.get_by_role("region", name="Apple TV+")
    expect(apple.get_by_role("button", name="Sign In")).to_be_visible()
    expect(page.get_by_role("button", name="Check All")).not_to_have_attribute("aria-disabled", "true")
    apple.get_by_role("button", name="Add Cookies").click()
    unseen = page.request.get(f"{server.url}/api/cookies").json()["error"]
    expect(on_screen(page.get_by_role("dialog"), unseen)).to_be_visible()


def test_a_cookie_file_that_cannot_be_read_is_shown_as_such(downstream, tmp_path, page: Page):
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


def test_check_all_holds_from_the_press_and_shows_what_it_found(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "services")
    started = []
    page.on(
        "request",
        lambda r: started.append(r) if r.method == "POST" and r.url.endswith("/api/service-checks") else None,
    )
    check = page.get_by_role("button", name="Check All")
    check.dblclick()
    server.downloader.proxy_refused = datetime.now(timezone.utc).isoformat()  # found by the check
    expect(page.get_by_role("region", name="Apple TV+").get_by_text("Passed")).to_be_visible(timeout=10_000)
    expect(on_screen(page, "Downloader Refused Its Proxies")).to_be_visible()
    assert len(started) == 1
    expect(page.get_by_role("main").get_by_role("alert")).to_have_text("")


def test_a_failed_poll_keeps_the_check_running(downstream, tmp_path, page: Page):
    gets = []

    def checks(route):
        if route.request.method == "POST":
            return route.fulfill(json={"running": True, "services": {}})
        gets.append(route)
        if len(gets) == 2:
            return route.fulfill(status=503, content_type="text/plain", body="DownStream is restarting")
        route.fulfill(json={"running": len(gets) == 3, "services": {}})

    page.route(re.compile(r"/api/service-checks$"), checks)
    visit(downstream, tmp_path, page, "services")
    page.get_by_role("button", name="Check All").click()
    for _ in range(80):  # the failed poll, then the one after it
        if len(gets) >= 3:
            break
        page.wait_for_timeout(100)
    expect(page.get_by_role("button", name="Checking")).to_have_attribute("aria-busy", "true")
    expect(page.get_by_role("button", name="Check All")).not_to_have_attribute(
        "aria-disabled", "true", timeout=5_000
    )  # ended


def answered_with(server, authentication: dict) -> None:
    """The fake Downloader's sign-in, its answer leading to this state of its session."""
    server.downloader.session_answer_override = authentication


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
    expect(sheet.get_by_role("alert")).to_have_text("Authentication rejected", timeout=5_000)  # the server's reason
    sheet.get_by_role("button", name="Done").click()
    expect(sheet).to_be_hidden()
    expect(apple.get_by_role("button", name="Sign In")).to_be_focused()


def test_a_sign_in_that_fails_says_why_on_a_poll_that_crossed_the_answer(downstream, tmp_path, page: Page):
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
    page.get_by_role("region", name="Apple TV+").get_by_role("button", name="Sign In").click()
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
    expect(sheet.get_by_role("alert")).to_have_text("Authentication rejected", timeout=5_000)  # the server says it once


def test_a_sign_in_that_goes_on_after_an_answer_can_still_be_cancelled(downstream, tmp_path, page: Page):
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
    wait_until(lambda: not server.downloader.sessions, 15)  # Esc ended it on the server too
    expect(apple.get_by_role("button", name="Sign In")).to_be_focused()


def test_the_same_question_again_can_be_answered_again_or_cancelled(downstream, tmp_path, page: Page):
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
    wait_until(lambda: server.downloader.answers == ["000000"])
    expect(sheet.get_by_label(SIGN_IN_PROMPT)).to_have_value("", timeout=5_000)  # asked again
    expect(sheet.get_by_role("button", name="Send")).not_to_have_attribute("aria-busy", "true")
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    wait_until(lambda: not server.downloader.sessions, 15)  # Esc ended it on the server too
    expect(apple.get_by_role("button", name="Sign In")).to_be_focused()


def test_one_sign_in_at_a_time(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "services", with_fallback(tmp_path))
    disney = page.get_by_role("region", name="Disney+").get_by_role("button", name="Sign In")
    expect(disney).not_to_have_attribute("aria-disabled", "true")
    page.get_by_role("region", name="Apple TV+").get_by_role("button", name="Sign In").click()
    expect(disney).to_have_attribute("aria-disabled", "true")
    page.get_by_role("dialog").get_by_role("button", name="Cancel").click()
    wait_until(lambda: not server.downloader.sessions, 15)
    expect(disney).not_to_have_attribute("aria-disabled", "true")


def test_an_ended_sign_in_is_not_waiting(downstream, tmp_path, page: Page):
    page.route(
        re.compile(r"/api/busy$"),
        lambda route: route.fulfill(
            json={
                "authentication_setups": [{"service": "ATVP", "backend": "", "state": "authenticated"}],
                "approvals": [],
            }
        ),
    )
    visit(downstream, tmp_path, page, "services")
    expect(page.get_by_role("region", name="Apple TV+").get_by_role("button", name="Sign In")).to_be_visible()
    expect(on_screen(page, "Sign-in waiting for you")).to_have_count(0)


def test_a_redraw_keeps_focus_on_the_screen_and_leaves_it_elsewhere(downstream, tmp_path, page: Page):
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
    add = page.get_by_role("region", name="Apple TV+").get_by_role("button", name="Add Cookies")
    library = page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).first
    expect(add).to_be_visible()  # loaded, with no check running
    # a button the redraw takes away leaves focus on the heading; a link outside the screen keeps it
    for focused, kept in (
        (add, page.get_by_role("heading", name="Services", exact=True)),
        (library, library),
    ):
        running.append(True)
        with page.expect_request(
            lambda r: r.method == "GET" and r.url.endswith("/api/service-checks")
        ):  # the first poll
            page.get_by_role("button", name="Check All").click()
        focused.focus()
        running.clear()
        expect(page.locator("[data-checkall]")).to_have_text("Check All", timeout=5_000)  # drawn again
        expect(kept).to_be_focused()


def test_leaving_the_screen_ends_its_sign_in_and_loads_nothing_more(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "services")
    errors = []
    page.on("pageerror", lambda error: errors.append(error))
    page.get_by_role("region", name="Apple TV+").get_by_role("button", name="Sign In").click()
    expect(page.get_by_role("dialog").get_by_label(SIGN_IN_PROMPT)).to_be_visible()
    after = []
    page.evaluate(
        "() => { location.hash = '#/settings/connections'; }"
    )  # Back, or an address typed: the open sheet holds the page
    heading = page.get_by_role("heading", name="Connections")
    expect(heading).to_be_visible()  # Services has been left
    page.on(
        "request",
        lambda r: after.append(r.url) if re.search(r"/api/(cookies|service-checks|busy|status\?auth)", r.url) else None,
    )
    expect(page.locator("form.settings")).to_be_visible()
    heading.focus()  # where a person is when the sign-in they left ends
    wait_until(lambda: not server.downloader.sessions, 15)
    page.wait_for_timeout(1500)  # a poll's wait and more
    assert after == [] and errors == []
    expect(heading).to_be_focused()


def test_a_refused_cancel_says_why(downstream, tmp_path, page: Page):
    page.route(
        re.compile(r"/api/downloader/authentication/ATVP$"),
        lambda route: (
            route.fulfill(status=502, content_type="text/plain", body="Downloader did not answer")
            if route.request.method == "DELETE"
            else route.fallback()
        ),
    )
    server = visit(downstream, tmp_path, page, "services")
    page.get_by_role("region", name="Apple TV+").get_by_role("button", name="Sign In").click()
    expect(page.get_by_role("dialog").get_by_label(SIGN_IN_PROMPT)).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.get_by_role("main").get_by_role("alert")).to_have_text("Downloader did not answer")
    page.unroute(re.compile(r"/api/downloader/authentication/ATVP$"))
    page.request.delete(f"{server.url}/api/downloader/authentication/ATVP", headers=HEADERS)


def test_what_services_did_is_heard_and_focus_returns(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "services")
    page.reload()
    apple = page.get_by_role("region", name="Apple TV+")
    apple.get_by_role("button", name="Add Cookies").click()
    page.get_by_role("dialog").get_by_label("Cookies").fill(".tv.apple.com\tTRUE\t/\tTRUE\t2000000000\tsession\tbeta\n")
    page.get_by_role("dialog").get_by_role("button", name="Save").click()
    expect(live(page)).to_have_text("Cookies saved")
    expect(apple.get_by_role("button", name="Add Cookies")).to_be_focused()
    apple.get_by_role("button", name=re.compile("Delete Cookies")).click()
    page.get_by_role("alertdialog").get_by_role("button", name="Delete").click()
    expect(live(page)).to_have_text("Cookies deleted")
    expect(page.get_by_role("heading", name="Services", exact=True)).to_be_focused()  # its row is gone
    apple.get_by_role("button", name="Sign In").click()
    page.get_by_role("dialog").get_by_label(SIGN_IN_PROMPT).fill("654321")
    page.get_by_role("dialog").get_by_role("button", name="Send").click()
    expect(live(page)).to_have_text("Signed in", timeout=5_000)
    expect(apple.get_by_role("button", name="Sign In")).to_be_focused()


def test_download_options_explicit_empty_controls_and_legacy_blank_strings(downstream, tmp_path, page: Page):
    cfg = configured(tmp_path)
    cfg["defaults"] = {
        "--quality": "1080",
        "--range-priority": "",  # legacy blank string must display as inherit, not explicit clear
        "--vcodec-priority": "hevc,avc,other",
        "--acodec-priority": " , ",  # legacy comma-only priority must initialize as explicit clear
    }
    server = visit(downstream, tmp_path, page, "settings/options", cfg)
    global_sec = page.get_by_role("region", name="Global Defaults")
    svc_sec = page.get_by_role("region", name="Per-Service Options")

    expect(global_sec.get_by_label("Range Priority", exact=True)).to_have_value("inherit")
    expect(global_sec.get_by_label("Range Priority value")).to_be_hidden()
    expect(global_sec.get_by_label("Video Codec Priority value")).to_have_value("H.265, H.264, Other")
    expect(global_sec.get_by_label("Audio Codec Priority", exact=True)).to_have_value("clear")
    expect(global_sec.get_by_label("Download Options (--flag value, one per line)")).to_have_value("--quality 1080")
    assert_accessible(page)

    # Custom mode with an empty or comma-only value refuses save cleanly instead of clearing inherited defaults.
    global_sec.get_by_label("Subtitle Track Template", exact=True).select_option("custom")
    expect(global_sec.get_by_label("Subtitle Track Template value")).to_be_visible()
    page.get_by_role("button", name="Save").click()
    expect(page.get_by_role("alert")).to_contain_text("Subtitle Track Template needs a value")
    global_sec.get_by_label("Subtitle Track Template", exact=True).select_option("inherit")
    global_sec.get_by_label("Range Priority", exact=True).select_option("custom")
    global_sec.get_by_label("Range Priority value").fill(" , ")
    page.get_by_role("button", name="Save").click()
    expect(page.get_by_role("alert")).to_contain_text("Range Priority needs a value")
    global_sec.get_by_label("Range Priority", exact=True).select_option("inherit")

    # Pasting a managed flag into the freeform textarea is refused with guidance toward its dedicated control.
    global_sec.get_by_label("Subtitle Track Template", exact=True).select_option("inherit")
    global_sec.get_by_label("Download Options (--flag value, one per line)").fill(
        "--quality 1080\n--range-priority DV,SDR"
    )
    page.get_by_role("button", name="Save").click()
    expect(page.get_by_role("alert")).to_contain_text(
        "Use the Range Priority control instead of typing --range-priority"
    )
    global_sec.get_by_label("Download Options (--flag value, one per line)").fill("--quality 1080")
    global_sec.get_by_label("Subtitle Track Template", exact=True).select_option("custom")

    # Save explicit clear + custom across global defaults and per-service options.
    global_sec.get_by_label("Range Priority", exact=True).select_option("clear")
    global_sec.get_by_label("Subtitle Track Template value").fill("{name} [{variant}]")
    svc_sec.get_by_label("Service", exact=True).select_option("ATVP")
    expect(svc_sec.get_by_label("Subtitle Track Template", exact=True)).to_have_value("inherit")
    svc_sec.get_by_label("Subtitle Track Template", exact=True).select_option("clear")
    svc_sec.get_by_label("Video Codec Priority", exact=True).select_option("custom")
    video_priority = svc_sec.get_by_label("Video Codec Priority value")
    expect(video_priority).to_have_attribute("placeholder", "H.265, H.264, Other")
    video_priority.fill("H.265, H.264")
    svc_sec.get_by_label("Audio Codec Priority", exact=True).select_option("custom")
    audio_priority = svc_sec.get_by_label("Audio Codec Priority value")
    expect(audio_priority).to_have_attribute("placeholder", "Atmos, Dolby Digital+, Dolby Digital, AAC")
    audio_priority.fill("Atmos, Dolby Digital+, Dolby Digital, AAC")
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["defaults"].get("--range-priority") == {"clear": True})

    saved = server.config()
    assert saved["defaults"] == {
        "--quality": "1080",
        "--vcodec-priority": "HEVC,AVC,OTHER",
        "--acodec-priority": {"clear": True},
        "--range-priority": {"clear": True},
        "--sub-track-name-template": "{name} [{variant}]",
    }
    assert saved["service_defaults"]["ATVP"]["options"] == {
        "--sub-track-name-template": {"clear": True},
        "--vcodec-priority": "HEVC,AVC",
        "--acodec-priority": "ATMOS,EC3,AC3,AAC",
    }

    # Reload confirms explicit clear round-trips cleanly without leaking [object Object] into the textarea.
    page.reload()
    expect(global_sec.get_by_label("Range Priority", exact=True)).to_have_value("clear")
    expect(global_sec.get_by_label("Subtitle Track Template", exact=True)).to_have_value("custom")
    expect(global_sec.get_by_label("Subtitle Track Template value")).to_have_value("{name} [{variant}]")
    expect(global_sec.get_by_label("Download Options (--flag value, one per line)")).to_have_value("--quality 1080")
    svc_sec.get_by_label("Service", exact=True).select_option("ATVP")
    expect(svc_sec.get_by_label("Subtitle Track Template", exact=True)).to_have_value("clear")
    expect(svc_sec.get_by_label("Video Codec Priority", exact=True)).to_have_value("custom")
    expect(video_priority).to_have_value("H.265, H.264")
    expect(audio_priority).to_have_value("Atmos, Dolby Digital+, Dolby Digital, AAC")
    assert_accessible(page)

    # Switching back to Inherit default removes the override on save.
    global_sec.get_by_label("Range Priority", exact=True).select_option("inherit")
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: "--range-priority" not in server.config()["defaults"])

    # Per-series Settings sheet also supports explicit clear and round-trips cleanly.
    page.goto(f"{server.url}/#/series/900001")
    page.get_by_role("button", name="Settings").click()
    sheet = page.get_by_role("dialog")
    sheet.get_by_text("Download Options", exact=True).click()
    expect(sheet.get_by_label("Audio Codec Priority value")).to_have_attribute(
        "placeholder", "Atmos, Dolby Digital+, Dolby Digital, AAC"
    )
    expect(sheet.get_by_label("Range Priority", exact=True)).to_have_value("inherit")
    sheet.get_by_label("Range Priority", exact=True).select_option("clear")
    sheet.get_by_role("button", name="Save").click()
    expect(sheet).to_be_hidden()
    wait_until(lambda: server.config()["series"][900001]["options"].get("--range-priority") == {"clear": True})
    page.get_by_role("button", name="Settings").click()
    sheet.get_by_text("Download Options", exact=True).click()
    expect(page.get_by_role("dialog").get_by_label("Range Priority", exact=True)).to_have_value("clear")
    expect(page.get_by_role("dialog").get_by_label("Download Options (--flag value)")).to_have_value("")
    page.wait_for_function(
        "() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"
    )  # faded in
    assert_accessible(page)


def test_job_options_blocks_editing_when_option_metadata_fails(downstream, tmp_path, page: Page):
    import json

    server = downstream(configured(tmp_path))
    server.log_in(page)
    live_card = {
        "id": "20261205-100000-000000-900001-S01E03",
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": "S01E03",
        "title": "Episode 3",
        "service": "ATVP",
        "episodeId": 1003,
        "batch": "job-ee",
        "outcome": "running",
        "step": "downloading",
        "started": datetime.now(timezone.utc).isoformat(),
    }
    page.route(
        re.compile(r"/api/runs/live$"),
        lambda route: route.fulfill(body=f"data: {json.dumps([live_card])}\n\n", content_type="text/event-stream"),
    )
    page.route(re.compile(r"/api/runs(\?.*)?$"), lambda route: route.fulfill(json=[live_card]))
    page.route(re.compile(r"/api/leftovers$"), lambda route: route.fulfill(json={"items": [], "days": 7}))
    page.route(re.compile(r"/api/log$"), lambda route: route.fulfill(json={"running": False, "updated": None}))
    saved_job_opts = []
    page.route(
        re.compile(r"/api/jobs/job-ee/options$"),
        lambda route: (
            (saved_job_opts.append(route.request.post_data_json), route.fulfill(json=route.request.post_data_json))
            if route.request.method == "POST"
            else route.fulfill(json={"options": {"--range-priority": {"clear": True}}, "service_options": {}})
        ),
    )
    page.route(
        re.compile(r"/api/ui/config$"),
        lambda route: route.fulfill(status=500, content_type="text/plain", body="config down"),
    )
    page.route(
        re.compile(r"/api/state$"),
        lambda route: route.fulfill(status=500, content_type="text/plain", body="state down"),
    )
    page.goto(f"{server.url}/#/downloads")
    page.get_by_role("button", name=re.compile(r"^Options")).first.click()
    expect(on_screen(page, "Can’t load download option definitions. Try again.")).to_be_visible()
    expect(page.get_by_role("dialog")).to_have_count(0)

    # Once option metadata recovers, retrying Options clears the stale error, opens with the saved clear,
    # and submits explicit-empty controls through collectOpts.
    page.unroute(re.compile(r"/api/ui/config$"))
    page.get_by_role("button", name=re.compile(r"^Options")).first.click()
    sheet = page.get_by_role("dialog")
    expect(sheet.get_by_label("Range Priority", exact=True)).to_have_value("clear")
    sheet.get_by_label("Subtitle Track Template", exact=True).select_option("custom")
    sheet.get_by_label("Subtitle Track Template value").fill("{name}")
    sheet.get_by_role("button", name="Save").click()
    expect(sheet).to_be_hidden()
    expect(on_screen(page, "Can’t load download option definitions. Try again.")).to_have_count(0)
    assert saved_job_opts == [
        {
            "service": "ATVP",
            "options": {
                "--range-priority": {"clear": True},
                "--sub-track-name-template": "{name}",
            },
            "service_options": {},
        }
    ]


def test_sonarr_instant_updates_sends_only_the_downstream_address(downstream, tmp_path, screen):
    screen.route(re.compile(r"/api/sonarr/connect$"), lambda route: route.fulfill(json={"ok": True}))
    visit(downstream, tmp_path, screen, "settings/connections")
    sonarr = screen.get_by_role("region", name="Sonarr")
    expect(sonarr.get_by_label("Sonarr URL", exact=True)).to_be_visible()
    expect(sonarr.get_by_label("Instance Name")).to_have_count(0)
    expect(screen.get_by_role("button", name="Add Sonarr Instance")).to_have_count(0)
    screen.get_by_role("button", name="Set Up Instant Updates").click()
    dialog = screen.get_by_role("dialog")
    expect(dialog.get_by_role("combobox")).to_have_count(0)
    dialog.get_by_label("DownStream Address").fill("https://downloads.example.test")
    dialog.evaluate("d => Promise.all(d.getAnimations({ subtree: true }).map(a => a.finished))")
    assert_accessible(screen)
    with screen.expect_request(re.compile(r"/api/sonarr/connect$")) as sent:
        dialog.get_by_role("button", name="Connect", exact=True).click()
    assert sent.value.post_data_json == {"url": "https://downloads.example.test"}
    expect(dialog).to_have_count(0)


def test_movies_follows_the_last_saved_radarr_url_in_settings(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 480})
    visit(downstream, tmp_path, page, "series")
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    nav = page.get_by_role("navigation", name="DownStream")
    settings = nav.get_by_role("link", name="Settings")
    library = nav.get_by_role("link", name="Library")
    movies_tab = page.get_by_role("button", name="Movies", exact=True)
    expect(movies_tab).to_be_hidden()
    settings.click()
    page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b")).click()
    radarr = page.get_by_role("region", name="Radarr")
    url = radarr.get_by_label("URL")
    save = page.get_by_role("button", name="Save", exact=True)
    url.fill(RADARR_URL)
    radarr.get_by_label("API Key").fill(RADARR_KEY)
    radarr.get_by_role("button", name="Test").click()
    expect(radarr.get_by_text("Connected · 5.14.0")).to_be_visible()
    visits = []
    page.on("framenavigated", lambda frame: visits.append(frame.url))

    save.click()
    expect(save).to_be_disabled()
    expect(settings).to_have_attribute("aria-current", "page")
    expect(settings).to_be_in_viewport(ratio=1)
    assert not visits
    library.click()
    expect(movies_tab).to_be_visible()

    settings.click()
    page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b")).click()
    visits.clear()
    url.fill("")
    sonarr = page.get_by_role("region", name="Sonarr").get_by_label("URL")
    sonarr.fill("http://sonarr.elsewhere.test:8989")
    save.click()
    expect(on_screen(page, "A new Sonarr URL needs its API key too")).to_be_visible()
    expect(settings).to_be_in_viewport(ratio=1)

    sonarr.fill(SONARR_URL)
    save.click()
    expect(save).to_be_disabled()
    expect(settings).to_be_in_viewport(ratio=1)
    assert not visits
    library.click()
    expect(movies_tab).to_be_hidden()


def test_movies_stays_visible_when_series_answers_after_the_radarr_save(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 480})
    held = []
    page.route("**/api/state", lambda route: held.append((route, route.fetch())))
    visit(downstream, tmp_path, page, "settings/connections")
    radarr = page.get_by_role("region", name="Radarr")
    radarr.get_by_label("URL").fill(RADARR_URL)
    radarr.get_by_label("API Key").fill(RADARR_KEY)
    save = page.get_by_role("button", name="Save", exact=True)
    save.click()
    expect(save).to_be_disabled()
    nav = page.get_by_role("navigation", name="DownStream")

    route, response = held[0]
    route.fulfill(response=response)
    page.unroute("**/api/state")
    nav.get_by_role("link", name="Library").click()
    expect(page.get_by_role("button", name="Movies", exact=True)).to_be_visible()
    expect(nav.get_by_role("link", name="Settings")).to_be_in_viewport(ratio=1)


def test_saving_a_radarr_draft_from_the_settings_index_shows_movies(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 480})
    visit(downstream, tmp_path, page, "settings/connections")
    nav = page.get_by_role("navigation", name="DownStream")
    radarr = page.get_by_role("region", name="Radarr")
    radarr.get_by_label("URL").fill(RADARR_URL)
    radarr.get_by_label("API Key").fill(RADARR_KEY)
    page.get_by_role("main").get_by_role("link", name="Settings", exact=True).click()
    expect(page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections"))).to_contain_text("Unsaved")
    nav.get_by_role("link", name="Library").click()
    page.get_by_role("dialog").get_by_role("button", name="Save Changes").click()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Movies", exact=True)).to_be_visible()


def test_a_late_save_does_not_bring_movies_back_after_removing_radarr(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 480})
    held = hold_saves(page)
    visit(downstream, tmp_path, page, "settings/connections")
    main = page.get_by_role("main")
    radarr = main.get_by_role("region", name="Radarr")
    url = radarr.get_by_label("URL")
    url.fill(RADARR_URL)
    radarr.get_by_label("API Key").fill(RADARR_KEY)
    save = page.get_by_role("button", name="Save", exact=True)
    save.click()
    first = held_one(page, held)
    response = first.fetch()

    main.get_by_role("link", name="Settings", exact=True).click()
    main.get_by_role("link", name=re.compile(r"^Connections")).click()
    expect(url).to_have_value(RADARR_URL)
    url.fill("")
    save.click()
    expect(save).to_be_disabled()
    with page.expect_request_finished(lambda request: request == first.request):
        first.fulfill(response=response)
    expect(url).to_have_value("")
    page.get_by_role("navigation").get_by_role("link", name="Library").click()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Movies", exact=True)).to_be_hidden()


def test_radarr_is_tested_and_saved_in_settings_without_its_key_coming_back(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/connections")  # beside Sonarr (#196)
    radarr = page.get_by_role("region", name="Radarr")
    radarr.get_by_label("URL").fill("http://radarr-down.test:7878")
    radarr.get_by_label("API Key").fill(RADARR_KEY)
    radarr.get_by_role("button", name="Test").click()
    expect(radarr.get_by_text("Can't reach Radarr")).to_be_visible()  # no answer at that address
    radarr.get_by_label("URL").fill(RADARR_URL)
    radarr.get_by_label("API Key").fill("not-the-radarr-key")
    radarr.get_by_role("button", name="Test").click()
    expect(radarr.get_by_text("Radarr refused the API key")).to_be_visible()
    radarr.get_by_label("API Key").fill(RADARR_KEY)
    radarr.get_by_role("button", name="Test").click()
    expect(radarr.get_by_text("Connected · 5.14.0")).to_be_visible()
    radarr.get_by_label("Downloads Folder").fill("/movies/downloads")
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: server.config()["settings"].get("radarr_api_key") == RADARR_KEY)
    saved = server.config()["settings"]
    assert (saved["radarr_url"], saved["radarr_downloads"]) == (RADARR_URL, "/movies/downloads")
    shown = page.request.get(f"{server.url}/api/ui/config", headers=HEADERS)
    assert RADARR_KEY not in shown.text() and shown.json()["config"]["settings"]["radarr_api_key_set"] is True
    page.reload()
    radarr = page.get_by_role("region", name="Radarr")
    expect(radarr.get_by_label("URL")).to_have_value(RADARR_URL)
    expect(radarr.get_by_label("API Key")).to_have_value("")  # saved: the field shows only that a key is set
    expect(radarr.get_by_label("API Key")).to_have_attribute("placeholder", "••••••••••")
    radarr.get_by_role("button", name="Test").click()  # the saved key, for the address it was saved with
    expect(radarr.get_by_text("Connected · 5.14.0")).to_be_visible()
    radarr.get_by_label("URL").fill("http://radarr-elsewhere.test:7878")
    radarr.get_by_role("button", name="Test").click()  # never the saved key to another address
    expect(radarr.get_by_text("Enter the API key to test this Radarr")).to_be_visible()
    assert_accessible(page)


def test_leaving_settings_with_proxy_auth_asks_password_and_error_keeps_anchor(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/account")
    page.get_by_label("Reverse-Proxy Auth Header").fill("X-Auth-User")
    page.get_by_label("Trusted Proxy CIDRs").fill("127.0.0.1/32")
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_label("Password")).to_be_visible()
    expect(dialog.get_by_role("button", name="Save Changes")).to_be_disabled()
    dialog.get_by_label("Password").fill("wrong-password")
    dialog.get_by_role("button", name="Save Changes").click()
    expect(on_screen(dialog, "Wrong password")).to_be_visible()
    dialog.get_by_role("button", name="Continue Editing").click()
    expect(dialog).to_have_count(0)
    expect(page.get_by_role("main").get_by_text("Wrong password")).to_have_count(0)

    # A second non-Settings hash change while the leave prompt is open keeps Save Changes/Discard working
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).click()
    page.evaluate("location.hash = '#/downloads'")
    expect(dialog.get_by_label("Password")).to_be_visible()
    dialog.get_by_label("Password").fill(PASSWORD)
    dialog.get_by_role("button", name="Save Changes").click()
    expect(page.get_by_role("heading", name="Downloads", exact=True)).to_be_visible()
    assert server.config()["settings"]["proxy_auth_header"] == "X-Auth-User"

    # A 400 validation failure from the leave sheet anchors the refusal on the field when returning to edit
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Settings\b")).click()
    page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b")).click()
    url = page.get_by_role("region", name="Sonarr").get_by_label("URL")
    url.fill("http://sonarr.elsewhere.test:8989")
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Library\b")).click()
    dialog.get_by_role("button", name="Save Changes").click()
    expect(on_screen(dialog, "A new Sonarr URL needs its API key too")).to_be_visible()
    dialog.get_by_role("button", name="Continue Editing").click()
    expect(dialog).to_have_count(0)
    expect(url).to_have_attribute("aria-invalid", "true")
    expect(
        on_screen(page.get_by_role("region", name="Sonarr"), "A new Sonarr URL needs its API key too")
    ).to_be_visible()

    # Signing out clears unsaved drafts and beforeunload so the next login starts clean
    page.get_by_role("main").get_by_role("link", name="Settings", exact=True).click()
    page.get_by_role("main").get_by_role("link", name=re.compile(r"^Account\b")).click()
    sign_out_from_account(page)
    expect(page.get_by_role("button", name="Sign In")).to_be_visible()
    assert page.evaluate("() => dispatchEvent(new Event('beforeunload', { cancelable: true }))")
    page.get_by_label("Password").fill(PASSWORD)
    page.get_by_role("button", name="Sign In").click()
    page.get_by_role("main").get_by_role("link", name="Settings", exact=True).click()
    page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b")).click()
    expect(page.get_by_role("region", name="Sonarr").get_by_label("URL")).to_have_value(SONARR_URL)
    expect(page.get_by_role("button", name="Save")).to_be_disabled()


def test_cached_settings_keep_the_shell_and_edits_during_refresh(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings")
    connections = page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b"))
    expect(connections).to_be_visible()
    shell = page.evaluate_handle("() => [...document.querySelectorAll('.side, .top-utils, .tabbar, .scroll')]")
    main = page.locator("main").element_handle()
    held = []
    page.route("**/api/ui/config", lambda route: held.append(route), times=1)
    with page.expect_request("**/api/ui/config"):
        connections.click()
    route = held_one(page, held)
    cache = page.get_by_role("region", name="Downloader").get_by_label("Cache Folder")
    cache.fill("/srv/mine")
    assert page.evaluate("nodes => nodes.length === 4 && nodes.every(node => node.isConnected)", shell)
    assert not main.evaluate("element => element.isConnected")
    answer = route.fetch().json()
    answer["config"]["settings"]["cache_dir"] = "/srv/elsewhere"
    with page.expect_response("**/api/ui/config"):
        route.fulfill(json=answer)
    page.wait_for_timeout(200)
    expect(cache).to_have_value("/srv/mine")
    expect(cache).to_be_focused()

"""Downloader, its downstream.yaml and Backups (#463): the core path at a phone's width and a desktop's, then each state
and refusal as a person sees it. A refusal shows in the server's own words, so each test asks the server for them."""

import re

import pytest
import yaml
from playwright.sync_api import Page, expect

from beta_harness import (
    DASHBOARD_KEY,
    DAV_URL,
    DAV_USER,
    DAV_PASSWORD,
    HEADERS,
    LOG_LINE,
    PASSWORD,
    assert_accessible,
    configured,
    offsite,
    on_screen,
    save_config,
    tooled,
)

YAML_PATH = "downloader/downstream.yaml"


def visit(
    downstream,
    tmp_path,
    page: Page,
    path: str,
    *,
    tools: bool = True,
    backup: bool = False,
):
    server = downstream(configured(tmp_path), backup=configured(tmp_path) if backup else None)
    server.log_in(page)
    if tools:
        tooled(server)
    page.goto(f"{server.url}/#/{path}")
    return server


def password(page: Page, typed: str = PASSWORD, action: str = "Open") -> None:
    """The password typed in the open sheet and its action pressed; the right one closes the sheet, once it has answered."""
    sheet = page.get_by_role("dialog")
    sheet.get_by_label("Password").fill(typed)
    sheet.get_by_role("button", name=action).click()
    if typed == PASSWORD:
        closed(page)


def closed(page: Page) -> None:
    """The sheet has gone, not just begun to fade: what is checked next is the page."""
    expect(page.locator("dialog[open]")).to_have_count(0)
    page.wait_for_function(
        "() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"
    )  # faded out


def said(page: Page, server, path: str, body: dict | None = None) -> str:
    """What the server answers a refused request, word for word."""
    answer = page.request.post(f"{server.url}{path}", headers=HEADERS, data=body or {})
    assert not answer.ok, answer.status
    return answer.text()


def test_core_path_downloader_settings_and_backups(downstream, tmp_path, screen: Page):
    page = screen
    server = visit(downstream, tmp_path, page, "settings/downloader", backup=True)
    expect(page.get_by_role("heading", name="Downloader", level=1)).to_be_visible()
    expect(page.get_by_role("log", name="Downloader log")).to_contain_text(LOG_LINE)
    expect(page.get_by_role("button", name="Restart")).to_be_visible()  # embedded Engine supports Restart
    expect(page.get_by_role("progressbar", name="Harbor Lights S01E03")).to_be_visible()
    expect(on_screen(page, "dovi_tool")).to_be_visible()
    assert_accessible(page)
    page.get_by_role("button", name="Clear Temporary Files").click()
    expect(on_screen(page, "Freed 340.0 MB")).to_be_visible()  # also said, by the announcer
    assert server.downloader.maintenance == ["clear-temp"]
    page.get_by_role("button", name="Cancel Harbor Lights S01E03").click()
    expect(on_screen(page, "No Jobs")).to_be_visible()
    assert server.downloader.jobs["0f1e2d3c4b5a"]["status"] == "cancelled"

    expect(page.locator('a[href*="/downloader/yaml"]')).to_have_count(0)
    page.get_by_role("button", name="Advanced Settings").click()
    password(page, "wrong")
    expect(on_screen(page.get_by_role("dialog"), "Wrong password")).to_be_visible()
    password(page)
    secret = page.get_by_label("API Secret", exact=True)
    expect(secret).to_have_attribute("type", "password")
    expect(secret).to_have_value("x")
    expect(page.get_by_role("textbox", name="downstream.yaml")).to_have_count(0)
    assert_accessible(page)
    secret.fill("y")
    page.get_by_role("button", name="Add setting to Serve").click()
    sheet = page.get_by_role("dialog")
    sheet.get_by_label("Name").fill("remote_only")
    expect(sheet.get_by_label("Type")).to_have_value("Switch")
    sheet.get_by_role("button", name="Add", exact=True).click()
    page.get_by_role("switch", name="Remote Only").check()
    page.get_by_role("button", name="Save Settings").click()
    password(page, action="Save")
    expect(on_screen(page, "Saved. Restart Downloader")).to_be_visible()
    saved = yaml.safe_load((tmp_path / YAML_PATH).read_text())["serve"]
    assert saved["api_secret"] == "y"
    assert saved["remote_only"] is True
    assert saved["dashboard"]["key"] == DASHBOARD_KEY
    expect(secret).to_have_count(0)

    page.goto(f"{server.url}/#/settings/backups")
    expect(page.get_by_role("heading", name="Backups", level=1)).to_be_visible()
    expect(page.get_by_role("button", name=re.compile("^Download the backup of"))).to_be_visible()
    closed(page)
    assert_accessible(page)
    automatic = page.locator("form[data-auto]")
    automatic.get_by_label("Every").fill("7")
    automatic.get_by_role("button", name="Save").click()
    expect(automatic.get_by_role("button", name="Save")).to_be_disabled()
    assert server.config()["settings"]["backup_every_days"] == 7
    page.get_by_text("WebDAV", exact=True).click()
    page.get_by_label("Folder URL").fill(DAV_URL)
    page.get_by_label("User").fill(DAV_USER)
    page.get_by_label("Password", exact=True).fill(DAV_PASSWORD)
    page.get_by_label("Passphrase").fill("a long beta passphrase")
    page.get_by_role("button", name="Save and Send").click()
    expect(page.get_by_role("dialog", name="Save and Send a Backup")).to_be_visible()
    password(page, action="Save and Send")
    expect(on_screen(page, re.compile(r"^Sent "))).to_be_visible()
    assert len(server.sonarr.stored) == 1
    page.get_by_role("button", name=re.compile("^Download the backup of")).click()
    with page.expect_download() as download:
        password(page, action="Download")
    assert download.value.suggested_filename.startswith("downstream-")


def test_restart_is_refused_while_a_local_downloader_downloads(downstream, tmp_path, page: Page):
    """Restart is refused while the drain finds a download."""
    server = visit(downstream, tmp_path, page, "settings/downloader")
    server.downloader.draining = {"downloading": 1}
    page.reload()
    page.get_by_role("button", name="Restart").click()
    page.get_by_role("alertdialog", name="Restart Downloader?").get_by_role("button", name="Restart").click()
    words = said(page, server, "/api/downloader/restart")
    assert words == "Downloader is still downloading: restart it once it is done"
    expect(page.get_by_role("alert")).to_contain_text("Not Restarted")
    expect(page.get_by_role("alert")).to_contain_text(words)
    expect(page.get_by_role("alert")).to_be_focused()
    closed(page)
    assert_accessible(page)


def test_downloader_out_of_reach_and_a_log_it_cannot_give(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/downloader", tools=False)
    log_payload = page.request.get(f"{server.url}/api/downloader/log").json()
    assert "GET /api/download/jobs 200" in log_payload["log"]
    error = "downloader serve is unreachable at http://downloader.test:8786: Connection refused"
    page.route(
        re.compile(r"/api/status\?full=1$"),
        lambda route: route.fulfill(json={"downloader": {"ok": False, "error": error}}),
    )
    page.reload()
    expect(page.get_by_role("heading", name="Can’t Reach Downloader")).to_be_visible()
    expect(on_screen(page, error)).to_be_visible()
    page.unroute(re.compile(r"/api/status\?full=1$"))
    page.get_by_role("button", name="Try Again").click()
    expect(page.get_by_role("heading", name="Maintenance")).to_be_visible()


def test_upkeep_and_a_cache_refused_say_so_on_their_row(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/downloader")
    row = page.locator(".cell", has=page.get_by_role("button", name="Clear the Apple TV+ cache"))
    row.get_by_role("button").click()
    expect(row).to_contain_text("Apple TV+ is downloading: clear its cache once it is done")
    page.get_by_role("button", name="Clear Cache and Sign-Ins").click()
    page.get_by_role("alertdialog", name="Clear Downloader’s Cache?").get_by_role("button", name="Cancel").click()
    assert server.downloader.maintenance == []
    page.get_by_role("button", name="Refresh Service List").click()
    expect(on_screen(page, "Reloaded")).to_be_visible()
    assert server.downloader.maintenance == ["refresh-services"]
    expect(on_screen(page, "3 errors since serve started")).to_have_count(0)  # Disney+ is not in use here


def test_advanced_settings_refuse_invalid_edits_before_writing(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/downloader")
    path = tmp_path / YAML_PATH
    original = path.read_text()
    endpoint = f"{server.url}/api/downloader/config-file"
    opened = page.request.post(f"{endpoint}/fields", headers=HEADERS, data={"password": PASSWORD}).json()
    assert "text" not in opened
    fields = opened["fields"]
    assert fields["serve"]["api_secret"] == "x"
    fields["serve"]["history_limit"] = 0
    body = {"base": opened["base"], "fields": fields}
    assert page.request.post(f"{endpoint}/apply", headers=HEADERS, data=body).status == 403
    rejected = page.request.post(f"{endpoint}/apply", headers=HEADERS, data={**body, "password": PASSWORD})
    assert rejected.status == 400 and "history_limit" in rejected.text()
    del fields["serve"]["history_limit"]
    fields["directories"] = {"temp": "~downstream-nonexistent-user/temp"}
    rejected = page.request.post(f"{endpoint}/apply", headers=HEADERS, data={**body, "password": PASSWORD})
    assert rejected.status == 400
    assert path.read_text() == original
    assert not list((server.data / "downloader-yaml-history").glob("*.yaml"))


def test_advanced_settings_conflict_history_and_missing_file(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/downloader")
    path = tmp_path / YAML_PATH
    original = path.read_text() + "vault_timeout: 10.0  # seconds\n"
    path.write_text(original)
    advanced = page.get_by_role("button", name="Advanced Settings")
    advanced.click()
    password(page)
    save = page.get_by_role("button", name="Save Settings")
    save.click()
    password(page, action="Save")
    assert path.read_text() == original
    assert not list((server.data / "downloader-yaml-history").glob("*.yaml"))
    advanced.click()
    password(page)
    secret = page.get_by_label("API Secret", exact=True)
    secret.fill("new")
    path.write_text(original + "# changed elsewhere\n")
    save.click()
    password(page, action="Save")
    expect(page.get_by_role("alert")).to_contain_text("changed since")
    assert path.read_text() == original + "# changed elsewhere\n"
    expect(secret).to_have_value("new")
    page.get_by_role("button", name="Reload Settings").click()
    password(page)
    expect(secret).to_have_value("x")
    secret.fill("new")
    save.click()
    password(page, action="Save")
    assert "vault_timeout: 10.0" in path.read_text()
    assert "# changed elsewhere" in path.read_text()
    advanced.click()
    password(page)
    expect(secret).to_have_value("new")
    version = page.get_by_role("button", name=re.compile("^Open version"))
    version.click()
    password(page)
    expect(secret).to_have_value("x")
    assert "api_secret: new" in path.read_text()
    save.click()
    password(page, action="Save")
    assert path.read_text() == original + "# changed elsewhere\n"
    advanced.click()
    password(page)
    for kept in (server.data / "downloader-yaml-history").glob("*.yaml"):
        kept.unlink()
    version.first.click()
    password(page)
    expect(page.get_by_role("alert")).to_contain_text("no longer available")
    path.unlink()
    page.reload()
    expect(on_screen(page, "No downstream.yaml")).to_be_visible()


def test_advanced_settings_keeps_unsaved_downloader_changes(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings/downloader")
    tag = page.get_by_label("Group Tag", exact=True)
    tag.fill("Draft")
    page.get_by_role("button", name="Advanced Settings").click()
    expect(page.get_by_role("alert")).to_contain_text("Save your changes before opening Advanced Settings.")
    expect(tag).to_have_value("Draft")
    expect(page.get_by_role("dialog")).to_have_count(0)


@pytest.mark.parametrize(("initial", "expected"), [("mp4decrypt", "mp4decrypt"), ("null", "shaka")])
def test_advanced_settings_switches_to_per_service(downstream, tmp_path, page: Page, initial, expected):
    visit(downstream, tmp_path, page, "settings/downloader")
    path = tmp_path / YAML_PATH
    path.write_text(path.read_text() + f"decryption: {initial}\n")
    page.reload()
    page.get_by_role("button", name="Advanced Settings").click()
    password(page)
    page.get_by_label("Decryption", exact=True).select_option(label="Per Service")
    page.get_by_role("button", name="Save Settings").click()
    password(page, action="Save")
    assert yaml.safe_load(path.read_text())["decryption"] == {"default": expected}


def test_advanced_settings_removes_the_selected_list_item(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings/downloader")
    path = tmp_path / YAML_PATH
    path.write_text(
        path.read_text() + "extras:\n  - name: remove\n  - name: keep\n    created: 2026-12-10\n"
        "    rules: {yes: first, false: second}\n"
    )
    expected = yaml.safe_load(path.read_text())["extras"][1]
    page.get_by_role("button", name="Advanced Settings").click()
    password(page)
    page.get_by_role("button", name="Remove Extras item 1").click()
    page.get_by_role("group", name="Extras item 1").get_by_label("Name", exact=True).fill("edited")
    page.get_by_role("button", name="Save Settings").click()
    password(page, action="Save")
    assert yaml.safe_load(path.read_text())["extras"] == [{**expected, "name": "edited"}]


def test_cancelling_the_password_keeps_downloader_settings(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings/downloader")
    page.get_by_role("button", name="Advanced Settings").click()
    page.get_by_role("dialog").get_by_role("button", name="Cancel").click()
    expect(page.get_by_label("Group Tag", exact=True)).to_be_visible()
    expect(page.get_by_label("API Secret", exact=True)).to_have_count(0)


def test_backups_refusals_a_failed_send_and_none_saved(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/backups", tools=False)
    expect(on_screen(page, "No Backups Yet")).to_be_visible()
    assert_accessible(page)
    page.get_by_text("WebDAV", exact=True).click()
    page.get_by_label("Folder URL").fill(DAV_URL)
    page.get_by_label("Passphrase").fill("too short")
    page.get_by_role("button", name="Save and Send").click()
    password(page, action="Save and Send")
    words = offsite(page, server, backup_passphrase="too short").text()
    expect(page.get_by_role("alert")).to_contain_text(words)
    expect(page.get_by_label("Folder URL")).to_have_value(DAV_URL)  # what was typed stays to put right

    assert offsite(page, server, backup_remote_secret="wrong").ok  # saved, but the folder refuses it: the send failed
    page.reload()
    expect(on_screen(page, re.compile(r"^Failed "))).to_be_visible()
    page.get_by_role("button", name="Send a Backup Now").click()
    password(page, action="Send")
    expect(
        on_screen(page, re.compile(r"^Failed "))
    ).to_be_visible()  # sent again, with the saved password: still refused
    assert not server.sonarr.stored

    settings = page.request.get(f"{server.url}/api/state").json()["config"]["settings"]
    assert save_config(page, server.url, {"settings": {**settings, "backup_keep": 9}}).ok  # changed elsewhere
    page.get_by_label("Keep").fill("5")
    page.locator("form[data-auto]").get_by_role("button", name="Save").click()
    expect(page.get_by_role("alert")).to_contain_text("changed elsewhere")
    expect(page.get_by_role("button", name="Reload")).to_be_visible()


def test_an_answer_after_leaving_draws_nothing(downstream, tmp_path, page: Page):
    held = []
    page.route(re.compile(r"/api/status\?full=1$"), lambda route: held.append(route))
    server = visit(downstream, tmp_path, page, "settings/downloader")
    expect(on_screen(page, "Checking Downloader")).to_be_attached()
    page.goto(f"{server.url}/#/settings/backups")
    expect(page.get_by_role("heading", name="Backups", level=1)).to_be_visible()
    held[0].continue_()
    page.wait_for_timeout(300)
    expect(page.get_by_role("heading", name="Backups", level=1)).to_be_visible()
    expect(page.get_by_role("heading", name="Maintenance")).to_have_count(0)


def test_saved_backups_download_while_sonarr_is_down(downstream, tmp_path, page: Page):
    page.route(
        re.compile(r"/api/state$"),
        lambda route: route.fulfill(status=502, content_type="text/plain", body="Sonarr is unreachable"),
    )
    visit(downstream, tmp_path, page, "settings/backups", tools=False, backup=True)
    page.get_by_role("button", name=re.compile("^Download the backup of")).click()
    with page.expect_download() as download:
        password(page, action="Download")
    assert download.value.suggested_filename.startswith("downstream-")


def test_an_offsite_save_keeps_the_schedule_being_edited(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/backups", tools=False)
    automatic = page.locator("form[data-auto]")
    automatic.get_by_label("Every").fill("14")
    page.get_by_text("WebDAV", exact=True).click()
    page.get_by_label("Folder URL").fill(DAV_URL)
    page.get_by_label("User").fill(DAV_USER)
    page.get_by_label("Password", exact=True).fill(DAV_PASSWORD)
    page.get_by_label("Passphrase").fill("a long beta passphrase")
    page.get_by_role("button", name="Save and Send").click()
    password(page, action="Save and Send")
    expect(on_screen(page, re.compile(r"^Sent "))).to_be_visible()
    expect(automatic.get_by_label("Every")).to_have_value("14")  # not saved yet, and not lost
    expect(automatic.get_by_role("button", name="Save")).to_be_enabled()
    assert server.config()["settings"].get("backup_every_days") != 14


def test_a_number_that_is_not_whole_is_not_saved(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/backups", tools=False)
    automatic = page.locator("form[data-auto]")
    before = server.config()["settings"].get("backup_keep")
    automatic.get_by_label("Keep").fill("3.5")
    automatic.get_by_role("button", name="Save").click()
    expect(page.get_by_role("alert")).to_contain_text("Keep takes a whole number from 1 to 365.")
    assert server.config()["settings"].get("backup_keep") == before
    automatic.get_by_label("Every").fill("7")
    automatic.get_by_label("Keep").fill("5")
    automatic.get_by_role("button", name="Save").click()
    expect(automatic.get_by_role("button", name="Save")).to_be_disabled()
    automatic.get_by_label("Every").fill("")
    automatic.get_by_label("Every").press_sequentially("-")  # unfinished: the browser gives it as empty, which is Never
    automatic.get_by_role("button", name="Save").click()
    expect(page.get_by_role("alert")).to_contain_text("Every takes a whole number from 0 to 30.")
    assert server.config()["settings"]["backup_every_days"] == 7


def test_advanced_settings_preserve_types_comments_and_per_service_options(downstream, tmp_path, screen: Page):
    page = screen
    visit(downstream, tmp_path, page, "settings/downloader")
    path = tmp_path / YAML_PATH
    path.write_text(
        path.read_text() + "# keep this\ndecryption:\n  default: shaka\n  EXAMPLE: mp4decrypt\n  concurrency: 2\n"
        "directories:\n  services: [local, other]\noutput_template:\n  folder:\n    movies: old\n"
        "extras:\n  - enabled: false\n    name: 'no'\n"
    )
    page.reload()
    page.get_by_role("button", name="Advanced Settings").click()
    password(page)
    expect(page.locator('[name="password"]')).to_have_count(0)
    assert PASSWORD not in page.content()
    page.get_by_label("EXAMPLE", exact=True).select_option("shaka")
    page.get_by_label("Concurrency", exact=True).fill("3")
    page.get_by_label("Movies", exact=True).fill("off")
    page.get_by_role("switch", name="Enabled").check()
    page.get_by_role("button", name="Remove Services item 2").click()
    save = page.get_by_role("button", name="Save Settings")
    save.click()
    page.get_by_role("dialog").get_by_role("button", name="Cancel").click()
    closed(page)
    expect(save).to_be_focused()
    assert "concurrency: 2" in path.read_text()
    save.click()
    password(page, action="Save")
    text = path.read_text()
    assert "# keep this" in text
    data = yaml.safe_load(text)
    assert data["decryption"] == {"EXAMPLE": "shaka", "concurrency": 3, "default": "shaka"}
    assert data["output_template"]["folder"]["movies"] == "off"
    assert data["directories"]["services"] == ["local"]
    assert data["extras"] == [{"enabled": True, "name": "no"}]


def test_a_backups_folder_it_cannot_read_is_said(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings", tools=False)
    expect(page.get_by_role("heading", name="Settings", level=1)).to_be_visible()
    words = page.request.get(f"{server.url}/api/ui/config").json()
    page.route(
        re.compile(r"/api/ui/config$"),
        lambda route: route.fulfill(
            json={
                **words,
                "backups": {"error": "Can’t read the backups folder /data/backups: Permission denied"},
            }
        ),
    )
    page.goto(f"{server.url}/#/settings/backups")
    expect(page.get_by_role("heading", name="Can’t Load Backups")).to_be_visible()
    expect(on_screen(page, "Can’t read the backups folder /data/backups: Permission denied")).to_be_visible()

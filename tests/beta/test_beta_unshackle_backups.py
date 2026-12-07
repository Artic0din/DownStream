"""Unshackle, its unshackle.yaml and Backups (#463): the core path at a phone's width and a desktop's, then each state
and refusal as a person sees it. A refusal shows in the server's own words, so each test asks the server for them."""

import re

from playwright.sync_api import Page, expect

from beta_harness import (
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

YAML_PATH = "unshackle/unshackle.yaml"


def visit(
    downstream,
    tmp_path,
    page: Page,
    path: str,
    *,
    tools: bool = True,
    backup: bool = False,
):
    server = downstream(
        configured(tmp_path), backup=configured(tmp_path) if backup else None
    )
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
        "document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"
    )  # faded out


def said(page: Page, server, path: str, body: dict | None = None) -> str:
    """What the server answers a refused request, word for word."""
    answer = page.request.post(f"{server.url}{path}", headers=HEADERS, data=body or {})
    assert not answer.ok, answer.status
    return answer.text()


def test_core_path_unshackle_its_yaml_and_backups(downstream, tmp_path, screen: Page):
    page = screen
    server = visit(downstream, tmp_path, page, "settings/unshackle", backup=True)
    expect(page.get_by_role("heading", name="Unshackle", level=1)).to_be_visible()
    expect(page.get_by_role("log", name="Unshackle log")).to_contain_text(LOG_LINE)
    expect(page.get_by_role("button", name="Restart")).to_have_count(
        0
    )  # the harness's Unshackle is remote
    expect(page.get_by_role("progressbar", name="Harbor Lights S01E03")).to_be_visible()
    expect(on_screen(page, "dovi_tool")).to_be_visible()
    assert_accessible(page)
    page.get_by_role("button", name="Clear Temporary Files").click()
    expect(
        on_screen(page, "Freed 340.0 MB")
    ).to_be_visible()  # also said, by the announcer
    assert server.unshackle.maintenance == ["clear-temp"]
    page.get_by_role("button", name="Cancel Harbor Lights S01E03").click()
    expect(on_screen(page, "No Jobs")).to_be_visible()
    assert server.unshackle.jobs["0f1e2d3c4b5a"]["status"] == "cancelled"

    page.get_by_role("link", name="unshackle.yaml").click()
    expect(page.get_by_role("dialog", name="unshackle.yaml")).to_be_visible()
    password(page, "wrong")
    expect(on_screen(page.get_by_role("dialog"), "Wrong password")).to_be_visible()
    password(page)
    editor = page.get_by_role("textbox", name="unshackle.yaml")
    expect(editor).to_have_value((tmp_path / YAML_PATH).read_text())
    closed(page)
    expect(editor).to_be_focused()
    assert_accessible(page)
    editor.fill(editor.input_value().replace("api_secret: x", "api_secret: y"))
    expect(on_screen(page, "Edited", exact=True)).to_be_visible()
    page.get_by_role("button", name="Save", exact=True).click()
    sheet = page.get_by_role("dialog", name="Save unshackle.yaml")
    expect(on_screen(sheet, "api_secret: y")).to_be_visible()
    password(page, action="Save")
    expect(on_screen(page, re.compile(r"^Saved \d\d:\d\d$"))).to_be_visible()
    expect(
        on_screen(
            page, "Restart Unshackle where it runs to use the new serve: settings."
        )
    ).to_be_visible()
    assert "api_secret: y" in (tmp_path / YAML_PATH).read_text()

    page.goto(f"{server.url}/#/settings/backups")
    expect(page.get_by_role("heading", name="Backups", level=1)).to_be_visible()
    expect(
        page.get_by_role("button", name=re.compile("^Download the backup of"))
    ).to_be_visible()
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


def test_restart_is_refused_while_a_local_unshackle_downloads(
    downstream, tmp_path, page: Page
):
    """#463's last Done-when: the harness's Unshackle is remote, so Restart is proved on a local one, refused."""
    server = visit(downstream, tmp_path, page, "settings/unshackle")
    server.web.sonarr_sync.SETTINGS["unshackle_mode"] = "local"
    server.unshackle.draining = {"downloading": 1}
    page.reload()
    page.get_by_role("button", name="Restart").click()
    page.get_by_role("alertdialog", name="Restart Unshackle?").get_by_role(
        "button", name="Restart"
    ).click()
    words = said(page, server, "/api/unshackle/restart")
    assert words == "Unshackle is still downloading: restart it once it is done"
    expect(page.get_by_role("alert")).to_contain_text("Not Restarted")
    expect(page.get_by_role("alert")).to_contain_text(words)
    expect(page.get_by_role("alert")).to_be_focused()
    closed(page)
    assert_accessible(page)


def test_unshackle_out_of_reach_and_a_log_it_cannot_give(
    downstream, tmp_path, page: Page
):
    server = visit(
        downstream, tmp_path, page, "settings/unshackle", tools=False
    )  # no dashboard key: no log
    words = page.request.get(f"{server.url}/api/unshackle/log").text()
    assert words.startswith("To view a remote Unshackle log, set serve.dashboard.key")
    expect(on_screen(page, words)).to_be_visible()
    expect(page.get_by_role("link", name="Open unshackle.yaml")).to_be_visible()
    error = "unshackle serve is unreachable at http://unshackle.test:8786: Connection refused"
    page.route(
        re.compile(r"/api/status\?full=1$"),
        lambda route: route.fulfill(json={"unshackle": {"ok": False, "error": error}}),
    )
    page.reload()
    expect(page.get_by_role("heading", name="Can’t Reach Unshackle")).to_be_visible()
    expect(on_screen(page, error)).to_be_visible()
    page.unroute(re.compile(r"/api/status\?full=1$"))
    page.get_by_role("button", name="Try Again").click()
    expect(page.get_by_role("heading", name="Maintenance")).to_be_visible()


def test_upkeep_and_a_cache_refused_say_so_on_their_row(
    downstream, tmp_path, page: Page
):
    server = visit(downstream, tmp_path, page, "settings/unshackle")
    row = page.locator(
        ".cell", has=page.get_by_role("button", name="Clear the Apple TV+ cache")
    )
    row.get_by_role("button").click()
    expect(row).to_contain_text(
        "Apple TV+ is downloading: clear its cache once it is done"
    )
    page.get_by_role("button", name="Clear Cache and Sign-Ins").click()
    page.get_by_role("alertdialog", name="Clear Unshackle’s Cache?").get_by_role(
        "button", name="Cancel"
    ).click()
    assert server.unshackle.maintenance == []
    page.get_by_role("button", name="Refresh Service List").click()
    expect(on_screen(page, "Reloaded")).to_be_visible()
    assert server.unshackle.maintenance == ["refresh-services"]
    expect(on_screen(page, "3 errors since serve started")).to_have_count(
        0
    )  # Disney+ is not in use here


def test_unshackle_yaml_refusals_versions_and_a_missing_file(
    downstream, tmp_path, page: Page
):
    server = visit(downstream, tmp_path, page, "settings/unshackle/yaml")
    password(page)
    editor = page.get_by_role("textbox", name="unshackle.yaml")
    original = editor.input_value()
    editor.fill(original + "bad: [\n")
    page.get_by_role("button", name="Save", exact=True).click()
    password(page, action="Save")
    expect(page.get_by_role("alert")).to_contain_text("Not valid YAML, line ")
    page.get_by_role("button", name=re.compile(r"^Go to Line \d+$")).click()
    expect(editor).to_be_focused()
    expect(on_screen(page, re.compile(r"^Line \d+, Column 1$"))).to_be_visible()

    editor.fill(original + "# kept\n")
    (tmp_path / YAML_PATH).write_text(original + "# changed elsewhere\n")
    page.get_by_role("button", name="Save", exact=True).click()
    password(page, action="Save")
    expect(on_screen(page, "Changed Since You Opened It", exact=True)).to_be_visible()
    expect(
        on_screen(page, "unshackle.yaml changed since you opened it")
    ).to_be_visible()
    page.get_by_role("button", name="Reopen").click()
    password(page)
    expect(editor).to_have_value(original + "# changed elsewhere\n")

    editor.fill(original)
    page.get_by_role("button", name="Save", exact=True).click()
    password(page, action="Save")
    expect(on_screen(page, re.compile(r"^Saved \d\d:\d\d$"))).to_be_visible()
    page.locator(".yv-side [data-version]").click()
    expect(page.get_by_role("dialog", name="Open This Version")).to_be_visible()
    password(page)
    expect(on_screen(page, "Save to put it back.")).to_be_visible()
    expect(editor).to_have_value(original + "# changed elsewhere\n")
    assert_accessible(page)
    for kept in (server.data / "unshackle-yaml-history").glob("*.yaml"):
        kept.unlink()
    page.locator(".yv-side [data-version]").click()
    password(page)
    expect(on_screen(page, "Version Not Available")).to_be_visible()

    (tmp_path / YAML_PATH).unlink()
    page.reload()
    password(page)
    expect(page.get_by_role("heading", name="No unshackle.yaml")).to_be_visible()


def test_cancelling_the_password_goes_back_to_unshackle(
    downstream, tmp_path, page: Page
):
    visit(downstream, tmp_path, page, "settings/unshackle/yaml")
    page.get_by_role("dialog").get_by_role("button", name="Cancel").click()
    expect(page).to_have_url(re.compile(r"#/settings/unshackle$"))


def test_backups_refusals_a_failed_send_and_none_saved(
    downstream, tmp_path, page: Page
):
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
    expect(page.get_by_label("Folder URL")).to_have_value(
        DAV_URL
    )  # what was typed stays to put right

    assert offsite(
        page, server, backup_remote_secret="wrong"
    ).ok  # saved, but the folder refuses it: the send failed
    page.reload()
    expect(on_screen(page, re.compile(r"^Failed "))).to_be_visible()
    page.get_by_role("button", name="Send a Backup Now").click()
    password(page, action="Send")
    expect(
        on_screen(page, re.compile(r"^Failed "))
    ).to_be_visible()  # sent again, with the saved password: still refused
    assert not server.sonarr.stored

    settings = page.request.get(f"{server.url}/api/state").json()["config"]["settings"]
    assert save_config(
        page, server.url, {"settings": {**settings, "backup_keep": 9}}
    ).ok  # changed elsewhere
    page.get_by_label("Keep").fill("5")
    page.locator("form[data-auto]").get_by_role("button", name="Save").click()
    expect(page.get_by_role("alert")).to_contain_text("changed elsewhere")
    expect(page.get_by_role("button", name="Reload")).to_be_visible()


def test_an_answer_after_leaving_draws_nothing(downstream, tmp_path, page: Page):
    held = []
    page.route(re.compile(r"/api/status\?full=1$"), lambda route: held.append(route))
    server = visit(downstream, tmp_path, page, "settings/unshackle")
    expect(on_screen(page, "Checking Unshackle")).to_be_attached()
    page.goto(f"{server.url}/#/settings/backups")
    expect(page.get_by_role("heading", name="Backups", level=1)).to_be_visible()
    held[0].continue_()
    page.wait_for_timeout(300)
    expect(page.get_by_role("heading", name="Backups", level=1)).to_be_visible()
    expect(page.get_by_role("heading", name="Maintenance")).to_have_count(0)


def test_saved_backups_download_while_sonarr_is_down(downstream, tmp_path, page: Page):
    page.route(
        re.compile(r"/api/state$"),
        lambda route: route.fulfill(
            status=502, content_type="text/plain", body="Sonarr is unreachable"
        ),
    )
    visit(downstream, tmp_path, page, "settings/backups", tools=False, backup=True)
    page.get_by_role("button", name=re.compile("^Download the backup of")).click()
    with page.expect_download() as download:
        password(page, action="Download")
    assert download.value.suggested_filename.startswith("downstream-")


def test_an_offsite_save_keeps_the_schedule_being_edited(
    downstream, tmp_path, page: Page
):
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
    expect(automatic.get_by_label("Every")).to_have_value(
        "14"
    )  # not saved yet, and not lost
    expect(automatic.get_by_role("button", name="Save")).to_be_enabled()
    assert server.config()["settings"].get("backup_every_days") != 14


def test_a_number_that_is_not_whole_is_not_saved(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings/backups", tools=False)
    automatic = page.locator("form[data-auto]")
    before = server.config()["settings"].get("backup_keep")
    automatic.get_by_label("Keep").fill("3.5")
    automatic.get_by_role("button", name="Save").click()
    expect(page.get_by_role("alert")).to_contain_text(
        "Keep takes a whole number from 1 to 365."
    )
    assert server.config()["settings"].get("backup_keep") == before
    automatic.get_by_label("Every").fill("7")
    automatic.get_by_label("Keep").fill("5")
    automatic.get_by_role("button", name="Save").click()
    expect(automatic.get_by_role("button", name="Save")).to_be_disabled()
    automatic.get_by_label("Every").fill("")
    automatic.get_by_label("Every").press_sequentially(
        "-"
    )  # unfinished: the browser gives it as empty, which is Never
    automatic.get_by_role("button", name="Save").click()
    expect(page.get_by_role("alert")).to_contain_text(
        "Every takes a whole number from 0 to 30."
    )
    assert server.config()["settings"]["backup_every_days"] == 7


def test_the_password_leaves_the_page_with_its_sheet(downstream, tmp_path, page: Page):
    visit(downstream, tmp_path, page, "settings/unshackle/yaml")
    sheet = page.get_by_role("dialog")
    sheet.get_by_label("Password").fill("wrong")
    sheet.get_by_role("button", name="Open").click()
    expect(
        on_screen(sheet, "Wrong password")
    ).to_be_visible()  # the retry draws the typed password back in
    password(page)
    assert page.evaluate("document.querySelectorAll('[type=password]').length") == 0
    assert PASSWORD not in page.content()


def test_a_leading_blank_line_and_a_save_as_the_design_has_it(
    downstream, tmp_path, page: Page
):
    visit(downstream, tmp_path, page, "settings/unshackle/yaml")
    yaml = tmp_path / YAML_PATH
    yaml.write_text("\n" + yaml.read_text())
    password(page)
    editor = page.get_by_role("textbox", name="unshackle.yaml")
    expect(editor).to_have_value(
        yaml.read_text()
    )  # the parser drops a textarea's first newline: not the file's
    editor.fill(editor.input_value() + "# kept\n")
    page.get_by_role("button", name="Save", exact=True).click()
    password(page, action="Save")
    expect(page.locator("#live")).to_have_text("unshackle.yaml saved")
    expect(editor).to_be_focused()
    assert yaml.read_text().startswith("\n")
    editor.fill(editor.input_value() + "# again\n")
    page.get_by_role("button", name="Save", exact=True).click()
    page.get_by_role("dialog").get_by_role("button", name="Cancel").click()
    closed(page)
    expect(
        page.get_by_role("button", name="Save", exact=True)
    ).to_be_focused()  # cancelled: back where it was asked


def test_a_backups_folder_it_cannot_read_is_said(downstream, tmp_path, page: Page):
    server = visit(downstream, tmp_path, page, "settings", tools=False)
    expect(page.get_by_role("heading", name="Settings", level=1)).to_be_visible()
    words = page.request.get(f"{server.url}/api/config").json()
    page.route(
        re.compile(r"/api/config$"),
        lambda route: route.fulfill(
            json={
                **words,
                "backups": {
                    "error": "Can’t read the backups folder /data/backups: Permission denied"
                },
            }
        ),
    )
    page.goto(f"{server.url}/#/settings/backups")
    expect(page.get_by_role("heading", name="Can’t Load Backups")).to_be_visible()
    expect(
        on_screen(
            page, "Can’t read the backups folder /data/backups: Permission denied"
        )
    ).to_be_visible()

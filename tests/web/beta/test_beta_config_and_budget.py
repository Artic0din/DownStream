"""The beta UI's config round trip and size budget (#447), xfail(strict=True) until the issue that delivers each.

A test with a page takes NOT_BUILT_YET as test_beta_core_paths.py does; the line count, without one, AssertionError.
test_beta_harness.py saves the same rich config through the API, so the round trip is shown possible.
"""

import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Page, expect

import downstream.web
from beta_harness import (
    DROPPED_BY_THE_SERVER,
    MOVED_DOWNLOADS,
    PASTED_TITLE,
    configured,
    leaves,
    rich,
    wait_until,
)

STATIC = Path(downstream.web.__file__).parent / "static"
OWN_CODE = {
    ".html",
    ".css",
    ".js",
    ".json",
}  # as #447 counts; the catalogs it deletes count until then
# One file per issue, named by its number: the lines it adds, then what they are. A file each, not a dict, so two
# branches that each add an entry merge without a conflict; the budget is their sum.
LINE_BUDGET = Path(__file__).parent / "line_budget"
MAX_LINE_LENGTH = 200  # longer: minified, which would count a whole bundle as one line
# The 100 KiB decoded desktop budget includes /wordmark.svg (#111, #115).
# The project owner approved 9 extra bytes for #357.
MAX_FIRST_LOAD = 102_409


def rich_install(downstream, tmp_path, page: Page):
    """The rich config served and signed in at 1280px, with every key a save must leave as it was."""
    server = downstream(rich(tmp_path))
    kept = {p: v for p, v in leaves(server.config()).items() if p[:2] not in DROPPED_BY_THE_SERVER and p[0] != "auth"}
    server.log_in(page)
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(server.url)
    return server, kept


def assert_no_key_lost(server, kept: dict) -> None:
    after = leaves(server.config())
    assert not {p for p in kept if p not in after}, "keys lost"
    assert not {p: (v, after[p]) for p, v in kept.items() if after[p] != v}, "values changed"
    assert "•••" not in (server.data / "config.yaml").read_text()  # a secret is left out of the save, never sent masked


def test_saving_a_series_loses_no_key(downstream, tmp_path, page: Page):
    server, kept = rich_install(downstream, tmp_path, page)
    changed = ("series", 900001, "title")
    expect(page.get_by_role("heading", name="Managed", exact=True)).to_be_visible()  # the new UI's Series screen first
    page.get_by_role("link", name=re.compile("Harbor Lights")).click()
    page.get_by_role(
        "link", name=re.compile(r"^Service\b")
    ).click()  # set up again; the poster just clicked names its service too
    expect(page.get_by_label("Series", exact=True)).to_have_value(kept.pop(changed))
    page.get_by_label("Series", exact=True).fill(PASTED_TITLE)
    page.get_by_role("button", name="Check").click()
    expect(page.locator("main").get_by_text(re.compile(r"\d+ episodes"))).to_be_visible()  # what the probe found
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: leaves(server.config())[changed] == PASTED_TITLE)
    assert_no_key_lost(server, kept)


def test_saving_settings_loses_no_key(downstream, tmp_path, page: Page):
    server, kept = rich_install(downstream, tmp_path, page)
    changed = ("settings", "sonarr_downloads")
    page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Settings\b")).click()
    page.get_by_role("main").get_by_role("link", name=re.compile(r"^Connections\b")).click()
    sonarr = page.get_by_role("region", name="Sonarr")
    expect(sonarr.get_by_label("Downloads Folder")).to_have_value(kept.pop(changed))  # the new UI's Settings screen
    sonarr.get_by_label("Downloads Folder").fill(MOVED_DOWNLOADS)
    page.get_by_role("button", name="Save").click()
    wait_until(lambda: leaves(server.config())[changed] == MOVED_DOWNLOADS)
    assert_no_key_lost(server, kept)


def test_the_new_ui_keeps_to_its_line_budget():
    files = {
        p.relative_to(STATIC).as_posix(): p.read_text(encoding="utf8").splitlines()
        for p in STATIC.rglob("*")
        if p.suffix in OWN_CODE
    }
    lines = {name: len(text) for name, text in files.items()}
    largest = sorted(lines.items(), key=lambda item: -item[1])[:5]
    budget = sum(int(p.read_text(encoding="utf8").split()[0]) for p in LINE_BUDGET.iterdir() if p.name.isdigit())
    assert sum(lines.values()) <= budget, f"{sum(lines.values())} lines, {budget} budgeted; the largest: {largest}"
    long = {
        name: max(map(len, text)) for name, text in files.items() if any(len(line) > MAX_LINE_LENGTH for line in text)
    }
    assert not long, f"lines over {MAX_LINE_LENGTH} characters (the longest of each file): {long}"


@pytest.mark.parametrize("navigation_api", [True, False], ids=["native", "fallback"])
def test_signed_in_first_load_is_at_most_102409_decoded_bytes(downstream, tmp_path, page: Page, navigation_api):
    if not navigation_api:
        page.add_init_script("Object.defineProperty(window, 'navigation', {value: undefined})")
    server = downstream(configured(tmp_path))
    server.log_in(page)
    sizes = {}
    # the page's own files, not its API answers (one is a stream that never ends)
    page.on(
        "response",
        lambda r: (
            sizes.setdefault(urlsplit(r.url).path, r)
            if r.url.startswith(server.url) and not urlsplit(r.url).path.startswith("/api/")
            else None
        ),
    )
    # desktop sidebar renders .brand .wordmark via CSS mask; wait for it and the first screen so the file set never races
    with page.expect_response("**/wordmark.svg"):
        page.goto(server.url, wait_until="load")
    expect(page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Downloads\b"))).to_be_visible()
    expect(page.get_by_role("heading", name="Managed", exact=True)).to_be_visible()
    failed = {path: r.status for path, r in list(sizes.items()) if not r.ok}
    assert not failed, f"not loaded: {failed}"
    total = {path: len(r.body()) for path, r in list(sizes.items())}  # decoded: what the browser has to parse
    assert "/wordmark.svg" in total, f"wordmark missing from first load: {total}"
    assert "/css/series.css" in total, f"first screen stylesheet missing from first load: {total}"
    for deferred in ("/css/detail.css", "/css/downloads.css", "/css/services.css", "/css/settings.css", "/js/setup.js"):
        assert deferred not in total, f"deferred asset loaded on initial signed-in visit: {deferred}"
    assert sum(total.values()) <= MAX_FIRST_LOAD, f"{sum(total.values())} bytes: {total}"

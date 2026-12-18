"""The beta UI's config round trip and initial asset loading checks."""

import gzip
import re
from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from beta_harness import (
    edit_listing,
    DROPPED_BY_THE_SERVER,
    MOVED_DOWNLOADS,
    saved_listing_leaves,
    configured,
    leaves,
    rich,
    vite_asset,
    wait_until,
)


def rich_install(downstream, tmp_path, page: Page):
    """The rich config served and signed in at 1280px, with every key a save must leave as it was."""
    server = downstream(rich(tmp_path))
    kept = {p: v for p, v in leaves(server.config()).items() if p[:2] not in DROPPED_BY_THE_SERVER and p[0] != "auth"}
    server.log_in(page)
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(server.url)
    return server, kept


def assert_no_key_lost(server, kept: dict, *, migrated: bool = False) -> None:
    after = saved_listing_leaves(server.config()) if migrated else leaves(server.config())
    assert not {p for p in kept if p not in after}, "keys lost"
    assert not {p: (v, after[p]) for p, v in kept.items() if after[p] != v}, "values changed"
    assert "•••" not in (server.data / "config.yaml").read_text()  # a secret is left out of the save, never sent masked


def test_saving_a_series_loses_no_key(downstream, tmp_path, page: Page):
    server, kept = rich_install(downstream, tmp_path, page)
    changed = ("series", 900001, "title")
    expect(page.get_by_role("heading", name="Home", exact=True)).to_be_visible()
    page.get_by_role("navigation", name="DownStream").get_by_role("link", name=re.compile(r"^Library\b")).click()
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    page.get_by_role("link", name=re.compile("Harbor Lights")).click()
    panel = edit_listing(page)
    expect(panel.get_by_label("Listing URL or ID")).to_have_value(kept[changed])
    panel.get_by_text("Advanced numbering").click()
    expect(panel.get_by_label("Season offset", exact=True)).to_have_value("1")
    panel.get_by_label("Episode offset").fill("3")
    with page.expect_request(re.compile(r"/api/probe$")) as checked:
        panel.get_by_role("button", name="Check match", exact=True).click()
    assert checked.value.post_data_json["show"]["episode_offset"] == 3
    expect(panel.locator(".m31-good")).to_contain_text(re.compile(r"\d+ episodes"))
    panel.get_by_role("button", name="Review changes", exact=True).click()
    panel.get_by_role("button", name="Save match", exact=True).click()
    wait_until(lambda: server.config()["series"][900001].get("sources"))
    assert server.config()["series"][900001]["sources"][0]["episode_offset"] == 3
    assert_no_key_lost(server, kept, migrated=True)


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


def test_signed_in_first_load_loads_required_and_defers_lazy_assets(downstream, tmp_path, page: Page):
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
    page.goto(server.url, wait_until="load")
    expect(page.get_by_role("navigation").get_by_role("link", name=re.compile(r"^Downloads\b"))).to_be_visible()
    expect(page.get_by_role("heading", name="Home", exact=True)).to_be_visible()
    failed = {path: r.status for path, r in list(sizes.items()) if not r.ok}
    assert not failed, f"not loaded: {failed}"
    decoded = {path: len(r.body()) for path, r in list(sizes.items())}
    compressed = {path: len(gzip.compress(r.body())) for path, r in list(sizes.items())}
    assert vite_asset("app.js") in decoded, f"entry script missing from first load: {decoded}"
    assert vite_asset("app.css") in decoded, f"entry stylesheet missing from first load: {decoded}"
    assert vite_asset("home.js") in decoded, f"first screen chunk missing from first load: {decoded}"
    for deferred in ("series.js", "downloads.js", "services.js", "settings.js", "quality.js", "downloader.js"):
        asset = vite_asset(deferred)
        assert asset not in decoded, f"deferred asset {deferred} ({asset}) loaded on initial signed-in visit"
    print(f"First-load assets (informational): {sum(decoded.values())} B decoded, {sum(compressed.values())} B gzip")

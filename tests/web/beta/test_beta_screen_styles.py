"""Scoped screen styles and resilient lazy route chunks: each route activates only its own [data-screen] CSS scope,
leaving or signing out clears it, and a failed lazy route chunk keeps the current screen and draft mounted behind a
non-destructive reload banner."""

import re
from pathlib import Path

from playwright.sync_api import Page, Route, expect

from beta_harness import configured, vite_asset

REPO_ROOT = Path(__file__).resolve().parents[3]
ROUTE_META = REPO_ROOT / "frontend" / "src" / "app" / "routeMeta.ts"
SCREENS_CSS = REPO_ROOT / "frontend" / "src" / "styles" / "screens.css"


def catchup_js_pattern() -> str:
    return f"**{vite_asset('catchup.js')}"


def open_series(downstream, tmp_path, screen: Page) -> None:
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series")
    expect(screen.get_by_role("heading", name="Library", exact=True)).to_be_visible()


def test_a_screen_activates_its_scoped_style_and_leaving_switches_it_off(downstream, tmp_path, screen):
    open_series(downstream, tmp_path, screen)
    expect(screen.locator("#app")).to_have_attribute("data-screen", "series")

    held: list[Route] = []
    screen.route(catchup_js_pattern(), lambda route: held.append(route))

    screen.evaluate("location.hash = '#/downloads/catchup'")
    for _ in range(100):
        if held:
            break
        screen.wait_for_timeout(50)
    assert held, "the lazy catchup chunk was never requested"
    expect(screen.locator("#app")).to_have_attribute("data-screen", "series")

    held[0].continue_()
    expect(screen.get_by_role("heading", name="Catch-Up", exact=True)).to_be_visible()
    expect(screen.locator("#app")).to_have_attribute("data-screen", "catchup")

    screen.evaluate("location.hash = '#/series'")
    expect(screen.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    expect(screen.locator("#app")).to_have_attribute("data-screen", "series")

    # Returning reuses the already-loaded chunk without requesting it twice.
    screen.evaluate("location.hash = '#/downloads/catchup'")
    expect(screen.get_by_role("heading", name="Catch-Up", exact=True)).to_be_visible()
    expect(screen.locator("#app")).to_have_attribute("data-screen", "catchup")
    assert len(held) == 1


def test_a_lazy_chunk_that_cannot_load_keeps_current_screen_behind_reload_banner(downstream, tmp_path, screen):
    open_series(downstream, tmp_path, screen)
    screen.route(catchup_js_pattern(), lambda route: route.fulfill(status=404, body="Not Found"))
    screen.evaluate("location.hash = '#/downloads/catchup'")
    banner = screen.locator("[data-stale-banner]")
    expect(banner).to_be_visible()
    expect(banner).to_contain_text("Update available")
    expect(banner.get_by_role("button", name="Later")).to_be_visible()
    expect(banner.get_by_role("button", name="Reload")).to_be_visible()


def test_stale_chunk_prompt_preserves_open_draft_without_reloading(downstream, tmp_path, page: Page):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/settings/connections")
    cache = page.get_by_role("region", name="Downloader").get_by_label("Cache Folder")
    expect(cache).to_be_visible()
    cache.fill("/srv/unsaved-draft")
    page.evaluate("() => { window.__draftSentinel = 'alive'; }")
    page.evaluate("() => window.dispatchEvent(new CustomEvent('vite:preloadError', { cancelable: true }))")
    banner = page.locator("[data-stale-banner]")
    expect(banner).to_be_visible()
    expect(banner).to_contain_text("Update available")
    expect(banner.get_by_role("button", name="Reload")).to_be_visible()
    expect(cache).to_have_value("/srv/unsaved-draft")
    assert page.evaluate("() => window.__draftSentinel") == "alive"
    banner.get_by_role("button", name="Later").click()
    expect(banner.get_by_role("button", name="Review")).to_be_visible()
    expect(banner.get_by_role("button", name="Reload")).to_have_count(0)
    page.get_by_role("dialog").get_by_role("button", name="Close").click()
    expect(page.get_by_role("dialog")).to_be_hidden()
    expect(cache).to_have_value("/srv/unsaved-draft")


def test_signing_out_from_a_screen_clears_its_screen_scope(downstream, tmp_path, screen):
    open_series(downstream, tmp_path, screen)
    screen.evaluate("location.hash = '#/settings/account'")
    expect(screen.get_by_role("heading", name="Account & Security", exact=True)).to_be_visible()
    expect(screen.locator("#app")).to_have_attribute("data-screen", "settings")
    screen.get_by_role("button", name="Sign Out", exact=True).click()
    screen.get_by_role("alertdialog", name="Sign out of this browser?").get_by_role(
        "button", name="Sign out", exact=True
    ).click()
    expect(screen.get_by_label("Password")).to_be_visible()
    assert screen.locator("#app").get_attribute("data-screen") is None


def test_every_route_declares_a_scoped_screen_stylesheet():
    block = ROUTE_META.read_text(encoding="utf8").split("const ROUTE_RULES:", 1)[1].split("];", 1)[0]
    screens = re.findall(r"screen:\s*'([^']+)'", block)
    assert len(screens) >= 19, f"expected route rules in routeMeta.ts, found {len(screens)}"
    css = SCREENS_CSS.read_text(encoding="utf8")
    for screen_attr in screens:
        tokens = screen_attr.split()
        assert tokens, "route rule must declare at least one screen scope token"
        for token in tokens:
            assert f'[data-screen~="{token}"]' in css, f"missing scoped CSS block for [data-screen~={token!r}]"
    assert vite_asset("app.css").startswith("/assets/"), "missing Vite entry stylesheet asset"

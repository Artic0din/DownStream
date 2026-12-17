"""A screen's own stylesheet (#488): the shell loads it with the screen's module, the screen first draws with it on,
leaving switches it off, and a chunk/stylesheet load failure keeps the current screen and draft mounted behind a
non-destructive reload banner."""

import re
from pathlib import Path

from playwright.sync_api import Page, Route, expect

import downstream.web
from beta_harness import configured, vite_asset

MARK = "rgb(1, 2, 3)"  # the stand-in stylesheet's colour
MODULE = """export function render(root) {
  root.innerHTML = '<div class="titlebar"><h1 class="large probe">Catch-Up</h1></div><button type="button" data-signout>Sign Out</button>';
  root.dataset.firstDraw = getComputedStyle(root.querySelector('.probe')).color;
}"""
STYLE = ".probe { color: %s; }" % MARK


def catchup_js_pattern() -> str:
    return f"**{vite_asset('catchup.js')}"


def catchup_css_pattern() -> str:
    return f"**{vite_asset('catchup.css')}"


def serve_module(page: Page) -> None:
    page.route(
        catchup_js_pattern(),
        lambda route: route.fulfill(body=MODULE, content_type="text/javascript"),
    )


def probe_colour(page: Page) -> str:
    """The colour a new .probe outside the screen gets: the stylesheet's only while it is on."""
    return page.evaluate("""() => { const p = document.body.appendChild(document.createElement('p'));
      p.className = 'probe'; const colour = getComputedStyle(p).color; p.remove(); return colour; }""")


def test_a_screen_first_draws_with_its_stylesheet_and_leaving_switches_it_off(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series")
    expect(screen.get_by_role("heading", name="Series", exact=True)).to_be_visible()
    serve_module(screen)
    held: list[Route] = []
    screen.route(catchup_css_pattern(), lambda route: held.append(route))

    screen.evaluate("location.hash = '#/downloads/catchup'")
    for _ in range(100):
        if held:
            break
        screen.wait_for_timeout(50)
    assert held, "the stylesheet was never asked for"
    screen.wait_for_timeout(300)  # the module is in by now: the screen still waits for its stylesheet
    expect(screen.locator(".probe")).to_have_count(0)
    expect(screen.get_by_role("heading", name="Series", exact=True)).to_be_visible()
    assert probe_colour(screen) != MARK  # loading, not yet on

    held[0].fulfill(body=STYLE, content_type="text/css")
    expect(screen.locator("main .probe")).to_be_visible()
    assert screen.locator("main").get_attribute("data-first-draw") == MARK

    screen.get_by_role("navigation", name="DownStream").get_by_role("link", name=re.compile(r"^Series\b")).click()
    expect(screen.get_by_role("heading", name="Series", exact=True)).to_be_visible()
    assert probe_colour(screen) != MARK

    screen.evaluate("location.hash = '#/downloads/catchup'")  # back: on again from the first draw, not loaded twice
    expect(screen.locator("main .probe")).to_be_visible()
    assert screen.locator("main").get_attribute("data-first-draw") == MARK
    assert len(held) == 1


def test_a_stylesheet_that_cannot_load_keeps_current_screen_behind_reload_banner(downstream, tmp_path, screen):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series")
    expect(screen.get_by_role("heading", name="Series", exact=True)).to_be_visible()
    serve_module(screen)
    screen.route(catchup_css_pattern(), lambda route: route.fulfill(status=404, body="Not Found"))
    screen.evaluate("location.hash = '#/downloads/catchup'")
    banner = screen.locator("[data-stale-banner]")
    expect(banner).to_be_visible()
    expect(banner).to_contain_text("Update Available")
    expect(banner.get_by_role("button", name="Reload")).to_be_visible()
    expect(screen.get_by_role("heading", name="Series", exact=True)).to_be_visible()
    expect(screen.locator(".probe")).to_have_count(0)
    assert probe_colour(screen) != MARK


def open_series(downstream, tmp_path, screen: Page) -> None:
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series")
    expect(screen.get_by_role("heading", name="Series", exact=True)).to_be_visible()


def test_a_stylesheet_in_before_its_module_stays_off_until_the_screen_draws(downstream, tmp_path, screen):
    open_series(downstream, tmp_path, screen)
    held: list[Route] = []
    screen.route(catchup_js_pattern(), lambda route: held.append(route))
    screen.route(
        catchup_css_pattern(),
        lambda route: route.fulfill(body=STYLE, content_type="text/css"),
    )
    screen.evaluate("location.hash = '#/downloads/catchup'")
    for _ in range(100):
        if held:
            break
        screen.wait_for_timeout(50)
    assert held, "the module was never asked for"
    screen.wait_for_timeout(300)  # the stylesheet is in by now: still off, the screen showing keeps its look
    expect(screen.get_by_role("heading", name="Series", exact=True)).to_be_visible()
    assert probe_colour(screen) != MARK
    held[0].fulfill(body=MODULE, content_type="text/javascript")
    expect(screen.locator("main .probe")).to_be_visible()
    assert screen.locator("main").get_attribute("data-first-draw") == MARK


def test_a_screen_whose_module_cannot_load_has_its_stylesheet_off(downstream, tmp_path, screen):
    open_series(downstream, tmp_path, screen)
    screen.route(catchup_js_pattern(), lambda route: route.fulfill(status=404, body="Not Found"))
    screen.route(
        catchup_css_pattern(),
        lambda route: route.fulfill(body=STYLE, content_type="text/css"),
    )
    screen.evaluate("location.hash = '#/downloads/catchup'")
    banner = screen.locator("[data-stale-banner]")
    expect(banner).to_be_visible()
    expect(banner).to_contain_text("Update Available")
    expect(screen.get_by_role("heading", name="Series", exact=True)).to_be_visible()
    assert probe_colour(screen) != MARK


def test_a_stylesheet_that_failed_is_asked_for_again(downstream, tmp_path, screen):
    open_series(downstream, tmp_path, screen)
    serve_module(screen)
    answers = [
        {"status": 404, "body": "Not Found"},
        {"body": STYLE, "content_type": "text/css"},
    ]
    screen.route(catchup_css_pattern(), lambda route: route.fulfill(**answers.pop(0)))
    screen.evaluate("location.hash = '#/downloads/catchup'")
    expect(screen.locator("[data-stale-banner]")).to_be_visible()
    expect(screen.get_by_role("heading", name="Series", exact=True)).to_be_visible()
    screen.evaluate("location.hash = '#/downloads/catchup'")
    expect(screen.locator("main .probe")).to_be_visible()
    expect(screen.locator("[data-stale-banner]")).to_have_count(0)
    assert screen.locator("main").get_attribute("data-first-draw") == MARK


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
    expect(banner).to_contain_text("Update Available")
    expect(banner.get_by_role("button", name="Reload")).to_be_visible()
    expect(cache).to_have_value("/srv/unsaved-draft")
    assert page.evaluate("() => window.__draftSentinel") == "alive"
    banner.get_by_role("button", name="Dismiss").click()
    expect(banner).to_have_count(0)
    expect(cache).to_have_value("/srv/unsaved-draft")


def test_signing_out_from_a_screen_switches_its_stylesheet_off(downstream, tmp_path, screen):
    open_series(downstream, tmp_path, screen)
    serve_module(screen)
    screen.route(
        catchup_css_pattern(),
        lambda route: route.fulfill(body=STYLE, content_type="text/css"),
    )
    screen.evaluate("location.hash = '#/downloads/catchup'")
    expect(screen.locator("main .probe")).to_be_visible()
    screen.get_by_role("button", name="Sign Out").click()
    expect(screen.get_by_label("Password")).to_be_visible()
    assert probe_colour(screen) != MARK


def test_every_route_declares_an_existing_screen_stylesheet():
    static = Path(downstream.web.__file__).parent / "static"
    block = (static / "js" / "app.js").read_text(encoding="utf8").split("const ROUTES = [", 1)[1].split("\n];", 1)[0]
    entries = [line.strip() for line in block.splitlines() if line.strip() and not line.strip().startswith("//")]
    assert entries, "no routes parsed from app.js"
    route_re = re.compile(r"^\[/(?:\\.|[^/\\])+/, (['\"])([^'\"]+)\1, (['\"])([^'\"]+)\3(?:, (['\"])([^'\"]+)\5)?\],$")
    for entry in entries:
        match = route_re.fullmatch(entry)
        assert match, f"unparsed route entry in app.js: {entry}"
        label, module, style = match.group(2), match.group(4), match.group(6)
        assert style, f"{label} ({module}) must declare a screen stylesheet"
        assert (static / "css" / style).is_file(), f"missing stylesheet css/{style} for {label}"
        assert vite_asset(style).startswith("/assets/"), f"missing Vite asset for css/{style}"

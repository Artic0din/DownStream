"""System display preferences on the rendered web app (#361)."""

import pytest
from playwright.sync_api import Locator, Page, expect

from beta_harness import airing_this_week, configured, devised
from test_beta_bulk_episodes import ATVP_URL, open_episodes

SETTLED = "() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"


def display(page: Page, scheme: str, *, reduce=False, more=False, forced=False) -> None:
    # Playwright's emulate_media doesn't expose reduced transparency.
    features = {
        "prefers-color-scheme": scheme,
        "prefers-reduced-transparency": "reduce" if reduce else "no-preference",
        "prefers-contrast": "more" if more else "no-preference",
        "forced-colors": "active" if forced else "none",
    }
    session = page.context.new_cdp_session(page)
    session.send("Emulation.setEmulatedMedia", {"features": [{"name": k, "value": v} for k, v in features.items()]})
    for name, value in features.items():
        query = f"({name}: {value})"
        assert page.evaluate("q => matchMedia(q).matches", query), query


def paint(target: Locator, pseudo=None) -> dict:
    expect(target).to_be_visible()
    # Schedule replaces its rows when network names arrive. Resolve and read in one browser task.
    return target.evaluate_all(
        """([el], pseudo) => {
          const s = getComputedStyle(el, pseudo);
          const ctx = new OffscreenCanvas(1, 1).getContext('2d');
          function rgba(color) {
            ctx.clearRect(0, 0, 1, 1);
            ctx.fillStyle = color;
            ctx.fillRect(0, 0, 1, 1);
            return [...ctx.getImageData(0, 0, 1, 1).data];
          }
          return {bg: rgba(s.backgroundColor), fg: rgba(s.color), blur: s.backdropFilter,
                  outline: rgba(s.outlineColor), width: s.outlineStyle === 'none' ? 0 : parseFloat(s.outlineWidth),
                  border: rgba(s.borderTopColor), edge: parseFloat(s.borderTopWidth)};
        }""",
        pseudo,
    )


def assert_material(target: Locator, *, opaque: bool, pseudo=None) -> None:
    style = paint(target, pseudo)
    blur, alpha = style["blur"], style["bg"][3]
    if opaque:
        assert (blur, alpha) == ("none", 255)
    else:
        assert "blur(" in blur and 0 < alpha < 255


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("reduce,more", [(False, False), (True, False), (False, True), (True, True)])
def test_episodes_header_and_selection_bar(downstream, tmp_path, screen: Page, scheme, reduce, more):
    open_episodes(downstream, tmp_path, screen)
    display(screen, scheme, reduce=reduce, more=more)
    assert_material(screen.locator(".eptop"), opaque=reduce, pseudo="::before")
    assert_material(screen.get_by_role("toolbar", name="Selection"), opaque=reduce)
    row = screen.locator(".ep-row").filter(has_text="Missing").first
    row.get_by_role("checkbox").check()
    pill = paint(row.locator(".ep-pill"))
    selected = paint(row)
    if more:
        assert selected["width"] >= 1 and contrast(selected["outline"], selected["bg"]) >= 3
        assert pill["width"] >= 1 and contrast(pill["outline"], pill["bg"]) >= 3
        assert contrast(pill["fg"], pill["bg"]) >= 7
    else:
        assert selected["width"] == pill["width"] == 0


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_increased_contrast_on_selected_season_warning(downstream, tmp_path, page: Page, scheme):
    server = open_episodes(downstream, tmp_path, page, multi_season=True)
    server.downloader.tracks_payload_by_source[("ATVP", ATVP_URL)] = {"error": "Track probe timed out"}
    display(page, scheme, more=True)
    page.get_by_role("group", name="Bulk selection").get_by_role("button", name="Select All").click()
    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Choose Tracks").click()
    selected = page.get_by_role("tablist", name="Seasons").get_by_role("tab", selected=True)
    assert contrast(paint(selected.locator(".trk-dot"))["bg"], paint(selected)["bg"]) >= 3


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("reduce,more", [(False, False), (True, False), (False, True), (True, True)])
def test_navigation_artwork_controls_and_badges(downstream, tmp_path, page: Page, scheme, reduce, more):
    page.set_viewport_size({"width": 390, "height": 844})
    server = downstream(configured(tmp_path))
    airing_this_week(server.sonarr)
    art = "https://art.test/image.svg"
    page.route(art, lambda r: r.fulfill(content_type="image/svg+xml", body='<svg xmlns="http://www.w3.org/2000/svg"/>'))
    server.sonarr.changed.setdefault(1, {})["images"] = [
        {"coverType": kind, "remoteUrl": art} for kind in ("fanart", "poster")
    ]
    server.log_in(page)
    page.goto(f"{server.url}/#/series")
    display(page, scheme, reduce=reduce, more=more)
    assert_material(page.get_by_role("navigation", name="DownStream"), opaque=reduce)
    badge = page.locator(".poster .count").first
    assert_material(badge, opaque=reduce)
    assert (paint(badge)["width"] >= 1) == more
    page.goto(f"{server.url}/#/series/900001")
    expect(page.get_by_role("button", name="Series Settings")).to_be_visible()
    assert_material(page.get_by_role("link", name="Back to Series"), opaque=reduce)
    page.goto(f"{server.url}/#/downloads/catchup")
    button = page.locator(".stage").get_by_role("button", name="Episodes", exact=True).first
    assert_material(button, opaque=reduce)
    button.hover()
    page.wait_for_function(SETTLED)
    assert_material(button, opaque=reduce)
    page.goto(f"{server.url}/#/schedule")
    assert_material(page.locator(".air .time").first, opaque=reduce)
    if reduce or more:
        clock = paint(page.locator(".upnext .glyph"))
        assert contrast(clock["fg"], clock["bg"]) >= 3
    if more:
        sync = paint(page.locator(".sync .sec .status:last-child .glyph"))
        assert contrast(sync["fg"], sync["bg"]) >= 3


def contrast(a, b):
    def luminance(rgba):
        assert rgba[3] == 255
        channels = [v / 255 for v in rgba[:3]]
        r, g, b = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in channels]
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    low, high = sorted((luminance(a), luminance(b)))
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("reduce", [False, True])
def test_increased_contrast_on_navigation_focus_and_sheet(downstream, tmp_path, screen: Page, scheme, reduce):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900001")
    settings = screen.get_by_role("button", name="Series Settings")
    expect(settings).to_be_visible()
    display(screen, scheme, more=True, reduce=reduce)
    nav = screen.get_by_role("navigation", name="DownStream")
    assert_material(nav, opaque=reduce)
    bg = paint(screen.locator(".app"))["bg"]
    bar = paint(nav)
    assert bar["edge"] >= 1 and contrast(bar["border"], bg) >= 3
    current = nav.locator("[aria-current]")
    selected = paint(current)
    assert contrast(selected["bg"], bg) >= 3
    assert contrast(selected["fg"], selected["bg"]) >= 7
    current.focus()
    focus = paint(current)
    assert focus["width"] >= 3 and contrast(focus["outline"], bg) >= 3

    settings.click()
    sheet = screen.get_by_role("dialog")
    expect(sheet).to_be_visible()
    screen.wait_for_function(SETTLED)
    panel = paint(sheet)
    assert panel["edge"] >= 1 and contrast(panel["border"], panel["bg"]) >= 3
    assert (paint(sheet, "::backdrop")["bg"][3] == 255) == reduce
    button = paint(sheet.get_by_role("button", name="Cancel"))
    assert button["width"] >= 1 and contrast(button["outline"], panel["bg"]) >= 3


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_increased_contrast_on_selected_device_count(downstream, tmp_path, page: Page, scheme):
    page.set_viewport_size({"width": 390, "height": 844})
    server = downstream(configured(tmp_path))
    server.log_in(page)
    devised(server)
    page.goto(f"{server.url}/#/services/devices")
    display(page, scheme, more=True)
    segment = page.locator(".seg label:has(:checked)")
    assert contrast(paint(segment.locator(".n"))["fg"], paint(segment)["bg"]) >= 7


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("both", [False, True])
def test_forced_colours_keep_navigation_and_selection_visible(downstream, tmp_path, page: Page, scheme, both):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/series")
    nav = page.get_by_role("navigation", name="DownStream")
    expect(nav).to_be_visible()
    display(page, scheme, forced=True, reduce=both, more=both)
    logo = paint(nav.locator(".wordmark"))
    assert contrast(logo["bg"], paint(page.locator(".app"))["bg"]) >= 3
    current = nav.locator("[aria-current]")
    expect(current.get_by_text("Series", exact=True)).to_have_css("text-decoration-line", "underline")
    current.focus()
    focus = paint(current)
    assert focus["width"] >= 2 and focus["outline"][3] > 0
    assert focus["outline"][:3] != paint(page.locator(".app"))["bg"][:3]

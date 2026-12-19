"""System display preferences on the rendered web app (#361)."""

from functools import partial

import pytest
from playwright.sync_api import Locator, Page, expect

from beta_harness import airing_this_week, checked, configured, devised, is_webkit, upgradable
from test_beta_bulk_episodes import ATVP_URL, open_episodes
from test_beta_catchup_stats import both_managed

SETTLED = "() => document.getAnimations().every(a => a.effect.getTiming().iterations === Infinity)"

# WebKit has no prefers-reduced-transparency, so only Chromium runs the cases that need it.
reduced = partial(pytest.param, marks=pytest.mark.only_browser("chromium"))


def display(page: Page, scheme: str, *, reduce=False, more=False, forced=False) -> None:
    features = {
        "prefers-color-scheme": scheme,
        "prefers-reduced-transparency": "reduce" if reduce else "no-preference",
        "prefers-contrast": "more" if more else "no-preference",
        "forced-colors": "active" if forced else "none",
    }
    if is_webkit(page):
        assert features.pop("prefers-reduced-transparency") == "no-preference"
        page.emulate_media(
            color_scheme=scheme, contrast=features["prefers-contrast"], forced_colors=features["forced-colors"]
        )
    else:  # Playwright's emulate_media doesn't expose reduced transparency.
        session = page.context.new_cdp_session(page)
        session.send("Emulation.setEmulatedMedia", {"features": [{"name": k, "value": v} for k, v in features.items()]})
    for name, value in features.items():
        query = f"({name}: {value})"
        assert page.evaluate("q => matchMedia(q).matches", query), query


PAINT = """(el, pseudo) => {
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
          border: rgba(s.borderTopColor), right: rgba(s.borderRightColor), bottom: rgba(s.borderBottomColor),
          edges: [s.borderTopWidth, s.borderRightWidth, s.borderBottomWidth, s.borderLeftWidth].map(parseFloat)};
}"""


def paint(target: Locator, pseudo=None) -> dict:
    expect(target).to_be_visible()
    return target.evaluate(PAINT, pseudo)


def assert_material(style: dict, *, opaque: bool) -> None:
    blur, alpha = style["blur"], style["bg"][3]
    if opaque:
        assert (blur, alpha) == ("none", 255)
    else:
        assert "blur(" in blur and 0 < alpha < 255


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("reduce,more", [(False, False), reduced(True, False), (False, True), reduced(True, True)])
@pytest.mark.parametrize("width", [390, 900, 1280])
def test_episodes_header_and_selection_bar(downstream, tmp_path, page: Page, scheme, reduce, more, width):
    page.set_viewport_size({"width": width, "height": 844})
    open_episodes(downstream, tmp_path, page)
    display(page, scheme, reduce=reduce, more=more)
    header = paint(page.locator(".eptop"), "::before")
    bar = paint(page.get_by_role("toolbar", name="Selection"))
    assert_material(header, opaque=reduce)
    assert_material(bar, opaque=reduce or width == 900)
    if reduce:
        assert (bar["bg"] == header["bg"]) == (width == 1280)
    if more:
        bg = paint(page.locator(".app"))["bg"]
        assert header["edges"][2] == 1 and contrast(header["bottom"], bg) >= 3
        if width == 1280:
            assert bar["edges"] == [0, 0, 1, 0]
            assert bar["bottom"] == header["bottom"]
        else:
            assert bar["edges"] == [1, 1, 1, 1] and contrast(bar["border"], bg) >= 3
    row = page.locator(".ep-row").filter(has_text="Missing").first
    row.get_by_role("checkbox").check()
    pill = paint(row.locator(".ep-pill"))
    selected = paint(row)
    if more:
        assert selected["width"] >= 1 and contrast(selected["outline"], selected["bg"]) >= 3
        assert pill["width"] >= 1 and contrast(pill["outline"], pill["bg"]) >= 3
        assert contrast(pill["fg"], pill["bg"]) >= 7
    else:
        assert selected["width"] == pill["width"] == 0


@pytest.mark.parametrize("route", ["catchup", "upgrades"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("more", [False, True])
@pytest.mark.parametrize("reduce", [False, reduced(True)])
def test_desktop_selection_bar_matches_page(downstream, tmp_path, page: Page, scheme, route, more, reduce):
    server = downstream(upgradable(tmp_path))
    server.log_in(page)
    if route == "upgrades":
        checked(server, page)
    page.goto(f"{server.url}/#/downloads/{route}")
    expect(page.get_by_role("heading", name="Harbor Lights")).to_be_visible()
    bar = page.get_by_role("toolbar", name="Selection")
    display(page, scheme, more=more)
    style = paint(bar)
    assert style["bg"][3] == 0
    if reduce:
        display(page, scheme, reduce=True, more=more)
        style = paint(bar)
        assert_material(style, opaque=True)
        assert style["bg"] == paint(page.locator(".app"))["bg"]
    if more:
        assert style["edges"] == [0, 0, 0, 0]


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_increased_contrast_on_selected_season_warning(downstream, tmp_path, page: Page, scheme):
    server = open_episodes(downstream, tmp_path, page, multi_season=True)
    server.downloader.tracks_payload_by_source[("ATVP", ATVP_URL)] = {"error": "Track probe timed out"}
    display(page, scheme, more=True)
    page.get_by_role("group", name="Bulk selection").get_by_role("button", name="Select All").click()
    page.get_by_role("toolbar", name="Selection").get_by_role("button", name="Choose Tracks").click()
    selected = page.get_by_role("tablist", name="Seasons").get_by_role("tab", selected=True)
    assert contrast(paint(selected.locator(".trk-dot"))["bg"], paint(selected)["bg"]) >= 3


def assert_artwork_badge(badge, *, reduce, more):
    assert_material(badge, opaque=reduce)
    assert (badge["width"] >= 1) == more
    if more:
        # White artwork gives the light edge its least contrast against the dark translucent fill.
        assert contrast(badge["outline"], over(badge["bg"], [255, 255, 255, 255])) >= 3


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("reduce,more", [(False, False), reduced(True, False), (False, True), reduced(True, True)])
def test_navigation_artwork_controls_and_badges(downstream, tmp_path, page: Page, scheme, reduce, more):
    page.set_viewport_size({"width": 390, "height": 844})
    server = downstream(both_managed(tmp_path))
    airing_this_week(server.sonarr)
    art = "/services/test-art.png"
    page.route(
        "**" + art, lambda r: r.fulfill(content_type="image/svg+xml", body='<svg xmlns="http://www.w3.org/2000/svg"/>')
    )
    images = [{"coverType": kind, "remoteUrl": art} for kind in ("fanart", "poster")]
    server.sonarr.changed[1] = {"images": images}
    server.sonarr.changed[2] = {"images": images, "monitored": False}
    server.log_in(page)
    page.goto(f"{server.url}/#/downloads/catchup")
    display(page, scheme, reduce=reduce, more=more)
    assert_material(paint(page.get_by_role("toolbar", name="Selection")), opaque=reduce)
    button = page.locator(".stage").get_by_role("button", name="Episodes", exact=True).first
    assert_material(paint(button), opaque=reduce)
    button.hover()
    page.wait_for_function(SETTLED)
    assert_material(paint(button), opaque=reduce)
    if more:
        page.goto(f"{server.url}/#/series")
        nav = page.get_by_role("navigation", name="DownStream")
        bg = paint(page.locator(".app"))["bg"]
        bar = paint(nav)
        assert bar["edges"][0] >= 1 and contrast(bar["border"], bg) >= 3


def over(foreground, background):
    assert background[3] == 255
    alpha = foreground[3] / 255
    return [round(f * alpha + b * (1 - alpha)) for f, b in zip(foreground[:3], background[:3])] + [255]


def contrast(a, b):
    def luminance(rgba):
        assert rgba[3] == 255
        channels = [v / 255 for v in rgba[:3]]
        r, g, b = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in channels]
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    low, high = sorted((luminance(a), luminance(b)))
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("reduce", [False, reduced(True)])
def test_increased_contrast_on_navigation_focus_and_sheet(downstream, tmp_path, screen: Page, scheme, reduce):
    server = downstream(configured(tmp_path))
    server.log_in(screen)
    screen.goto(f"{server.url}/#/series/900001")
    settings = screen.get_by_role("button", name="Series Settings")
    expect(settings).to_be_visible()
    display(screen, scheme, more=True, reduce=reduce)
    nav = screen.get_by_role("navigation", name="DownStream")
    bg = paint(screen.locator(".app"))["bg"]
    bar = paint(nav)
    assert bar["bg"][3] == 255
    if screen.viewport_size["width"] >= 701:
        assert bar["edges"][1] >= 1 and contrast(bar["right"], bg) >= 3
    else:
        assert bar["edges"][0] >= 1 and contrast(bar["border"], bg) >= 3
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
    assert panel["edges"][0] >= 1 and contrast(panel["border"], panel["bg"]) >= 3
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
@pytest.mark.parametrize(("reduce", "more"), [(False, False), (False, True), reduced(True, True)])
def test_forced_colours_keep_navigation_and_selection_visible(downstream, tmp_path, page: Page, scheme, reduce, more):
    server = downstream(configured(tmp_path))
    page.goto(server.url)
    display(page, scheme, forced=True, reduce=reduce, more=more)
    logo = paint(page.locator(".wordmark"))
    sign_in_bg = paint(page.locator(".setup-shell"))["bg"]
    assert contrast(logo["bg"], sign_in_bg) >= 3

    server.log_in(page)
    page.goto(f"{server.url}/#/series")
    page.reload()
    nav = page.get_by_role("navigation", name="DownStream")
    expect(nav).to_be_visible()
    bg = over(paint(nav)["bg"], paint(page.locator(".app"))["bg"])
    current = nav.locator("[aria-current]")
    expect(current.get_by_text("Library", exact=True)).to_have_css("text-decoration-line", "underline")
    current.focus()
    focus = paint(current)
    assert focus["width"] >= 2 and contrast(over(focus["outline"], bg), bg) >= 3

    page.set_viewport_size({"width": 390, "height": 844})
    nav = page.get_by_role("navigation", name="DownStream")
    current = nav.locator("[aria-current]")
    expect(current.get_by_text("Library", exact=True)).to_have_css("text-decoration-line", "underline")
    nav.get_by_role("link", name="Settings").click()
    current = nav.locator("[aria-current]")
    expect(current.get_by_text("Settings", exact=True)).to_have_css("text-decoration-line", "underline")

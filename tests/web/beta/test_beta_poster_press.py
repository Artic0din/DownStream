"""Press feedback on the Series and Movies shelves (#362)."""

import re

import pytest
from playwright.sync_api import Page, expect

from beta_harness import FILM, tab_key, with_radarr


@pytest.fixture(params=[("series", "Harbor Lights"), ("movies", "The Long Harbor")], ids=["series", "movies"])
def tile(request, downstream, tmp_path, page: Page):
    shelf, title = request.param
    server = downstream(with_radarr(tmp_path))
    server.sonarr.radarr = [FILM]
    server.log_in(page)
    page.goto(f"{server.url}/#/{shelf}")
    return page.get_by_role("link", name=re.compile(f"^{title}"))


def test_press_overrides_hover_until_release(page, tile):
    poster = tile.locator(".lib-poster")
    tile.evaluate("a => a.addEventListener('click', e => e.preventDefault(), {once: true})")  # stay on the shelf
    poster.hover()
    expect(poster).to_have_css("scale", "1.03")
    page.mouse.down()
    expect(poster).to_have_css("scale", "0.96")
    page.mouse.up()
    expect(poster).to_have_css("scale", "1.03")
    page.mouse.down()
    expect(poster).to_have_css("scale", "0.96")
    page.mouse.move(0, 0)
    page.mouse.up()
    expect(poster).to_have_css("scale", "none")


@pytest.mark.browser_context_args(reduced_motion="reduce")
def test_reduced_motion_dims_the_pressed_poster_without_moving_it(page, tile):
    poster = tile.locator(".lib-poster")
    poster.hover()
    expect(poster).to_have_css("scale", "none")
    expect(poster).to_have_css("opacity", "1")
    page.mouse.down()
    expect(poster).to_have_css("opacity", "0.8")
    expect(poster).to_have_css("scale", "none")
    page.mouse.move(0, 0)
    page.mouse.up()
    expect(poster).to_have_css("opacity", "1")


@pytest.mark.only_browser("chromium")
@pytest.mark.browser_context_args(has_touch=True, viewport={"width": 390, "height": 844})
def test_touch_press_cancels_without_hover_and_a_tap_opens_the_title(page, tile):
    poster = tile.locator(".lib-poster")
    poster.hover()
    poster.evaluate("p => Promise.all(p.getAnimations().map(a => a.finished))")
    expect(poster).to_have_css("scale", "none")
    box = poster.bounding_box()
    point = {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}
    session = page.context.new_cdp_session(page)
    session.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [point]})
    expect(poster).to_have_css("scale", "0.96")
    session.send("Input.dispatchTouchEvent", {"type": "touchCancel", "touchPoints": []})
    expect(poster).to_have_css("scale", "none")
    destination = tile.evaluate("a => a.href")
    poster.tap()
    expect(page).to_have_url(destination)


def test_keyboard_focus_outlines_the_tile_and_enter_opens_the_title(page, tile):
    destination = tile.evaluate("a => a.href")
    tile.focus()
    page.keyboard.press(f"Shift+{tab_key(page)}")
    page.keyboard.press(tab_key(page))
    expect(tile).to_be_focused()
    expect(tile).to_have_css("outline-style", "solid")
    page.keyboard.press("Enter")
    expect(page).to_have_url(destination)

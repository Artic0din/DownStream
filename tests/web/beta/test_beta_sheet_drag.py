"""Dragging a mobile sheet by its handle (#357)."""

import time

import pytest
from playwright.sync_api import Locator, Page, expect

from beta_harness import configured


@pytest.fixture
def mobile(downstream, tmp_path, page: Page):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.set_viewport_size({"width": 390, "height": 844})
    return server.url


@pytest.fixture
def settings(page: Page, mobile):
    page.goto(f"{mobile}/#/series/900001")
    page.get_by_role("button", name="Series Settings").click()
    sheet = page.get_by_role("dialog", name="Harbor Lights Settings")
    expect(sheet.locator(".grab")).to_be_visible()
    settle(sheet)
    return sheet


def settle(sheet: Locator):
    sheet.evaluate("d => Promise.all(d.getAnimations().map(a => a.finished))")


def grab(page: Page, sheet: Locator, offset=2):
    box = sheet.locator(".grab").bounding_box()
    x, y = box["x"] + 10, box["y"] + offset
    page.mouse.move(x, y)
    page.mouse.down()
    return x, y


def pull(page: Page, sheet: Locator):
    top = sheet.bounding_box()["y"]
    x, y = grab(page, sheet)
    page.mouse.move(x + 90, y + 250, steps=8)
    assert sheet.bounding_box()["y"] == pytest.approx(top + 250, abs=1)
    page.mouse.up()


def test_drag_outside_handle_dismisses_and_reopens_at_rest(page, settings):
    top = settings.bounding_box()["y"]
    pull(page, settings)
    expect(settings).to_be_hidden()
    opener = page.get_by_role("button", name="Series Settings")
    expect(opener).to_be_focused()
    opener.click()
    settle(settings)
    assert settings.bounding_box()["y"] == top


@pytest.fixture
def touch(page, settings):
    session = page.context.new_cdp_session(page)
    box = settings.locator(".grab").bounding_box()
    start = time.time()

    def send(event, ms, *offsets):
        points = [{"id": i, "x": box["x"] + 10 + 8 * i, "y": box["y"] + 2 + dy} for i, dy in enumerate(offsets)]
        session.send(
            "Input.dispatchTouchEvent", {"type": "touch" + event, "timestamp": start + ms / 1000, "touchPoints": points}
        )
        if event == "Move":
            page.evaluate("new Promise(requestAnimationFrame)")

    return send


@pytest.mark.only_browser("chromium")
@pytest.mark.browser_context_args(has_touch=True)
def test_short_drag_returns_after_a_pause_but_a_flick_closes(settings, touch):
    top = settings.bounding_box()["y"]
    touch("Start", 0, 0)
    touch("Move", 40, 60)
    assert settings.bounding_box()["y"] == pytest.approx(top + 60, abs=1)
    touch("End", 300)
    settle(settings)
    assert settings.bounding_box()["y"] == top
    touch("Start", 600, 0)
    touch("Move", 900, 5)
    touch("Move", 930, 60)
    touch("End", 940)
    expect(settings).to_be_hidden()


@pytest.mark.only_browser("chromium")
@pytest.mark.browser_context_args(has_touch=True)
def test_upward_resistance_and_reversing_a_long_pull(settings, touch):
    top = settings.bounding_box()["y"]
    touch("Start", 0, 0)
    touch("Move", 40, -36)
    assert top - 36 < settings.bounding_box()["y"] < top
    touch("Move", 200, 250)
    assert settings.bounding_box()["y"] == pytest.approx(top + 250, abs=1)
    touch("Move", 230, 175)
    assert settings.bounding_box()["y"] == pytest.approx(top + 175, abs=1)
    touch("End", 240)
    settle(settings)
    assert settings.bounding_box()["y"] == top


def test_regrab_starts_at_the_live_position(page, settings):
    top = settings.bounding_box()["y"]
    x, y = grab(page, settings)
    page.mouse.move(x, y + 120)
    page.mouse.move(x, y + 90)
    page.mouse.up()
    settings.evaluate("""d => {
        for (const a of d.getAnimations()) {
            a.pause();
            a.currentTime = a.effect.getTiming().duration / 4;
        }
    }""")
    midway = settings.bounding_box()["y"]
    assert top < midway < top + 90
    x, y = grab(page, settings)
    page.mouse.move(x, y + 15)
    assert settings.bounding_box()["y"] == pytest.approx(midway + 15, abs=1)
    page.mouse.up()
    settle(settings)
    assert settings.bounding_box()["y"] == top


@pytest.mark.only_browser("chromium")
@pytest.mark.browser_context_args(has_touch=True)
def test_only_the_first_finger_drags_and_cancellation_resets(settings, touch):
    top = settings.bounding_box()["y"]
    touch("Start", 0, 0)
    touch("Move", 60, 70)
    touch("Start", 80, 70, 70)
    touch("Move", 100, 70, 240)
    assert settings.bounding_box()["y"] == pytest.approx(top + 70, abs=1)
    touch("Move", 140, 190, 240)
    assert settings.bounding_box()["y"] == pytest.approx(top + 190, abs=1)
    touch("Cancel", 150)
    settle(settings)
    assert settings.bounding_box()["y"] == top
    touch("Start", 500, 0)
    touch("Move", 900, 250)
    touch("End", 1100)
    expect(settings).to_be_hidden()


def test_choose_tracks_drag_cancels_and_restores_focus(page, mobile):
    from beta_harness import vite_asset

    drag_js = vite_asset("drag.js")
    requests = []
    page.on("request", lambda request: requests.append(request.url.partition("?")[0]))
    page.goto(f"{mobile}/#/series/900001/episodes")
    page.locator('.tick[value="1003"]').check()
    opener = page.get_by_role("button", name="Choose Tracks")
    assert f"{mobile}{drag_js}" not in requests
    opener.click()
    sheet = page.get_by_role("dialog", name="Choose Tracks")
    expect(sheet.locator(".grab")).to_be_visible()
    assert f"{mobile}{drag_js}" in requests
    settle(sheet)
    x, y = grab(page, sheet)
    page.mouse.move(x, y + 200)
    page.mouse.up()
    expect(sheet).to_be_hidden()
    expect(opener).to_be_focused()
    expect(page.locator('.tick[value="1003"]')).to_be_checked()


@pytest.mark.parametrize("request_close", [True, False], ids=["native", "fallback"])
def test_dirty_drag_keeps_the_draft_and_a_pending_save_cannot_be_dismissed(page, settings, request_close):
    if not request_close:
        page.evaluate("delete HTMLDialogElement.prototype.requestClose")
    saves = []
    page.route("**/api/ui/config", lambda r: saves.append(r) if r.request.method == "PUT" else r.fallback())
    top = settings.bounding_box()["y"]
    settings.get_by_text("Naming", exact=True).click()
    pattern = settings.get_by_label("File Name Pattern")
    pattern.fill("Drag draft")
    pull(page, settings)
    prompt = page.get_by_role("dialog", name="Save Changes to Series Settings?")
    keep = prompt.get_by_role("button", name="Continue Editing")
    expect(keep).to_be_focused()
    keep.press("Enter")
    settle(settings)
    assert settings.bounding_box()["y"] == top
    expect(pattern).to_have_value("Drag draft")
    expect(pattern).to_be_focused()
    assert not saves

    pull(page, settings)
    with page.expect_request("**/api/ui/config"):
        prompt.get_by_role("button", name="Save Changes").click()
    settle(settings)
    pull(page, settings)
    settle(settings)
    expect(prompt).to_be_hidden()
    assert settings.bounding_box()["y"] == top
    expect(pattern).to_have_value("Drag draft")
    assert saves[0].request.post_data_json["series"]["900001"]["file_name"] == "Drag draft"
    with page.expect_response("**/api/ui/config") as response:
        saves[0].continue_()
    assert response.value.ok
    expect(settings).to_be_hidden()
    assert len(saves) == 1


@pytest.mark.only_browser("chromium")
@pytest.mark.browser_context_args(has_touch=True)
def test_touch_scrolls_the_form_without_moving_the_sheet(page, settings):
    top = settings.bounding_box()["y"]
    form = settings.locator(".series-settings")
    box = form.bounding_box()
    expect(form).to_have_js_property("scrollTop", 0)
    session = page.context.new_cdp_session(page)
    for index, offset in enumerate((0, 40, 90, 160, 220)):
        point = {"x": box["x"] + 12, "y": box["y"] + 400 - offset}
        session.send(
            "Input.dispatchTouchEvent", {"type": "touchMove" if index else "touchStart", "touchPoints": [point]}
        )
    session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    expect(form).not_to_have_js_property("scrollTop", 0)
    assert settings.bounding_box()["y"] == top


@pytest.mark.browser_context_args(reduced_motion="reduce")
def test_reduced_motion_keeps_direct_drag_and_skips_sliding_back(page, settings):
    top = settings.bounding_box()["y"]
    x, y = grab(page, settings)
    page.mouse.move(x, y + 20)
    assert settings.bounding_box()["y"] == pytest.approx(top + 20, abs=1)
    page.mouse.up()
    assert settings.bounding_box()["y"] == top
    pull(page, settings)
    expect(settings).to_be_hidden()


def test_desktop_keeps_normal_dialog_controls(page, settings):
    x, y = grab(page, settings)
    page.mouse.move(x, y + 200)
    page.set_viewport_size({"width": 1280, "height": 800})
    expect(settings.locator(".grab")).to_be_hidden()
    page.mouse.up()
    settle(settings)
    box = settings.bounding_box()
    assert box["y"] + box["height"] / 2 == pytest.approx(400, abs=1)
    x, y = box["x"] + box["width"] / 2, box["y"] + 12
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x, y + 250)
    assert settings.bounding_box() == box
    page.mouse.up()
    page.keyboard.press("Escape")
    opener = page.get_by_role("button", name="Series Settings")
    expect(opener).to_be_focused()
    opener.press("Enter")
    settings.get_by_role("button", name="Cancel").click()
    expect(settings).to_be_hidden()


def test_the_handle_accepts_a_press_just_below_the_grip(page, settings):
    top = settings.bounding_box()["y"]
    x, y = grab(page, settings, offset=16)
    page.mouse.move(x, y + 250)
    assert settings.bounding_box()["y"] == pytest.approx(top + 250, abs=1)
    page.keyboard.press("Escape")
    expect(settings).to_be_hidden()
    page.mouse.up()
    page.get_by_role("button", name="Series Settings").click()
    settle(settings)
    assert settings.bounding_box()["y"] == top


@pytest.fixture
def folders(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["settings"]["upgrade_mode"] = "add_track"
    server = downstream(config)
    server.log_in(page)
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{server.url}/#/settings/audio")
    return page.get_by_role("button", name="Browse DownStream’s folders")


def test_folder_listing_replaces_a_dragged_sheet_at_rest(page, folders):
    requests = []
    page.route("**/api/library/browse?*", lambda route: requests.append(route))
    folders.click()
    sheet = page.get_by_role("dialog", name="As DownStream Sees It")
    settle(sheet)
    expect(sheet.locator(".grab")).to_be_visible()
    x, y = grab(page, sheet)
    page.mouse.move(x, y + 180)
    assert sheet.bounding_box()["y"] > y + 150
    requests[0].fulfill(json={"path": "/", "parent": None, "dirs": ["/Library"]})
    expect(sheet.get_by_role("button", name="Library")).to_be_visible()
    page.mouse.up()
    settle(sheet)
    box = sheet.bounding_box()
    assert box["y"] + box["height"] == pytest.approx(844, abs=1)
    pull(page, sheet)
    expect(sheet).to_be_hidden()


def test_a_slow_first_load_shows_the_grip_only_when_it_can_drag(page, folders):
    expect(folders).to_be_visible()
    page.route(
        "**/api/library/browse?*", lambda route: route.fulfill(json={"path": "/", "parent": None, "dirs": ["/Library"]})
    )
    from beta_harness import vite_asset

    scripts = []
    page.route(f"**{vite_asset('drag.js')}", lambda route: scripts.append(route))
    folders.click()
    sheet = page.get_by_role("dialog", name="As DownStream Sees It")
    expect(sheet.get_by_role("button", name="Library")).to_be_visible()
    settle(sheet)
    top = sheet.bounding_box()["y"]
    grip = sheet.locator(".grab")
    expect(grip).to_be_hidden()
    for script in scripts:
        script.continue_()
    expect(grip).to_be_visible()
    assert sheet.bounding_box()["y"] == top
    pull(page, sheet)
    expect(sheet).to_be_hidden()

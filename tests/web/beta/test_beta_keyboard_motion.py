"""Keyboard actions are immediate, even when alternating with mouse and touch in one session."""

import pytest
from playwright.sync_api import Locator, Page, expect

from beta_harness import configured, is_webkit


def open_screen(downstream, tmp_path, page: Page, preference="no-preference", path="series/900001") -> None:
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.emulate_media(reduced_motion=preference)
    page.goto(f"{server.url}/#/{path}")
    page.evaluate("""() => {
        window.motion = [];
        document.addEventListener('transitionrun', e => {
            if (e.target.matches('dialog')) motion.push('dialog-' + e.propertyName);
            else if (e.target.closest('dialog, [role=switch], button[aria-expanded]')) motion.push(e.propertyName);
        });
        document.addEventListener('animationstart', e => {
            if (e.pseudoElement.startsWith('::view-transition')) motion.push(e.pseudoElement);
        });
    }""")


def motion(page: Page) -> list[str]:
    # A transition can have finished before Playwright sees the new focus. Read the events after paint.
    return page.evaluate("""async () => {
        await new Promise(requestAnimationFrame);
        await new Promise(requestAnimationFrame);
        return motion.splice(0);
    }""")


def expect_visible_focus(target: Locator) -> None:
    expect(target).to_be_focused()
    assert target.evaluate("""el => {
        const style = getComputedStyle(el);
        const pen = document.createElement('canvas').getContext('2d');
        pen.fillStyle = style.outlineColor;
        pen.fillRect(0, 0, 1, 1);
        return el.matches(':focus-visible') && style.outlineWidth !== '0px' && pen.getImageData(0, 0, 1, 1).data[3] > 0;
    }""")


@pytest.mark.browser_context_args(has_touch=True)
@pytest.mark.parametrize("preference", ["no-preference", "reduce"])
def test_series_settings_skips_keyboard_motion_and_restores_pointer_feedback(downstream, tmp_path, page, preference):
    open_screen(downstream, tmp_path, page, preference)
    settings = page.get_by_role("button", name="Series Settings")
    sheet = page.get_by_role("dialog", name="Harbor Lights Settings")

    settings.press("Enter")
    expect(sheet.get_by_role("heading", name="Harbor Lights Settings")).to_be_focused()
    assert motion(page) == []
    page.keyboard.press("Escape")
    expect_visible_focus(settings)
    assert motion(page) == []

    for activate in (settings.click, settings.tap):
        activate()
        expect(sheet).to_be_visible()
        opening = motion(page)
        assert ("dialog-opacity" in opening) == (preference == "no-preference")
        assert ("dialog-translate" in opening) == (preference == "no-preference")
        if is_webkit(page):  # Safari didn't focus the button it clicked, so open the sheet again from the keyboard
            page.keyboard.press("Escape")
            expect(sheet).to_be_hidden()
            settings.press("Enter")
            expect(sheet).to_be_visible()
        page.keyboard.press("Escape")
        expect_visible_focus(settings)
        assert motion(page) == []


def test_space_changes_a_setting_and_save_announces_it_without_motion(downstream, tmp_path, page):
    open_screen(downstream, tmp_path, page)
    settings = page.get_by_role("button", name="Series Settings")
    sheet = page.get_by_role("dialog", name="Harbor Lights Settings")

    settings.press("Space")
    skip = sheet.get_by_role("switch", name="Skip Quality Upgrades")
    skip.press("Space")
    expect(skip).to_be_checked()
    assert motion(page) == []
    sheet.get_by_role("button", name="Save", exact=True).press("Enter")
    expect(page.get_by_role("status").filter(has_text="Saved")).to_be_visible()
    expect(sheet).to_be_hidden()
    assert motion(page) == []
    settings.press("Space")
    expect(skip).to_be_checked()


def test_space_cancels_a_confirmation_without_a_press_or_dismissal_animation(downstream, tmp_path, page):
    from beta_harness import seed_downloads

    seed_downloads(tmp_path)
    open_screen(downstream, tmp_path, page, path="downloads")
    clear_hist = page.get_by_role("button", name="Clear History")
    cancel = page.get_by_role("alertdialog").get_by_role("button", name="Cancel")
    clear_hist.evaluate("""button => button.addEventListener('transitionrun', e => {
        if (e.target === button && !e.pseudoElement) motion.push('button-' + e.propertyName);
    })""")

    clear_hist.press("Space")
    expect_visible_focus(cancel)
    assert motion(page) == []
    page.keyboard.down("Space")
    assert motion(page) == []
    page.keyboard.up("Space")
    expect_visible_focus(clear_hist)
    assert motion(page) == []

    clear_hist.hover()
    page.mouse.down()
    assert "button-scale" in motion(page)
    expect(clear_hist).to_have_css("scale", "0.96")
    page.mouse.up()
    expect(cancel).to_be_focused()
    assert "dialog-scale" in motion(page)


@pytest.mark.parametrize("preference", ["no-preference", "reduce"])
@pytest.mark.parametrize("click_during_load", [False, True])
def test_screen_changes_crossfade_only_for_pointer_navigation(
    downstream, tmp_path, screen, preference, click_during_load
):
    page = screen
    open_screen(downstream, tmp_path, page, preference)
    nav = page.get_by_role("navigation", name="DownStream")

    schedule = nav.get_by_role("link", name="Schedule")
    if click_during_load:
        from beta_harness import vite_asset

        schedule_chunk = vite_asset("schedule.js")
        held = []
        page.route(f"**{schedule_chunk}", lambda route: held.append(route))
        with page.expect_request(f"**{schedule_chunk}"):
            schedule.press("Enter")
        for _ in range(100):
            if held:
                break
            page.wait_for_timeout(50)
        assert len(held) == 1, f"Expected Playwright to hold the Schedule chunk {schedule_chunk}"
        page.get_by_role("heading", name="Harbor Lights", exact=True).click()
        held[0].continue_()
    else:
        schedule.press("Enter")
    expect(page.get_by_role("heading", name="Schedule", exact=True)).to_be_focused()
    assert page.url.endswith("/#/schedule")
    page.wait_for_function("() => !document.documentElement.matches(':active-view-transition')")
    assert motion(page) == []

    nav.get_by_role("link", name="Library").click()
    expect(page).to_have_title("Series – DownStream")
    page.wait_for_function("() => !document.documentElement.matches(':active-view-transition')")
    assert ("::view-transition-new(root)" in motion(page)) == (preference == "no-preference")


def test_clicking_discard_keeps_the_keyboard_destination_immediate(downstream, tmp_path, page):
    open_screen(downstream, tmp_path, page, path="settings/connections")
    page.get_by_role("region", name="Downloader").get_by_label("Cache Folder").fill("/srv/cache-1")
    page.get_by_role("navigation", name="DownStream").get_by_role("link", name="Schedule").press("Enter")
    page.get_by_role("button", name="Discard Changes").click()
    expect(page.get_by_role("heading", name="Schedule", exact=True)).to_be_focused()
    page.wait_for_function("() => !document.documentElement.matches(':active-view-transition')")
    assert not any(event.startswith("::view-transition") for event in motion(page))


def test_space_toggles_a_settings_switch_immediately_and_click_animates_it(downstream, tmp_path, page):
    open_screen(downstream, tmp_path, page, path="settings/downloader")
    switch = page.get_by_role("switch", name="Include Group Tag in Name")
    initial = switch.is_checked()
    switch.press("Space")
    assert switch.is_checked() != initial
    assert motion(page) == []
    switch.click()
    assert switch.is_checked() == initial
    assert "translate" in motion(page)


def test_episode_season_collapses_immediately_by_keyboard_and_animates_on_click(downstream, tmp_path, page):
    open_screen(downstream, tmp_path, page, path="series/900001/episodes")
    collapse = page.get_by_role("button", name="Collapse Season 1")
    expand = page.get_by_role("button", name="Expand Season 1")
    collapse.press("Space")
    expect_visible_focus(expand)
    assert motion(page) == []
    expand.click()
    expect(collapse).to_be_visible()
    assert "rotate" in motion(page)

import pytest
from playwright.sync_api import Page, expect

from beta_harness import ask_audio, configured, with_radarr


@pytest.mark.parametrize("movies", [False, True])
def test_sidebar_keeps_the_selected_label_and_badge_together_at_double_text(downstream, tmp_path, page: Page, movies):
    # The hourly sweep would download the missing S01E04 and the badge would no longer be exactly one.
    server = downstream(with_radarr(tmp_path) if movies else configured(tmp_path), sweep=False)
    server.log_in(page)
    ask_audio()
    page.set_viewport_size({"width": 700, "height": 844})
    page.goto(f"{server.url}/#/downloads/languages")
    page.evaluate("document.documentElement.style.fontSize = '200%'")
    expect(page.get_by_role("heading", name="Languages", exact=True)).to_be_visible()

    page.set_viewport_size({"width": 701, "height": 844})
    nav = page.get_by_role("navigation", name="DownStream")
    expect(nav.get_by_role("link")).to_have_count(5)
    for name in ("Home", "Library", "Schedule", "Downloads", "Settings"):
        expect(nav.get_by_role("link", name=name, exact=False)).to_be_visible()

    # Languages routes under Settings, carrying the audio-question badge on the compact 86px rail.
    settings_link = nav.get_by_role("link", name="Settings, 1 needs you", exact=True)
    expect(settings_link).to_have_attribute("aria-current", "page")
    label = settings_link.get_by_text("Settings", exact=True)
    badge = settings_link.get_by_text("1", exact=True)
    expect(label).to_be_visible()
    expect(badge).to_be_in_viewport(ratio=1)
    text, count, selection = label.bounding_box(), badge.bounding_box(), settings_link.bounding_box()
    assert selection["x"] <= text["x"] and text["x"] + text["width"] <= selection["x"] + selection["width"]
    assert selection["y"] <= text["y"] and text["y"] + text["height"] <= selection["y"] + selection["height"]
    assert selection["x"] <= count["x"] and count["x"] + count["width"] <= selection["x"] + selection["width"]
    assert selection["y"] <= count["y"] and count["y"] + count["height"] <= selection["y"] + selection["height"]
    assert nav.evaluate("nav => nav.scrollWidth - nav.clientWidth") == 0

    downloads_link = nav.get_by_role("link", name="Downloads", exact=True)
    downloads_link.click()
    expect(downloads_link).to_have_attribute("aria-current", "page")
    expect(nav.locator("[aria-current]")).to_have_count(1)
    assert nav.evaluate("nav => nav.scrollWidth - nav.clientWidth") == 0

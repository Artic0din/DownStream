import pytest
from playwright.sync_api import Page, expect

from beta_harness import ask_audio, configured, with_radarr


@pytest.mark.parametrize("movies", [False, True])
def test_sidebar_keeps_the_selected_label_and_badge_together_at_double_text(downstream, tmp_path, page: Page, movies):
    # The hourly sweep would download the missing S01E04 and the badge would no longer be exactly one.
    server = downstream(with_radarr(tmp_path) if movies else configured(tmp_path), sweep=False)
    server.log_in(page)
    ask_audio()
    page.set_viewport_size({"width": 799, "height": 844})
    page.goto(f"{server.url}/#/downloads/languages")
    page.evaluate("document.documentElement.style.fontSize = '200%'")
    expect(page.get_by_role("heading", name="Languages", exact=True)).to_be_visible()

    page.set_viewport_size({"width": 800, "height": 844})
    nav = page.get_by_role("navigation", name="DownStream")
    expect(nav.get_by_role("link", name="Movies")).to_have_count(int(movies))
    for name in ("Languages", "Downloads"):
        link = nav.get_by_role("link", name=f"{name}, 1 needs you", exact=True)
        if name == "Downloads":
            link.click()
        expect(link).to_have_attribute("aria-current", "page")
        label = link.get_by_text(name, exact=True)
        badge = link.get_by_text("1", exact=True)
        expect(label).to_have_css("font-size", "28px")
        expect(badge).to_be_in_viewport(ratio=1)
        text, count, selection = label.bounding_box(), badge.bounding_box(), link.bounding_box()
        assert selection["x"] <= text["x"] < text["x"] + text["width"] <= count["x"]
        assert count["x"] + count["width"] <= selection["x"] + selection["width"]
        assert selection["y"] <= count["y"]
        assert count["y"] + count["height"] <= selection["y"] + selection["height"]
        assert nav.evaluate("nav => nav.scrollWidth - nav.clientWidth") == 0

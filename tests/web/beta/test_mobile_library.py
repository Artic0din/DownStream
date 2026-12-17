"""Mobile Home and Library with more than one service per title."""

import pytest
from playwright.sync_api import expect

from beta_harness import configured


def assert_logo_fits(page, selector):
    logo = page.locator(selector).first
    expect(logo).to_be_visible()
    logo.evaluate("img => img.decode()")
    assert logo.evaluate("""img => {
        const box = img.closest(".home-svc-btn, .lib-meta .service-logo").getBoundingClientRect();
        const rect = img.getBoundingClientRect();
        return rect.width <= box.width && rect.height <= box.height;
    }""")


def assert_no_sideways_scroll(page):
    assert page.locator(".scroll").evaluate("el => el.scrollWidth - el.clientWidth") == 0


@pytest.mark.parametrize("width", [390, 670])
def test_mobile_service_logos(downstream, tmp_path, page, width):
    page.set_viewport_size({"width": width, "height": 800})
    server = downstream(configured(tmp_path))
    server.log_in(page)

    def managed_series(route):
        response = route.fetch()
        data = response.json()
        show = data["series"][0]
        sources = [{"service": tag} for tag in ("ATVP", "DSNP", "NF", "STAN", "BINGE", "AMZN", "HULU")]
        data["series"] = [dict(show, id=i, tvdbId=900000 + i, title=f"Show {i:03}") for i in range(1, 41)]
        data["config"]["series"] = {str(s["tvdbId"]): {"sources": sources} for s in data["series"]}
        route.fulfill(response=response, json=data)

    page.route("**/api/state", managed_series)
    page.goto(server.url)
    assert_logo_fits(page, ".home-svc-btn img")
    assert_no_sideways_scroll(page)
    page.get_by_role("navigation").get_by_role("link", name="Library").click()
    expect(page.locator(".lib-meta").first.locator(".service-logo")).to_have_count(7)
    assert_no_sideways_scroll(page)
    assert_logo_fits(page, ".lib-meta .service-logo[data-tag=ATVP] img")
    assert page.locator(".scroll").evaluate("el => { el.scrollTop = 100; return el.scrollTop > 0 }")

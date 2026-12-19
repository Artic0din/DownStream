"""Home and Library with multiple services per title and more posters than fit on screen."""

import pytest
from playwright.sync_api import expect

from beta_harness import FILM, configured, series, vite_asset, with_radarr


def assert_logos_fit(page, selector):
    group = page.locator(selector).first
    expect(group.locator("img").first).to_be_visible()
    group.evaluate("el => Promise.all([...el.querySelectorAll('img')].map(img => img.decode()))")
    assert group.evaluate("""el => {
        const box = el.getBoundingClientRect();
        return [...el.querySelectorAll("img")].every(img => {
            const slot = img.parentElement.getBoundingClientRect();
            const rect = img.getBoundingClientRect();
            return rect.width > 0 && rect.height > 0 && rect.width <= slot.width + 0.5 &&
                rect.height <= slot.height + 0.5 && rect.left >= box.left - 0.5 &&
                rect.right <= box.right + 0.5 && rect.top >= box.top - 0.5 && rect.bottom <= box.bottom + 0.5;
        });
    }""")


def assert_no_sideways_scroll(page):
    for selector in ("html", ".scroll"):
        assert page.locator(selector).evaluate("el => el.scrollWidth - el.clientWidth") == 0


def test_library_preloads_the_other_tab_without_fetching_its_data(downstream, tmp_path, page):
    server = downstream(with_radarr(tmp_path), sweep=False)
    server.sonarr.radarr = [FILM]
    server.log_in(page)
    requests = []
    page.on("request", lambda req: requests.append(req.url))
    script = server.url + vite_asset("movies.js")
    with page.expect_response(script, timeout=5000) as preloaded:
        page.goto(f"{server.url}/#/series")
    assert preloaded.value.ok
    expect(page.get_by_role("searchbox", name="Filter TV Shows")).to_be_visible()
    assert server.url + "/api/movies" not in requests
    page.get_by_role("button", name="Movies", exact=True).click()
    expect(page.get_by_role("link", name=FILM["title"])).to_be_visible()
    assert requests.count(script) == 1


@pytest.mark.parametrize("width", [320, 390, 670, 761, 1280])
def test_mobile_service_logos(downstream, tmp_path, page, width, monkeypatch):
    page.set_viewport_size({"width": width, "height": 800})
    config = configured(tmp_path)
    sources = [{"service": tag} for tag in ("ATVP", "DSNP", "NF", "STAN", "BINGE", "AMZN", "HMAX")]
    config["series"] = {900000 + i: {"sources": sources} for i in range(1, 41)}
    server = downstream(config)
    show = server.web.series_entry(series(1))
    shows = [dict(show, id=i, tvdbId=900000 + i, title=f"Show {i:03}") for i in range(1, 41)]
    monkeypatch.setattr(server.web, "sonarr_series", lambda: shows)
    server.log_in(page)
    page.goto(server.url)
    assert_logos_fit(page, ".home-svc-btn")
    assert_no_sideways_scroll(page)
    page.get_by_role("button", name="Search everything").click()
    page.locator(".gs-input").fill("Show 001")
    expect(page.locator(".gs-svcs .service-logo")).to_have_count(7)
    assert_logos_fit(page, ".gs-svcs")
    assert page.locator(".gs-copy").evaluate("el => el.clientWidth >= 90")
    page.get_by_role("dialog").get_by_role("button", name="Close", exact=True).click()
    page.get_by_role("navigation").get_by_role("link", name="Library").click()
    for selector in (".lib-meta", ".lib-row-logos"):
        if selector == ".lib-row-logos":
            page.get_by_role("button", name="List view").click()
        expect(page.locator(selector).first.locator(".service-logo")).to_have_count(7)
        assert_no_sideways_scroll(page)
        assert_logos_fit(page, selector)
        assert page.locator(".scroll").evaluate("el => { el.scrollTop = 100; return el.scrollTop > 0 }")
        page.locator(".scroll").evaluate("el => el.scrollTop = 0")


@pytest.mark.parametrize("section", ["series", "movies"])
@pytest.mark.parametrize("view", ["Grid", "List"])
def test_large_library_defers_distant_posters_and_restores_position(
    downstream, tmp_path, page, monkeypatch, section, view
):
    page.set_viewport_size({"width": 670, "height": 820})
    server = downstream(with_radarr(tmp_path))
    show = server.web.series_entry(series(1))
    shows = []
    for i in range(1, 360):
        poster = f"/services/ATVP.png?poster={i}"
        shows.append(dict(show, id=i, tvdbId=900000 + i, title=f"Show {i:03}", poster=poster))
        server.sonarr.radarr.append(
            dict(
                FILM,
                id=i,
                tmdbId=700000 + i,
                title=f"Film {i:03}",
                images=[{"coverType": "poster", "remoteUrl": poster}],
            )
        )
    monkeypatch.setattr(server.web, "sonarr_series", lambda: shows)
    requested = set()
    page.on("request", lambda req: requested.add(req.url) if "?poster=" in req.url else None)
    server.log_in(page)
    page.goto(f"{server.url}/#/{section}")
    page.get_by_role("button", name=f"{view} view").click()
    first = page.locator(".lib-open img").first
    expect(first).to_be_in_viewport()
    first.evaluate("img => img.decode()")
    expect(page.locator(".lib-pos-text")).to_have_text("Title 1 of 359")
    links = page.locator(".lib-open")
    expect(links).to_have_count(48)
    assert server.url + "/services/ATVP.png?poster=359" not in requested

    search = page.get_by_role("searchbox")
    search.fill("358")
    expect(page.locator(".lib-open")).to_have_count(1)
    expect(page.locator(".lib-open")).to_contain_text("358")
    search.clear()
    expect(page.locator(".lib-pos-text")).to_have_text("Title 1 of 359")

    # Returning halfway through a batch must restore its depth without mounting the full catalogue.
    links.nth(47).evaluate("el => el.scrollIntoView({block: 'center'})")
    expect(links).to_have_count(96)
    links.nth(59).evaluate("el => el.scrollIntoView({block: 'center'})")
    scroll = page.locator(".scroll")

    def open_and_record_position(link):
        # Lazy posters can resize rows between scrollIntoView and the navigation click.
        position = link.evaluate_handle("""link => {
            const position = {};
            link.addEventListener("click", () => {
                position.top = document.querySelector(".scroll").scrollTop;
            }, {once: true});
            return position;
        }""")
        link.click()
        return position.json_value()["top"]

    home = page.get_by_role("navigation").get_by_role("link", name="Home")
    halfway = open_and_record_position(home)
    expect(page.get_by_role("heading", name="Home", exact=True)).to_be_visible()
    requested.clear()  # Back creates new images, some of which may stay offscreen.
    page.go_back()
    expect(scroll).to_have_js_property("scrollTop", halfway)
    expect(links).to_have_count(96)

    last = page.locator('.lib-open img[src$="poster=359"]')
    page.wait_for_function("""() => {
        const sc = document.querySelector('.scroll');
        sc.scrollTop = sc.scrollHeight;
        return document.querySelector('.lib-open img[src$="poster=359"]')?.naturalWidth > 0;
    }""")
    expect(last).to_be_in_viewport()
    assert server.url + "/services/ATVP.png?poster=359" in requested
    # Earlier rows can still shrink after the last poster loads. Wait for this
    # visit's poster requests before scrolling to the bottom. Chromium can reuse
    # an unfinished request without reporting it, so wait for posters in view too.
    page.locator(".lib-open img").evaluate_all(
        """(images, urls) => Promise.all(images
            .filter(img => {
                const box = img.getBoundingClientRect();
                return urls.includes(img.src) || (box.bottom > 0 && box.top < innerHeight);
            })
            .map(img => img.decode()))""",
        list(requested),
    )
    scroll.evaluate("sc => sc.scrollTop = sc.scrollHeight")
    top = open_and_record_position(home)
    assert top > 0
    expect(page.get_by_role("heading", name="Home", exact=True)).to_be_visible()
    page.go_back()
    expect(scroll).to_have_js_property("scrollTop", top)
    expect(last).to_be_in_viewport()
    assert_no_sideways_scroll(page)
    if section == "movies":
        title = page.locator('[data-item-key="700162"] .lib-open')
        title.evaluate("el => el.closest('[data-item-key]').scrollIntoView({block: 'center'})")
        offset = open_and_record_position(title)
        expect(page.locator("main h1")).to_have_text("Film 162")
        page.go_back()
        expect(title).to_be_focused()
        expect(scroll).to_have_js_property("scrollTop", offset)

"""Catch-up has independent responses for the episode list and the cards' artwork."""

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from playwright.sync_api import expect
from pytest_playwright import CreateContextCallback

from tools.ci import benchmark_observer as observer
from tools.ci.benchmark_fixture import start_offline_server
from tools.ci.benchmark_frontend import PROFILES
from tools.ci.benchmark_journeys import journey_table


@pytest.fixture(scope="module", params=[1, 3])
def library(request):
    with TemporaryDirectory() as folder:
        server, stop = start_offline_server(Path(folder), scale=request.param)
        try:
            journey = next(j for j in journey_table(server.failed_run, scale=request.param) if j.name == "catch-up")
            yield server, journey
        finally:
            stop()


@pytest.fixture
def catch_up(new_context: CreateContextCallback, library):
    server, _ = library

    # Only the response-order and failure controls intercept requests.
    @contextmanager
    def open_page(profile):
        with new_context(**PROFILES[profile]) as context:
            page = context.new_page()
            server.log_in(page)
            page.set_default_timeout(5000)
            observer.install(page)
            yield page

    return open_page


@pytest.mark.parametrize("profile", ["desktop", "mobile"])
@pytest.mark.parametrize(("late", "early"), [("state", "missing"), ("missing", "state")])
def test_both_answers_are_required(library, catch_up, profile, late, early):
    server, journey = library
    with catch_up(profile) as page:
        held = []
        page.route("**/api/" + late + "*", lambda route: held.append(route))
        observer.arm(page, journey.ready_js(), "navigation")
        with page.expect_request("**/api/" + late + "*"), page.expect_response("**/api/" + early + "*") as first:
            page.goto(server.url + "/" + journey.url, wait_until="domcontentloaded")
        assert first.value.ok
        if late == "state":
            page.locator(".scard .sc-name").first.wait_for()
            assert page.locator(".sc-art img").count() == 0
        assert not page.evaluate(journey.ready_js())
        for route in held:
            route.continue_()
        sample = observer.finish(page)
        assert sample["visible_images"] > 0
        assert sample["failed_requests"] == 0
        page.locator("[data-expand]").first.click()
        expect(page.locator(".sc-rows").first).to_be_visible()


def test_wrong_artwork_and_unusable_controls_do_not_qualify(library, catch_up):
    server, journey = library
    with catch_up("desktop") as page:
        observer.arm(page, journey.ready_js(), "navigation")
        page.goto(server.url + "/" + journey.url, wait_until="commit")
        assert observer.finish(page)["visible_images"] > 0
        for selector, change in (
            (".scard", "el.style.transform = 'translateY(-200%)'"),
            (journey.selector, "el.textContent += ' extra'"),
            ("#cu-days", "el.disabled = true"),
            ("#cu-days", "el.inert = true"),
            ("#cu-days", "el.style.pointerEvents = 'none'"),
            ("#cu-days", "el.style.visibility = 'hidden'"),
            ("[data-expand]", "el.style.visibility = 'hidden'"),
            (".scard:nth-child(2)", "el.dataset.tvdb = el.nextElementSibling.dataset.tvdb"),
            ("[data-expand]", "el.disabled = true"),
            (".sc-art img", "el.style.visibility = 'hidden'"),
            (".sc-art img", "el.style.transform = 'translateY(-200%)'"),
            (".sc-art img", "el.src = document.querySelectorAll('.sc-art img')[1].src"),
        ):
            assert page.evaluate(journey.ready_js())
            element = page.locator(selector).first
            element.evaluate(f"""original => {{
                window.saved = original;
                const el = original.cloneNode(true);
                original.replaceWith(el);
                {change};
            }}""")
            assert not page.evaluate(journey.ready_js()), (selector, change)
            element.evaluate("el => el.replaceWith(window.saved)")


def test_missing_offscreen_card_does_not_qualify(library, catch_up):
    server, journey = library
    with catch_up("desktop") as page:
        observer.arm(page, journey.ready_js(), "navigation")
        page.goto(server.url + "/" + journey.url, wait_until="commit")
        assert observer.finish(page)["visible_images"] > 0
        assert page.evaluate(journey.ready_js())
        card = page.locator(".scard").nth(-2)
        expect(card).not_to_be_in_viewport()
        card.evaluate("el => el.remove()")
        assert not page.evaluate(journey.ready_js())


@pytest.mark.parametrize("case", ["no-art", "empty", "error"])
def test_other_catch_up_states_do_not_count_as_populated(library, catch_up, case):
    server, journey = library
    with catch_up("desktop") as page:
        if case == "no-art":
            state = page.request.get(server.url + "/api/state").json()
            for series in state["series"]:
                series["fanart"] = None
            page.route("**/api/state", lambda route: route.fulfill(json=state))
        elif case == "empty":
            page.route("**/api/missing", lambda route: route.fulfill(json={"items": []}))
        else:
            page.route("**/api/missing", lambda route: route.fulfill(status=502, body="Unavailable"))
        page.goto(server.url + "/" + journey.url)
        if case == "no-art":
            page.locator(".sc-ph").first.wait_for()
        else:
            page.get_by_text("Caught Up" if case == "empty" else "Can’t Load Missing Episodes", exact=True).wait_for()
        assert not page.evaluate(journey.ready_js())

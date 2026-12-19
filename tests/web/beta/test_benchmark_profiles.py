from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from playwright.sync_api import expect

from tools.ci import benchmark_observer as observer
from tools.ci.benchmark_fixture import BASE, start_offline_server
from tools.ci.benchmark_frontend import PROFILES
from tools.ci.benchmark_journeys import journey_table

TITLE = "#f-profile select[name=title]"
MOVIES = "**/api/movies"


@pytest.fixture(scope="module", params=[1, 3])
def library(request):
    with TemporaryDirectory() as folder:
        server, stop = start_offline_server(Path(folder), scale=request.param)
        try:
            yield server, journey_table(server.failed_run, scale=request.param)
        finally:
            stop()


@pytest.fixture(params=["profile-edit", "profile-new"])
def editor(request, library):
    server, journeys = library
    return server, next(j for j in journeys if j.name == request.param)


@pytest.fixture
def intercepted(new_context, editor):
    server, _ = editor
    with new_context(**PROFILES["desktop"]) as context:
        page = context.new_page()
        server.log_in(page)
        page.set_default_timeout(10000)
        observer.install(page)
        yield page


def test_wait_for_movie_choices(editor, intercepted):
    server, journey = editor
    page = intercepted
    held = []
    page.route(MOVIES, lambda route: held.append(route))
    observer.arm(page, journey.ready_js(), "navigation")
    with page.expect_request(MOVIES):
        page.goto(server.url + "/" + journey.url, wait_until="domcontentloaded")
    title = page.locator(TITLE)
    title.wait_for()
    assert len(held) == 1
    assert title.locator('option[value^="s"]').count() > 0
    assert title.locator('option[value^="m"]').count() == 0
    premature = page.evaluate(journey.ready_js())
    held[0].continue_()
    assert not premature
    assert observer.finish(page, timeout_ms=15000)["failed_requests"] == 0
    assert title.locator('option[value^="m"]').count() == BASE["movies"] * journey.scale
    assert page.evaluate(journey.ready_js())


@pytest.mark.parametrize("response", ["failed", "empty", "truncated"])
def test_incomplete_movies_do_not_qualify(editor, intercepted, response):
    server, journey = editor
    page = intercepted
    if response == "failed":
        page.route(MOVIES, lambda route: route.fulfill(status=502, body="Unavailable"))
    else:
        rows = page.request.get(server.url + "/api/movies").json()["movies"][:-1] if response == "truncated" else []
        page.route(MOVIES, lambda route: route.fulfill(json={"movies": rows}))
    with page.expect_response(MOVIES) as reply:
        page.goto(server.url + "/" + journey.url)
    reply.value.finished()
    page.locator(TITLE).wait_for()
    if response == "failed":
        page.locator('[data-refused] [role="alert"]').wait_for()
    elif response == "truncated":
        expect(page.locator(TITLE + ' option[value^="m"]')).to_have_count(len(rows), timeout=10000)
    assert not page.evaluate(journey.ready_js())
    if response == "failed":
        assert not page.evaluate(replace(journey, radarr_configured=False).ready_js())


def test_unconfigured_radarr_is_a_separate_expectation(editor, intercepted):
    server, journey = editor
    page = intercepted

    def without_radarr(route):
        payload = route.fetch().json()
        payload["config"]["settings"]["radarr_url"] = ""
        route.fulfill(json=payload)

    page.route("**/api/ui/config", without_radarr)
    page.route("**/api/state", without_radarr)
    requests = []
    page.on("request", lambda req: requests.append(req.url))
    page.goto(server.url + "/" + journey.url)
    page.locator(TITLE).wait_for()
    assert not page.evaluate(journey.ready_js())
    assert page.evaluate(replace(journey, radarr_configured=False).ready_js())
    assert server.url + "/api/movies" not in requests


def test_recheck_the_editor_after_mutations(new_context, editor):
    server, journey = editor
    with new_context(timezone_id="Australia/Melbourne", **PROFILES["mobile"]) as context:
        page = context.new_page()
        server.log_in(page)
        observer.install(page)
        page.goto(server.url + "/#/settings/profiles")
        page.locator('a[href*="/profiles/new/"]').first.wait_for()
        observer.arm(page, journey.ready_js(), "hashchange")
        page.evaluate("url => { location.hash = url; }", journey.url)
        observer.finish(page, timeout_ms=15000)
        ready = page.evaluate_handle(f"() => ({journey.ready_js()})")
        changes = [
            ("h1", {"textContent": "Wrong editor"}),
            ('input[aria-label="Name"]', {"value": "Wrong profile"}),
            ("select[name=title]", {"disabled": True}),
            ("select[name=title]", {"inert": True}),
            ("select[name=title]", {"hidden": True}),
            ('option[value="s900003"]', {"value": "s900002"}),
            ('option[value="s900003"]', {"label": "Wrong series"}),
            ('option[value="s900003"]', {"disabled": True}),
            ('option[value="s900003"]', {"value": "s900001", "label": "Harbor Lights"}),
            ('option[value="m700002"]', {"value": "m799999"}),
            ('option[value="m700002"]', {"textContent": "Wrong movie"}),
            ('option[value="m700002"]', {"hidden": True}),
            ('option[value="m700002"]', {"value": "m700001", "label": "The Long Harbor"}),
        ]
        if journey.name == "profile-new":
            changes.append(("select[name=preset]", {"value": "4K HDR"}))
        else:
            changes.append(('[data-act="duplicate"]', {"textContent": "Save"}))
        for change in changes:
            result = ready.evaluate(
                """async (ready, [selector, props]) => {
                    const el = document.querySelector('main ' + selector);
                    const old = Object.fromEntries(Object.keys(props).map(key => [key, el[key]]));
                    const before = ready();
                    Object.assign(el, props);
                    const during = ready();
                    Object.assign(el, old);
                    await Promise.resolve();
                    return [before, during, ready()];
                }""",
                change,
            )
            assert result == [True, False, True], change

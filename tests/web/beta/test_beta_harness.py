"""The harness itself: the app runs offline against the fakes, and messages are looked up on screen."""

import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from beta_harness import HEADERS, _until_route, assert_accessible, configured, jobs_for, wait_until


def test_a_route_delivered_during_the_last_playwright_wait_counts():
    waits = []
    page = SimpleNamespace(wait_for_timeout=waits.append)
    _until_route(page, lambda: sum(waits) == 100, timeout_ms=100)
    assert sum(waits) == 100


def test_a_missing_route_fails_after_the_playwright_timeout():
    waits = []
    page = SimpleNamespace(wait_for_timeout=waits.append)
    with pytest.raises(AssertionError, match="route condition"):
        _until_route(page, lambda: False, timeout_ms=100)
    assert sum(waits) == 100


def test_browser_blocks_service_workers_by_default(downstream, tmp_path, page):
    server = downstream(configured(tmp_path))
    page.goto(server.url)
    page.evaluate("navigator.serviceWorker.register('/sw.js')")
    assert page.evaluate("navigator.serviceWorker.getRegistrations().then(registrations => registrations.length)") == 0


def test_the_app_runs_offline_against_the_fakes(downstream, tmp_path, page, offline_page):
    server = downstream(configured(tmp_path))
    server.log_in(page)
    state = page.request.get(f"{server.url}/api/state").json()
    assert {s["title"] for s in state["series"]} >= {
        "Harbor Lights",
        "The Long Field",
    }  # from the fake Sonarr

    # path 4: the Episodes screen lists the series' episodes, and its download reaches the fake Downloader for the one asked
    r = page.request.get(f"{server.url}/api/series/1/episodes")
    assert r.ok and "1003" in r.text(), r.text()
    r = page.request.post(f"{server.url}/api/ui/download", data={"episodeIds": [1003]}, headers=HEADERS)
    assert r.ok, r.text()
    wait_until(lambda: jobs_for(server, "S01E03"), 15)

    assert page.goto(server.url).ok  # the page itself, in a real browser
    # the app serves this image on localhost too, so a request the harness lets through loads instead of failing
    outside = server.url.replace("127.0.0.1", "localhost") + "/wordmark.svg"
    with page.expect_event("requestfailed", lambda request: request.url == outside) as failed:  # not the page's own
        page.evaluate("url => { new Image().src = url; }", outside)
    assert failed.value in offline_page


def test_contrast_is_checked_after_the_page_fades_in(page):
    page.set_content("""<!doctype html><html lang="en"><title>Fade</title>
      <style>main { animation: fade 1s } @keyframes fade { from { opacity: .1 } to { opacity: 1 } }</style>
      <main><h1>Readable once it has faded in</h1></main></html>""")
    assert_accessible(page)


def test_a_held_sweep_is_the_sync_the_server_runs(downstream, tmp_path):
    """The hourly sync waits for the next grid, so a badge test still passes when the hold was never
    registered, until a run starts on the hour. This checks the factory the server was given."""
    server = downstream(configured(tmp_path), sweep=False)
    factory = server.web.COORDINATOR.loops._specs["run_automatic_syncs"]
    assert factory is sys.modules[downstream.__module__]._hold_automatic_sync


def test_a_message_is_looked_up_on_screen():
    """#512: page.get_by_text also finds #live, the screen reader's copy, and an open sheet holds it: a test of a message
    passed while it was only said. A message on the page or in a sheet is looked up with on_screen."""
    unscoped = re.compile(r'expect\((page|screen|wide|sheet)(\.get_by_role\("dialog"\))?\.get_by_text\(')
    found = [
        f"{f.name}:{n}"
        for f in Path(__file__).parent.glob("test_*.py")
        for n, line in enumerate(f.read_text().splitlines(), 1)
        if unscoped.search(line)
    ]
    assert not found, found

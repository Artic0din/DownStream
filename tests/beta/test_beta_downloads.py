"""The Downloads screen's states (#452), each at 390px and 1280px: the real server, some of its answers replaced so a
state shows that the fakes do not reach (a job that paused itself, an approval, a sync that runs already)."""
import json
import re

import pytest
from playwright.sync_api import Page, expect

from beta_harness import assert_accessible, configured, seed_downloads

DOWNLOADING = "This episode is downloading now: try again once it is done"  # web.py leftovers, 409
APPROVAL = "Approve this device\nOpen: https://example.test/activate\nCode: ABCD-1234"  # an older core, as sync.py approval_from_job
IN_WORDS = "Link a device\nUse code ABCD-1234"  # the current core: its own words, no link or code apart
EPISODE = {"series": "Harbor Lights", "tvdbId": 900001, "service": "ATVP", "kind": "auto", "started": "2026-12-05T09:00:00+00:00"}
LIVE = [{**EPISODE, "id": "20261205-100000-000000-900001-S01E04", "sxxeyy": "S01E04", "title": "Low Tide", "outcome": "running",
         "step": "downloading", "live": {"progress": 42.7, "completed_tracks": 3, "total_tracks": 5, "speed": "12.4 MB/s"}},
        {**EPISODE, "id": "20261205-100000-000000-900001-S01E05", "sxxeyy": "S01E05", "outcome": "running", "step": "joining", "parts": 4},
        {**EPISODE, "id": "20261205-100000-000000-900001-S01E06", "sxxeyy": "S01E06", "outcome": "running", "step": "downloading"}]
BATCH = "job-1"
PAUSED = [{**EPISODE, "id": f"waiting-{n}", "sxxeyy": f"S02E0{n}", "waiting": True, "paused": True, "batch": BATCH, "episodeId": 2000 + n,
           "pause": {"scope": "shared", "code": "proxy"}} for n in (2, 3)]
DONE = {**EPISODE, "id": "20261205-090000-000000-900001-S02E01", "sxxeyy": "S02E01", "outcome": "downloaded", "batch": BATCH,
        "ended": "2026-12-05T09:30:00+00:00"}


def answer(page: Page, path: str, body, status: int = 200) -> None:
    """The server's answer to GET or POST /api/<path> replaced: JSON, or its own words (text/plain) when refused."""
    text, kind = (body, "text/plain") if status >= 400 else (json.dumps(body), "application/json")
    page.route(re.compile(rf"/api/{path}(\?.*)?$"), lambda route: route.fulfill(status=status, body=text, content_type=kind))


def downloads(downstream, tmp_path, page: Page, hash: str = "#/downloads", **seed) -> None:
    if seed:
        seed_downloads(tmp_path)
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/{hash}")


def quiet(page: Page) -> None:
    """Nothing downloads, waits or has run: whatever a sync on start would do."""
    answer(page, "runs", [])
    answer(page, "leftovers", {"items": [], "days": 7})
    answer(page, "log", {"running": False, "updated": None})
    page.route(re.compile(r"/api/runs/live$"), lambda route: route.fulfill(body="data: []\n\n", content_type="text/event-stream"))


def test_no_downloads_and_nothing_waiting(downstream, tmp_path, screen):
    quiet(screen)
    downloads(downstream, tmp_path, screen)
    expect(screen.get_by_role("heading", name="No Downloads")).to_be_visible()
    expect(screen.get_by_role("button", name="Sync Now")).to_be_enabled()
    assert_accessible(screen)
    screen.goto(screen.url.replace("#/downloads", "#/downloads/waiting"))
    expect(screen.get_by_role("heading", name="Nothing Waiting")).to_be_visible()
    expect(screen.get_by_role("main").get_by_role("link", name="Downloads")).to_be_visible()  # back
    assert_accessible(screen)


def test_a_screen_that_cant_load_says_why(downstream, tmp_path, screen):
    answer(screen, "runs", "Sonarr didn’t answer", status=502)
    downloads(downstream, tmp_path, screen)
    expect(screen.get_by_role("heading", name="Can’t Load Downloads")).to_be_visible()
    expect(screen.get_by_text("Sonarr didn’t answer")).to_be_visible()  # the server's words, as written
    expect(screen.get_by_role("button", name="Try Again")).to_be_visible()
    assert_accessible(screen)


@pytest.mark.parametrize("message", [APPROVAL, IN_WORDS], ids=["link-and-code", "in-words"])
def test_downloads_show_their_progress_an_approval_and_why_a_job_paused(downstream, tmp_path, screen, message):
    screen.route(re.compile(r"/api/runs/live$"),
                 lambda route: route.fulfill(body=f"data: {json.dumps(LIVE)}\n\n", content_type="text/event-stream"))
    answer(screen, "busy", {"running": True, "queued": 0, "approvals": [{"run": LIVE[2]["id"], "service": "ATVP", "message": message}],
                            "authentication": [], "authentication_setups": []})
    answer(screen, "runs", [*LIVE, *PAUSED, DONE])
    downloads(downstream, tmp_path, screen)
    approval = screen.get_by_role("region", name=re.compile(r"^(Approve this device|Link a device)"))
    if message == APPROVAL:
        expect(approval.get_by_role("heading")).to_have_text("Approve this device")
        expect(approval.get_by_text("ABCD-1234", exact=True)).to_be_visible()
        expect(approval.get_by_role("link", name="example.test/activate")).to_have_attribute("href", "https://example.test/activate")
    else:  # every line of it, on lines of its own, and no link or Copy Code
        expect(approval.get_by_role("heading")).to_have_text(IN_WORDS.replace("\n", " "))
        assert approval.get_by_role("heading").evaluate("h => h.getClientRects().length && h.innerText") == IN_WORDS
        expect(approval.get_by_role("link")).to_have_count(0)
        expect(approval.get_by_role("button", name="Copy Code")).to_have_count(0)
    expect(approval.get_by_role("button", name="Stop Harbor Lights S01E06")).to_be_visible()
    progress = screen.get_by_role("progressbar", name="Harbor Lights S01E04")
    expect(progress).to_have_attribute("aria-valuenow", "42")  # 42.7 is not 43 done
    expect(screen.get_by_text("42% · 3 of 5 tracks")).to_be_visible()
    expect(screen.get_by_text("12.4 MB/s")).to_be_visible()
    expect(screen.get_by_text("S01E04 · Low Tide")).to_be_visible()  # the episode's title (sync.py run card)
    expect(screen.get_by_text("Joining 4 parts")).to_be_visible()
    expect(screen.get_by_role("button", name="Stop Harbor Lights S01E05")).to_have_count(0)  # past stopping
    expect(screen.get_by_text("S02E02, S02E03 · 1 of 3 done")).to_be_visible()
    expect(screen.get_by_text("The proxy failed")).to_be_visible()  # sync.py pause_job's reason
    expect(screen.get_by_role("button", name="Resume Harbor Lights")).to_be_visible()
    assert_accessible(screen)


def test_an_import_refused_shows_the_servers_words_on_its_row(downstream, tmp_path, screen):
    answer(screen, "leftovers/import", DOWNLOADING, status=409)
    downloads(downstream, tmp_path, screen, seed=True)
    if screen.viewport_size["width"] == 390:
        screen.get_by_role("link", name=re.compile("Waiting to Import")).click()
    waiting = screen.get_by_role("region", name="Waiting to Import")
    waiting.get_by_role("button", name="Import Harbor Lights S01E02").click()
    expect(waiting.get_by_text(DOWNLOADING)).to_be_visible()
    expect(waiting.get_by_role("button", name="Import Harbor Lights S01E02")).not_to_have_attribute("aria-busy", "true")  # can try again
    assert_accessible(screen)


def test_sync_now_shows_a_sync_running_until_it_ends(downstream, tmp_path, screen):
    quiet(screen)
    answer(screen, "log", {"running": True, "updated": None})
    downloads(downstream, tmp_path, screen)
    expect(screen.get_by_role("button", name="Syncing")).to_have_attribute("aria-disabled", "true")
    assert_accessible(screen)
    answer(screen, "log", {"running": False, "updated": None})  # the newest route answers first
    expect(screen.get_by_role("button", name="Synced")).to_be_visible(timeout=10_000)
    expect(screen.get_by_role("button", name="Sync Now")).to_be_visible(timeout=10_000)

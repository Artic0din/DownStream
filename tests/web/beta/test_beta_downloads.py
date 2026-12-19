"""The Downloads screen's states (#452), each at 390px and 1280px: the real server, some of its answers replaced so a
state shows that the fakes do not reach (a job that paused itself, an approval, a sync that runs already)."""

import json
import re

import pytest
from playwright.sync_api import Page, expect

from beta_harness import (
    FAILED_RUN,
    HEADERS,
    PASSWORD,
    SETTLED,
    assert_accessible,
    configured,
    on_screen,
    seed_downloads,
)

DOWNLOADING = "This episode is downloading now: try again once it is done"  # web.py leftovers, 409
APPROVAL = "Approve this device\nOpen: https://example.test/activate\nCode: ABCD-1234"  # an older core, as sync.py approval_from_job
IN_WORDS = "Link a device\nUse code ABCD-1234"  # the current core: its own words, no link or code apart
EPISODE = {
    "series": "Harbor Lights",
    "tvdbId": 900001,
    "service": "ATVP",
    "kind": "auto",
    "started": "2026-12-05T09:00:00+00:00",
}
LIVE = [
    {
        **EPISODE,
        "id": "20261205-100000-000000-900001-S01E04",
        "sxxeyy": "S01E04",
        "title": "Low Tide",
        "outcome": "running",
        "step": "downloading",
        "live": {
            "progress": 42.7,
            "completed_tracks": 3,
            "total_tracks": 5,
            "speed": "12.4 MB/s",
        },
    },
    {
        **EPISODE,
        "id": "20261205-100000-000000-900001-S01E05",
        "sxxeyy": "S01E05",
        "outcome": "running",
        "step": "joining",
        "parts": 4,
    },
    {
        **EPISODE,
        "id": "20261205-100000-000000-900001-S01E06",
        "sxxeyy": "S01E06",
        "outcome": "running",
        "step": "downloading",
    },
]
BATCH = "job-1"
PAUSED = [
    {
        **EPISODE,
        "id": f"waiting-{n}",
        "sxxeyy": f"S02E0{n}",
        "waiting": True,
        "paused": True,
        "batch": BATCH,
        "episodeId": 2000 + n,
        "pause": {"scope": "shared", "code": "proxy"},
    }
    for n in (2, 3)
]
DONE = {
    **EPISODE,
    "id": "20261205-090000-000000-900001-S02E01",
    "sxxeyy": "S02E01",
    "outcome": "downloaded",
    "batch": BATCH,
    "ended": "2026-12-05T09:30:00+00:00",
}


def answer(page: Page, path: str, body, status: int = 200) -> None:
    """The server's answer to GET or POST /api/<path> replaced: JSON, or its own words (text/plain) when refused."""
    text, kind = (body, "text/plain") if status >= 400 else (json.dumps(body), "application/json")
    page.route(
        re.compile(rf"/api/{path}(\?.*)?$"),
        lambda route: route.fulfill(status=status, body=text, content_type=kind),
    )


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
    page.route(
        re.compile(r"/api/runs/live$"),
        lambda route: route.fulfill(body="data: []\n\n", content_type="text/event-stream"),
    )


def open_sync_panel(page: Page):
    bell = page.locator("dialog.bell-panel[open]")
    if not bell.count():
        page.locator("[data-bell-trigger]").click()
        expect(bell).to_be_visible()
    footer = bell.locator(".bell-sync-footer")
    if footer.count():
        footer.click()
    expect(bell.get_by_role("heading", name="Sync and app updates")).to_be_visible()
    bell.evaluate("d => Promise.all(d.getAnimations({ subtree: true }).map(a => a.finished))")
    return bell


def test_no_downloads_and_nothing_waiting(downstream, tmp_path, screen):
    quiet(screen)
    downloads(downstream, tmp_path, screen)
    expect(screen.get_by_role("heading", name="No Downloads")).to_be_visible()
    assert_accessible(screen)
    bell = open_sync_panel(screen)
    expect(bell.get_by_role("button", name="Sync now")).to_be_enabled()
    assert_accessible(screen)
    bell.get_by_role("button", name="Close").click()
    expect(bell).to_have_count(0)
    screen.goto(screen.url.replace("#/downloads", "#/downloads/waiting"))
    expect(screen.get_by_role("heading", name="Nothing Waiting")).to_be_visible()
    expect(screen.get_by_role("main").get_by_role("link", name="Downloads")).to_be_visible()  # back
    screen.wait_for_function(SETTLED)
    assert_accessible(screen)


def test_a_screen_that_cant_load_says_why(downstream, tmp_path, screen):
    answer(screen, "runs", "Sonarr didn’t answer", status=502)
    downloads(downstream, tmp_path, screen)
    expect(screen.get_by_role("heading", name="Can’t Load Downloads")).to_be_visible()
    expect(on_screen(screen, "Sonarr didn’t answer")).to_be_visible()  # the server's words, as written
    expect(screen.get_by_role("button", name="Try Again")).to_be_visible()
    assert_accessible(screen)


@pytest.mark.parametrize("message", [APPROVAL, IN_WORDS], ids=["link-and-code", "in-words"])
def test_downloads_show_their_progress_an_approval_and_why_a_job_paused(downstream, tmp_path, screen, message):
    screen.route(
        re.compile(r"/api/runs/live$"),
        lambda route: route.fulfill(body=f"data: {json.dumps(LIVE)}\n\n", content_type="text/event-stream"),
    )
    answer(
        screen,
        "busy",
        {
            "running": True,
            "queued": 0,
            "approvals": [{"run": LIVE[2]["id"], "service": "ATVP", "message": message}],
            "authentication": [],
            "authentication_setups": [],
        },
    )
    answer(screen, "runs", [*LIVE, *PAUSED, DONE])
    downloads(downstream, tmp_path, screen)
    approval = screen.get_by_role("region", name=re.compile(r"^(Approve this device|Link a device)"))
    if message == APPROVAL:
        expect(approval.get_by_role("heading")).to_have_text("Approve this device")
        expect(approval.get_by_text("ABCD-1234", exact=True)).to_be_visible()
        expect(approval.get_by_role("link", name="example.test/activate")).to_have_attribute(
            "href", "https://example.test/activate"
        )
    else:  # every line of it, on lines of its own, and no link or Copy Code
        expect(approval.get_by_role("heading")).to_have_text(IN_WORDS.replace("\n", " "))
        assert approval.get_by_role("heading").evaluate("h => h.getClientRects().length && h.innerText") == IN_WORDS
        expect(approval.get_by_role("link")).to_have_count(0)
        expect(approval.get_by_role("button", name="Copy Code")).to_have_count(0)
    expect(approval.get_by_role("button", name="Stop Harbor Lights S01E06")).to_be_visible()
    progress = screen.get_by_role("progressbar", name="Harbor Lights S01E04")
    expect(progress).to_have_attribute("aria-valuenow", "42")  # 42.7 is not 43 done
    expect(on_screen(screen, "42% · 3 of 5 tracks")).to_be_visible()
    expect(on_screen(screen, "12.4 MB/s")).to_be_visible()
    expect(on_screen(screen, "S01E04 · Low Tide")).to_be_visible()  # the episode's title (sync.py run card)
    expect(on_screen(screen, "Joining 4 parts")).to_be_visible()
    expect(screen.get_by_role("button", name="Stop Harbor Lights S01E05")).to_have_count(0)  # past stopping
    expect(on_screen(screen, "S02E02, S02E03 · 1 of 3 done")).to_be_visible()
    expect(on_screen(screen, "The proxy failed")).to_be_visible()  # sync.py pause_job's reason
    expect(screen.get_by_role("button", name="Resume Harbor Lights")).to_be_visible()
    assert_accessible(screen)


def test_an_import_refused_shows_the_servers_words_on_its_row(downstream, tmp_path, screen):
    answer(screen, "leftovers/import", DOWNLOADING, status=409)
    downloads(downstream, tmp_path, screen, seed=True)
    phone = screen.viewport_size["width"] == 390
    if phone:
        screen.get_by_role("link", name=re.compile("Ready to Import")).click()
    waiting = screen.get_by_role("region", name="Ready to Import")
    waiting.get_by_role("button", name="Import Harbor Lights S01E02").click()
    expect(waiting.get_by_text(DOWNLOADING)).to_be_visible()
    expect(waiting.get_by_role("button", name="Import Harbor Lights S01E02")).not_to_have_attribute(
        "aria-busy", "true"
    )  # can try again
    if phone:
        screen.wait_for_function(SETTLED)
    assert_accessible(screen)


def test_sync_now_shows_a_sync_running_until_it_ends(downstream, tmp_path, screen):
    quiet(screen)
    answer(screen, "log", {"running": True, "updated": None})
    downloads(downstream, tmp_path, screen)
    bell = open_sync_panel(screen)
    expect(bell.get_by_role("button", name="Syncing…")).to_be_disabled()
    assert_accessible(screen)
    answer(screen, "log", {"running": False, "updated": None})  # the newest route answers first
    expect(bell.get_by_text("Library synced.")).to_be_visible(timeout=10_000)
    expect(bell.get_by_role("button", name="Sync now")).to_be_enabled(timeout=10_000)
    expect(bell.get_by_text("Library synced.")).to_have_count(0, timeout=10_000)


# ---------- What the screen does when an answer is not what it expects ----------
ASKING = {
    **LIVE[0],
    "prompt": {
        "id": "p1",
        "text": "Enter the 6-digit code sent to your phone",
        "service": "ATVP",
        "run": LIVE[0]["id"],
    },
}
FAILED = {
    **EPISODE,
    "id": FAILED_RUN,
    "sxxeyy": "S01E03",
    "outcome": "failed",
    "episodeId": 1003,
    "cause": "session expired",
    "ended": "2026-12-05T09:01:00+00:00",
}


@pytest.fixture
def wide(page: Page) -> Page:
    """The page at a desktop's width, for what does not change with it."""
    page.set_viewport_size({"width": 1280, "height": 800})
    return page


def streams(page: Page, cards: list) -> None:
    """The live stream sends these downloads."""
    page.route(
        re.compile(r"/api/runs/live$"),
        lambda route: route.fulfill(body=f"data: {json.dumps(cards)}\n\n", content_type="text/event-stream"),
    )


def test_after_signing_in_again_downloads_loads_its_rows_and_names(downstream, tmp_path, wide):
    streams(wide, [ASKING])
    downloads(downstream, tmp_path, wide, "#/settings", seed=True)
    expect(wide.get_by_role("heading", level=1)).to_be_visible()
    wide.context.clear_cookies()  # the session ends: Downloads' first requests are refused, and the page goes to sign-in
    wide.evaluate("location.hash = '#/downloads'")
    wide.get_by_label("Password").fill(PASSWORD)
    wide.get_by_role("button", name="Sign in").click()
    expect(wide.get_by_role("heading", name="History")).to_be_visible()
    expect(wide.get_by_role("button", name="Import Harbor Lights S01E02")).to_be_visible()
    expect(
        wide.get_by_role("region", name=ASKING["prompt"]["text"]).get_by_text("Apple TV+")
    ).to_be_visible()  # the service's name


@pytest.mark.parametrize("clipboard", [True, False], ids=["https", "plain-http"])
def test_an_approval_with_a_code_and_no_link_shows_the_code(downstream, tmp_path, wide, clipboard):
    if not clipboard:  # the browser gives no clipboard outside https and localhost
        wide.add_init_script("Object.defineProperty(Navigator.prototype, 'clipboard', { get: () => undefined })")
    streams(wide, [LIVE[2]])
    answer(
        wide,
        "busy",
        {
            "running": True,
            "queued": 0,
            "approvals": [
                {
                    "run": LIVE[2]["id"],
                    "service": "ATVP",
                    "message": "Approve this device\nCode: ZZZZ-9999",
                }
            ],
        },
    )
    answer(wide, "runs", [LIVE[2]])
    downloads(downstream, tmp_path, wide)
    approval = wide.get_by_role("region", name="Approve this device")
    expect(approval.get_by_text("ZZZZ-9999", exact=True)).to_be_visible()
    expect(approval.get_by_role("button", name="Copy Code")).to_have_count(1 if clipboard else 0)
    assert_accessible(wide)


def test_a_log_line_keeps_nothing_of_the_line_it_erased(downstream, tmp_path, wide):
    seed_downloads(tmp_path)
    progress = "  \x1b[32m" + ("█" * 10).ljust(20) + "\x1b[0m  50.0%  2/5 tracks  12.4 MB/s  downloading"
    (tmp_path / "runs" / f"{FAILED_RUN}.log").write_text(  # as sync.py writes a job's status and its progress redrawn
        f"\r\x1b[2K\x1b[36mdownloading\x1b[0m Harbor Lights\r\n\r\x1b[2K{progress}\r\x1b[2K\x1b[36mcompleted\x1b[0m Harbor Lights\r\n"
    )
    downloads(downstream, tmp_path, wide, f"#/downloads/log/{FAILED_RUN}")
    log = wide.get_by_role("log")
    expect(log).to_contain_text("completed")
    assert log.evaluate("e => e.textContent") == "downloading Harbor Lights\ncompleted Harbor Lights\n"


@pytest.mark.parametrize("art", ["/apple-touch-icon.png", "/services/missing-artwork.png"])
def test_prompt_and_job_thumbnail_use_fanart_or_a_placeholder(downstream, tmp_path, screen, art):
    cards = [ASKING, LIVE[1]]
    streams(screen, cards)
    answer(screen, "runs", cards)
    series = {"tvdbId": 900001, "title": "Harbor Lights", "fanart": art}
    answer(screen, "state", {"series": [series]})
    downloads(downstream, tmp_path, screen)

    for selector in (".ask .band", ".job .thumb"):
        box = screen.locator(selector).first
        image = box.locator("img")
        expect(image).to_have_js_property("complete", True)
        if art == "/apple-touch-icon.png":
            image.evaluate("img => img.decode()")
            ratio = 1
        else:
            expect(image).to_have_js_property("naturalWidth", 0)
            ratio = 16 / 9
        rect = box.bounding_box()
        assert rect["width"] > 0
        assert rect["height"] == pytest.approx(rect["width"] / ratio, abs=0.5), selector


def test_artwork_arriving_keeps_a_typed_answer_and_focus(downstream, tmp_path, wide):
    held = []
    streams(wide, [ASKING])
    answer(wide, "runs", [ASKING])
    wide.route(re.compile(r"/api/state$"), lambda route: held.append(route))  # answered below
    downloads(downstream, tmp_path, wide)
    field = wide.get_by_role("textbox", name=ASKING["prompt"]["text"])
    field.fill("4815")
    held[0].fulfill(
        content_type="application/json",
        body=json.dumps(
            {
                "service_names": {"ATVP": "Apple TV+"},
                "series": [
                    {
                        "tvdbId": 900001,
                        "title": "Harbor Lights",
                        "fanart": "/apple-touch-icon.png",
                        "poster": "/apple-touch-icon.png",
                    }
                ],
            }
        ),
    )
    expect(wide.get_by_role("region", name=ASKING["prompt"]["text"]).get_by_text("Apple TV+")).to_be_visible()
    expect(field).to_have_value("4815")
    expect(field).to_be_focused()


def test_a_wide_window_opens_and_closes_a_log_in_place(downstream, tmp_path, wide):
    streams(wide, [ASKING])
    answer(wide, "runs", [ASKING, FAILED])
    downloads(downstream, tmp_path, wide)
    field = wide.get_by_role("textbox", name=ASKING["prompt"]["text"])
    field.fill("4815")
    row = wide.get_by_role("link", name=re.compile("^Harbor Lights S01E03"))
    row.click()
    expect(row).to_be_focused()
    assert wide.evaluate("location.hash") == f"#/downloads/log/{FAILED_RUN}"
    expect(wide.get_by_role("log")).to_be_visible()
    expect(row).to_have_attribute("aria-expanded", "true")
    with wide.context.expect_page() as tab:  # the open row's link is still its log's
        row.click(modifiers=["ControlOrMeta"])
    assert tab.value.url.endswith(f"#/downloads/log/{FAILED_RUN}")
    expect(wide.get_by_role("log")).to_be_visible()
    row.click()
    expect(wide.get_by_role("log")).to_have_count(0)
    expect(row).to_be_focused()
    assert wide.evaluate("location.hash") == "#/downloads"
    expect(field).to_have_value("4815")
    with wide.context.expect_page() as tab:  # a modified click still opens the log in a tab of its own
        row.click(modifiers=["ControlOrMeta"])
    assert tab.value.url.endswith(f"#/downloads/log/{FAILED_RUN}")
    assert wide.evaluate("location.hash") == "#/downloads"


@pytest.mark.parametrize(
    "where",
    ["#/downloads/waiting", f"#/downloads/log/{FAILED_RUN}"],
    ids=["waiting", "log"],
)
def test_a_pushed_screen_that_cant_load_says_why(downstream, tmp_path, page, where):
    page.set_viewport_size({"width": 390, "height": 844})
    answer(page, "runs", "Sonarr didn’t answer", status=502)
    downloads(downstream, tmp_path, page, where)
    expect(page.get_by_role("heading", name="Can’t Load Downloads")).to_be_visible()
    expect(on_screen(page, "Sonarr didn’t answer")).to_be_visible()
    expect(page.get_by_role("button", name="Try Again")).to_be_visible()
    expect(page.locator("main .sk")).to_have_count(0)
    assert_accessible(page)


def test_a_run_whose_episode_is_queued_again_offers_no_retry(downstream, tmp_path, screen):
    queued = {
        **EPISODE,
        "id": "waiting-1003",
        "sxxeyy": "S01E03",
        "waiting": True,
        "episodeId": 1003,
        "outcome": "running",
    }
    answer(screen, "runs", [queued, FAILED])
    downloads(downstream, tmp_path, screen, f"#/downloads/log/{FAILED_RUN}")
    expect(screen.get_by_role("log")).to_be_visible()
    expect(screen.get_by_role("button", name="Retry Harbor Lights S01E03")).to_have_count(0)


@pytest.mark.parametrize("outcome", ["failed", "unavailable"])
def test_retired_library_log_stays_readable_without_retrying_a_different_show(downstream, tmp_path, screen, outcome):
    from downstream.web.state_db import StateDB

    # 1003 is also Harbor Lights S01E03 in the configured library.
    run = {**FAILED, "instance": "cinema", "series": "The Long Field", "tvdbId": 900002, "outcome": outcome}
    if outcome == "unavailable":
        run["cause"] = "Not on ATVP yet, service unavailable"
    StateDB.for_path(tmp_path / "state.db").upsert_runs([(FAILED_RUN, run)])
    downloads(downstream, tmp_path, screen, f"#/downloads/log/{FAILED_RUN}")
    expect(screen.get_by_role("log")).to_be_visible()
    expect(screen.get_by_role("main")).to_contain_text("The Long Field")
    expect(screen.get_by_role("button", name=re.compile(r"^Retry\b"))).to_have_count(0)


def test_retry_keeps_the_inline_log_open_at_both_widths(downstream, tmp_path, screen):
    downloads(downstream, tmp_path, screen, f"#/downloads/log/{FAILED_RUN}", seed=True)
    with screen.expect_response(re.compile(r"/api/ui/download$")) as asked:
        screen.get_by_role("button", name="Retry Harbor Lights S01E03").click()
    assert asked.value.ok  # asked and answered, so the wide log staying open below is after a retry, not instead of one
    expect(screen.get_by_role("button", name="Retrying")).to_have_count(0)  # and the screen read again
    expect(screen.get_by_role("heading", name="Downloads", level=1)).to_be_visible()
    expect(screen.get_by_role("log")).to_be_visible()
    assert screen.evaluate("location.hash") == f"#/downloads/log/{FAILED_RUN}"


OTHER = {
    **FAILED,
    "id": FAILED_RUN.replace("S01E03", "S01E07"),
    "sxxeyy": "S01E07",
    "episodeId": 1007,
}


@pytest.mark.parametrize("then", [OTHER, FAILED], ids=["another log", "the same log, a new visit"])
def test_a_retry_answered_after_a_log_was_opened_again_leaves_it_open(downstream, tmp_path, page, then):
    page.set_viewport_size({"width": 390, "height": 844})
    held = []
    page.route(re.compile(r"/api/ui/download$"), lambda route: held.append(route))
    answer(page, "runs", [FAILED, OTHER])
    downloads(downstream, tmp_path, page, f"#/downloads/log/{FAILED_RUN}")
    page.get_by_role("button", name="Retry Harbor Lights S01E03").click()
    page.get_by_role("main").get_by_role(
        "link", name="Downloads"
    ).click()  # back, then a log, before the server answers
    page.get_by_role("link", name=re.compile(f"^Harbor Lights {then['sxxeyy']}")).click()
    expect(page.get_by_role("log", name=f"Harbor Lights {then['sxxeyy']} log")).to_be_visible()
    assert held, "the retry was not asked"
    held[0].fulfill(content_type="application/json", body="{}")
    page.wait_for_timeout(300)
    assert page.evaluate("location.hash") == f"#/downloads/log/{then['id']}"
    expect(page.get_by_role("log", name=f"Harbor Lights {then['sxxeyy']} log")).to_be_visible()
    expect(page.locator("#live")).not_to_contain_text("S01E03")


def test_a_retry_of_another_run_answered_once_narrow_leaves_the_open_log(downstream, tmp_path, page):
    held = []
    page.route(re.compile(r"/api/ui/download$"), lambda route: held.append(route))
    answer(page, "runs", [FAILED, OTHER])
    page.set_viewport_size({"width": 1280, "height": 800})
    downloads(downstream, tmp_path, page, f"#/downloads/log/{FAILED_RUN}")
    page.get_by_role("button", name="Retry Harbor Lights S01E07").click()  # S01E07's row, S01E03's log open
    page.set_viewport_size({"width": 390, "height": 844})
    assert held, "the retry was not asked"
    held[0].fulfill(content_type="application/json", body="{}")
    page.wait_for_timeout(300)
    assert (
        page.evaluate("location.hash") == f"#/downloads/log/{FAILED_RUN}"
    )  # S01E03's run did not fold into S01E07's retry


def test_a_retry_answered_while_the_next_screen_loads_leaves_it_to_load(downstream, tmp_path, page):
    page.set_viewport_size({"width": 390, "height": 844})
    held, chunk = [], []
    from beta_harness import vite_asset

    stats_js = vite_asset("stats.js")
    page.route(re.compile(r"/api/ui/download$"), lambda route: held.append(route))
    page.route(f"**{stats_js}", lambda route: chunk.append(route))
    answer(page, "runs", [FAILED])
    downloads(downstream, tmp_path, page, f"#/downloads/log/{FAILED_RUN}")
    page.get_by_role("button", name="Retry Harbor Lights S01E03").click()
    page.evaluate(
        "location.hash = '#/downloads/stats'"
    )  # left before the server answers; Stats waits for its lazy chunk
    for _ in range(100):
        if chunk:
            break
        page.wait_for_timeout(50)
    assert chunk, "the stats chunk was not asked"
    assert held, "the retry was not asked"
    held[0].fulfill(content_type="application/json", body="{}")
    page.wait_for_timeout(300)
    chunk[0].continue_()
    expect(page.get_by_role("heading", name="Stats", level=1)).to_be_visible()
    assert page.evaluate("location.hash") == "#/downloads/stats"


def test_a_retry_answered_after_downloads_was_left_stays_quiet(downstream, tmp_path, page):
    page.set_viewport_size({"width": 390, "height": 844})
    held = []
    page.route(re.compile(r"/api/ui/download$"), lambda route: held.append(route))
    answer(page, "runs", [FAILED])
    downloads(downstream, tmp_path, page, f"#/downloads/log/{FAILED_RUN}")
    page.get_by_role("button", name="Retry Harbor Lights S01E03").click()
    page.evaluate("location.hash = '#/'")  # left before the server answers
    page.wait_for_function("() => document.title.startsWith('Home')")
    assert held, "the retry was not asked"
    held[0].fulfill(content_type="application/json", body="{}")
    page.wait_for_timeout(300)
    assert page.evaluate("location.hash") == "#/"  # not pulled back to Downloads
    page.evaluate("location.hash = '#/downloads'")
    expect(page.get_by_role("link", name=re.compile("^Harbor Lights S01E03"))).to_be_visible()
    expect(page.get_by_role("main")).not_to_contain_text("null")


@pytest.mark.parametrize("back_first", [False, True], ids=["answered while away", "answered once back"])
def test_a_retry_refused_after_downloads_was_left_says_nothing_and_leaves_nothing(
    downstream, tmp_path, page, back_first
):
    page.set_viewport_size({"width": 390, "height": 844})
    held = []
    page.route(re.compile(r"/api/ui/download$"), lambda route: held.append(route))
    answer(page, "runs", [FAILED])
    downloads(downstream, tmp_path, page, f"#/downloads/log/{FAILED_RUN}")
    page.get_by_role("button", name="Retry Harbor Lights S01E03").click()
    page.evaluate("location.hash = '#/'")  # left before the server answers
    page.wait_for_function("() => document.title.startsWith('Home')")

    def refused():
        held[0].fulfill(status=502, content_type="text/plain", body="Sonarr didn’t answer")
        page.wait_for_timeout(300)
        expect(page.locator("#live")).not_to_have_text(
            "Sonarr didn’t answer"
        )  # not said on Series, nor to the next visit

    def back():
        page.evaluate(f"location.hash = '#/downloads/log/{FAILED_RUN}'")
        if back_first:
            expect(on_screen(page, "Retrying…")).to_be_visible()
            expect(page.get_by_role("button", name="Retry Harbor Lights S01E03")).to_have_count(0)

    for step in (back, refused) if back_first else (refused, back):
        step()
    expect(page.get_by_role("button", name="Retry Harbor Lights S01E03")).to_be_visible()
    expect(on_screen(page, "Sonarr didn’t answer")).to_have_count(0)  # nor drawn under it


def test_the_log_of_a_run_no_longer_kept_says_so(downstream, tmp_path, page):
    page.set_viewport_size({"width": 390, "height": 844})
    downloads(
        downstream,
        tmp_path,
        page,
        "#/downloads/log/20261205-090000-000000-900001-S09E09",
        seed=True,
    )
    expect(page.get_by_role("heading", name="No Log")).to_be_visible()
    expect(page.get_by_role("main").get_by_role("link", name="Downloads")).to_be_visible()  # back
    assert_accessible(page)


def test_an_answer_sent_to_a_question_asked_again_gives_its_button_back(downstream, tmp_path, wide):
    streams(wide, [ASKING])
    answer(wide, "runs", [ASKING])
    answer(wide, r"runs/[^/]+/input", {"sent": True})
    downloads(downstream, tmp_path, wide)
    wide.get_by_role("textbox", name=ASKING["prompt"]["text"]).fill("111111")
    wide.get_by_role("button", name="Send").click()
    send = wide.locator("form[data-answer] button")
    expect(send).to_have_text("Send")
    expect(send).not_to_have_attribute("aria-busy", "true")


def test_a_press_of_sync_now_sends_one_sync(downstream, tmp_path, wide):
    quiet(wide)
    posted = []
    wide.route(re.compile(r"/api/sync$"), lambda route: posted.append(route))  # answered below
    downloads(downstream, tmp_path, wide)
    expect(wide.get_by_role("heading", name="No Downloads")).to_be_visible()
    bell = open_sync_panel(wide)
    bell.get_by_role("button", name="Sync now").click()
    syncing = bell.get_by_role("button", name="Syncing…")
    expect(syncing).to_be_disabled()
    syncing.click(force=True)
    wide.wait_for_timeout(300)
    assert len(posted) == 1
    answer(wide, "log", {"running": True, "updated": None})
    posted[0].fulfill(content_type="application/json", body=json.dumps({"running": True}))
    expect(syncing).to_be_visible()


def test_a_sync_running_shows_before_the_rest_has_loaded(downstream, tmp_path, wide):
    quiet(wide)
    answer(wide, "log", {"running": True, "updated": None})
    wide.route(re.compile(r"/api/runs(\?.*)?$"), lambda route: None)  # never answers
    downloads(downstream, tmp_path, wide)
    bell = open_sync_panel(wide)
    expect(bell.get_by_role("button", name="Syncing…")).to_be_disabled()


def test_a_sync_whose_answer_was_lost_shows_it_running(downstream, tmp_path, wide):
    quiet(wide)
    downloads(downstream, tmp_path, wide)
    expect(wide.get_by_role("heading", name="No Downloads")).to_be_visible()
    wide.route(re.compile(r"/api/sync$"), lambda route: route.abort())  # it started, but its answer never came back
    answer(wide, "log", {"running": True, "updated": None})
    bell = open_sync_panel(wide)
    bell.get_by_role("button", name="Sync now").click()
    expect(bell.get_by_role("button", name="Syncing…")).to_be_disabled()
    wide.wait_for_timeout(300)
    expect(on_screen(wide, "DownStream stopped answering")).to_have_count(0)


def test_a_sync_that_ends_at_once_says_so(downstream, tmp_path, wide):
    quiet(wide)
    downloads(downstream, tmp_path, wide)
    expect(wide.get_by_role("heading", name="No Downloads")).to_be_visible()
    answer(wide, "sync", {"running": True})  # nothing missing: over before Downloads asks how it went
    bell = open_sync_panel(wide)
    bell.get_by_role("button", name="Sync now").click()
    expect(bell.get_by_text("Library synced.")).to_be_visible()
    expect(wide.locator("#live")).to_have_text("Synced")


def test_a_sync_whose_answer_was_lost_while_a_read_was_out_shows_no_error(downstream, tmp_path, wide):
    quiet(wide)
    held = []
    wide.route(
        re.compile(r"/api/runs(\?.*)?$"),
        lambda route: route.fallback() if held else held.append(route),
    )  # the first read stays out
    wide.route(re.compile(r"/api/sync$"), lambda route: route.abort())
    downloads(downstream, tmp_path, wide)
    bell = open_sync_panel(wide)
    expect(bell.get_by_role("button", name="Sync now")).to_be_visible()
    wide.evaluate("""new MutationObserver(() => { window.erred ||= document.body.textContent.includes('stopped answering'); })
      .observe(document.body, { subtree: true, childList: true, characterData: true })""")
    answer(wide, "log", {"running": True, "updated": None})
    bell.get_by_role("button", name="Sync now").click()
    wide.wait_for_timeout(300)
    held[0].fulfill(content_type="application/json", body="[]")
    expect(bell.get_by_role("button", name="Syncing…")).to_be_visible()
    assert not wide.evaluate("window.erred")
    expect(wide.locator("#live")).to_have_text("Syncing")


@pytest.mark.parametrize("back_first", [False, True], ids=["answered while away", "answered once back"])
def test_a_sync_refused_after_downloads_was_left_is_not_one_that_ended(downstream, tmp_path, wide, back_first):
    quiet(wide)
    held = []
    wide.route(re.compile(r"/api/sync$"), lambda route: held.append(route))
    downloads(downstream, tmp_path, wide)
    bell = open_sync_panel(wide)
    bell.get_by_role("button", name="Sync now").click()
    bell.get_by_role("button", name="Close").click()
    wide.evaluate("location.hash = '#/'")  # left before the server answers
    wide.wait_for_function("() => document.title.startsWith('Home')")

    def refused():
        held[0].fulfill(status=502, content_type="text/plain", body="Sonarr didn’t answer")  # none started
        wide.wait_for_timeout(300)

    def back():
        wide.evaluate("location.hash = '#/downloads'")
        expect(wide.get_by_role("heading", name="No Downloads")).to_be_visible()  # read again, /api/log with it
        wide.wait_for_timeout(300)

    for step in (back, refused) if back_first else (refused, back):
        step()
    expect(wide.locator("#live")).not_to_have_text("Synced")
    bell = open_sync_panel(wide)
    expect(bell.get_by_text("Library synced.")).to_have_count(0)
    expect(bell.get_by_role("button", name="Sync now")).to_be_visible()
    expect(on_screen(wide, "Sonarr didn’t answer")).to_have_count(0)  # nor is the refusal the new visit's


def test_a_read_asked_before_a_sync_started_does_not_end_it(downstream, tmp_path, wide):
    quiet(wide)
    held = []
    wide.route(re.compile(r"/api/log$"), lambda route: held.append(route))  # the first read stays out
    downloads(downstream, tmp_path, wide)
    bell = open_sync_panel(wide)
    expect(bell.get_by_role("button", name="Sync now")).to_be_visible()
    wide.evaluate("""new MutationObserver(() => { window.ended ||= document.querySelector('dialog.bell-panel')?.textContent?.includes('Library synced.'); })
      .observe(document.querySelector('dialog.bell-panel'), { subtree: true, childList: true, characterData: true })""")
    answer(wide, "sync", {"running": True})
    answer(wide, "log", {"running": True, "updated": None})  # what is asked from here on
    bell.get_by_role("button", name="Sync now").click()
    wide.wait_for_timeout(300)
    held[0].fulfill(
        content_type="application/json",
        body=json.dumps({"running": False, "updated": None}),
    )  # as it was before the press
    expect(bell.get_by_role("button", name="Syncing…")).to_be_visible()
    wide.wait_for_timeout(300)
    assert not wide.evaluate("window.ended")
    expect(wide.locator("#live")).to_have_text("Syncing")


def test_an_idle_screen_shows_a_sync_and_a_download_the_server_started(downstream, tmp_path, wide):
    server = downstream(configured(tmp_path))
    server.log_in(wide)
    wide.goto(f"{server.url}/#/downloads")
    expect(wide.get_by_role("heading", name="No Downloads")).to_be_visible()
    wide.wait_for_timeout(1_000)
    bell = open_sync_panel(wide)
    server.web.run_sync(kind="auto")  # the schedule's sync: E04, aired 3 days ago, is missing
    wide.request.post(
        f"{server.url}/api/ui/download", data={"episodeIds": [1003]}, headers=HEADERS
    )  # another client asks for E03
    expect(bell.get_by_role("button", name="Syncing…")).to_be_visible(
        timeout=10_000
    )  # heard of through the runs it started
    bell.get_by_role("button", name="Close").click()
    expect(wide.get_by_role("main")).to_contain_text("S01E03", timeout=10_000)
    expect(wide.get_by_role("main")).to_contain_text("S01E04", timeout=10_000)


def test_a_queued_episode_can_be_taken_out_of_the_queue(downstream, tmp_path, screen):
    queued = {
        **EPISODE,
        "id": "waiting-2004",
        "sxxeyy": "S02E04",
        "waiting": True,
        "episodeId": 2004,
        "batch": "job-2",
        "outcome": "running",
    }
    asked = []
    answer(screen, "runs", [queued])

    def remove(route):
        asked.append(route.request.url)
        answer(screen, "runs", [])  # taken out: the server's list no longer has it
        route.fulfill(content_type="application/json", body="{}")

    screen.route(re.compile(r"/api/queue/\d+/remove"), remove)
    downloads(downstream, tmp_path, screen)
    expect(screen.get_by_role("heading", name="Queued")).to_be_visible()
    assert_accessible(screen)
    screen.get_by_role("button", name="Remove Harbor Lights S02E04 from the queue").click()
    screen.get_by_role("button", name="Cancel job", exact=True).click()
    expect(screen.get_by_role("heading", name="No Downloads")).to_be_visible()
    assert [url.split("/api/")[1] for url in asked] == ["queue/2004/remove"]


def test_the_steps_after_a_download_and_a_question_for_digits(downstream, tmp_path, wide):
    joining = {**LIVE[1], "parts": None}  # add_audio: one part, so none counted
    muxing = {
        **LIVE[2],
        "live": {"phase": "muxing"},
        "mux": {"done": 1_050_000_000, "total": 1_000_000_000},
    }  # mkvmerge's count ran over
    streams(wide, [ASKING, joining, muxing])
    answer(wide, "runs", [ASKING, joining, muxing])
    downloads(downstream, tmp_path, wide)
    expect(on_screen(wide, "Joining", exact=True)).to_be_visible()
    expect(wide.get_by_role("progressbar", name="Harbor Lights S01E06")).to_have_attribute("aria-valuenow", "100")
    expect(wide.get_by_role("textbox", name=ASKING["prompt"]["text"])).to_have_attribute("inputmode", "numeric")
    assert_accessible(wide)


def test_waiting_to_import_sits_where_the_design_puts_it(downstream, tmp_path, screen):
    streams(screen, [LIVE[0]])
    answer(screen, "runs", [LIVE[0], FAILED])
    downloads(downstream, tmp_path, screen, seed=True)
    waiting = screen.get_by_text("Ready to Import", exact=False).filter(visible=True).first
    expect(waiting).to_be_visible()
    assert waiting.bounding_box()["y"] > screen.get_by_role("heading", name="Waiting for input").bounding_box()["y"]


def test_a_question_sits_where_the_design_puts_it(downstream, tmp_path, screen):
    streams(screen, [ASKING])
    answer(screen, "runs", [ASKING, FAILED])
    downloads(downstream, tmp_path, screen)
    card = screen.get_by_role("region", name=ASKING["prompt"]["text"])
    expect(card).to_be_visible()
    expect(screen.get_by_role("region", name="Waiting for input")).to_contain_text(ASKING["prompt"]["text"])
    assert card.bounding_box()["y"] < screen.get_by_role("region", name="History").bounding_box()["y"]


def test_the_details_the_design_draws(downstream, tmp_path, wide):
    stopped = {
        **FAILED,
        "id": "20261205-080000-000000-900001-S01E01",
        "sxxeyy": "S01E01",
        "outcome": "stopped",
    }
    streams(wide, [ASKING])
    answer(wide, "runs", [ASKING, FAILED, stopped])
    answer(
        wide,
        "state",
        {
            "service_names": {"ATVP": "Apple TV+"},
            "series": [
                {
                    "tvdbId": 900001,
                    "title": "Harbor Lights",
                    "fanart": "/apple-touch-icon.png",
                    "poster": "/apple-touch-icon.png",
                }
            ],
        },
    )
    answer(wide, "leftovers/import", DOWNLOADING, status=409)
    downloads(downstream, tmp_path, wide, seed=True)
    band = wide.locator(".band").first
    assert "linear-gradient" in band.evaluate(
        "b => getComputedStyle(b, '::after').backgroundImage"
    )  # the copy's ground
    square = wide.locator(f'[data-key="h:{stopped["id"]}"] .glyph use')
    assert square.evaluate("u => getComputedStyle(u).fill") != "none"  # Stopped: a filled square
    row = wide.locator(f'[data-key="h:{FAILED_RUN}"]')
    row.hover()
    assert row.evaluate("r => getComputedStyle(r).backgroundColor") != "rgba(0, 0, 0, 0)"
    wide.get_by_role("button", name="Import Harbor Lights S01E02").click()
    note = wide.get_by_role("region", name="Ready to Import").get_by_text(DOWNLOADING)
    expect(note).to_be_visible()
    assert note.evaluate("n => getComputedStyle(n).marginTop") == "10px"
    wide.set_viewport_size({"width": 390, "height": 844})
    wide.goto(wide.url.split("#")[0] + f"#/downloads/log/{FAILED_RUN}")
    expect(wide.get_by_role("region", name="History").get_by_role("log")).to_be_visible()
    expect(wide.locator(".hrow.sel")).to_contain_text("S01E03")


@pytest.mark.parametrize("bulk", [False, True])
def test_retry_options_only_retry_distinct_failed_items_in_this_job(downstream, tmp_path, screen, bulk):
    failed = {**FAILED, "batch": BATCH}
    answer(
        screen,
        "runs",
        [
            failed,
            {**OTHER, "batch": BATCH},
            {**failed, "id": FAILED_RUN + "-previous"},
            {**OTHER, "batch": "other-job", "episodeId": 1008},
            DONE,
        ],
    )
    answer(screen, "ui/download", {"outcome": "added"})
    downloads(downstream, tmp_path, screen, f"#/downloads/log/{FAILED_RUN}")
    button = "Retry 2 Failed With Options" if bulk else "Retry With Options"
    screen.get_by_role("button", name=button, exact=True).click()
    dialog = screen.get_by_role("dialog")
    dialog.get_by_label("Download Options (--flag value)").fill("--quality 720")
    dialog.get_by_label("Audio Codec Priority", exact=True).select_option("custom")
    priority = dialog.get_by_label("Audio Codec Priority value")
    expect(priority).to_have_attribute("placeholder", "Atmos, Dolby Digital+, Dolby Digital, AAC")
    priority.fill("Dolby Digital+, AAC")
    dialog.evaluate("d => Promise.all(d.getAnimations({ subtree: true }).map(a => a.finished))")
    assert_accessible(screen)
    with screen.expect_request(re.compile(r"/api/ui/download$")) as request:
        dialog.get_by_role("button", name="Retry", exact=True).click()
    data = request.value.post_data_json
    assert data["episodeIds"] == ([1003, 1007] if bulk else [1003])
    assert data["options"] == {"--quality": "720", "--acodec-priority": "EC3,AAC"}
    assert data["retry"] and data["batch"] == BATCH
    expect(dialog).to_have_count(0)


def test_error_reference_shows_matching_log_entry_as_text(downstream, tmp_path, screen):
    answer(screen, "runs", [{**FAILED, "cause": "Failed (ref 123abc)"}])
    answer(screen, "downloader/log", {"log": "Error ref 123abc: <b>missing</b>"})
    downloads(downstream, tmp_path, screen, f"#/downloads/log/{FAILED_RUN}")
    screen.get_by_role("button", name="Error ref 123abc").click()
    dialog = screen.get_by_role("dialog")
    expect(dialog).to_contain_text("<b>missing</b>")
    expect(dialog.locator("b")).to_have_count(0)


def test_a_phone_puts_what_needs_the_user_and_its_tools_above_history(downstream, tmp_path, page):
    page.set_viewport_size({"width": 390, "height": 844})
    queued = {
        **EPISODE,
        "id": "waiting-2004",
        "sxxeyy": "S02E04",
        "waiting": True,
        "episodeId": 2004,
        "outcome": "running",
    }
    history = [{**FAILED, "id": f"{FAILED_RUN}-{n}", "episodeId": 3000 + n} for n in range(25)]
    streams(page, [ASKING, LIVE[1]])
    answer(page, "busy", {"running": True, "queued": 1, "approvals": [], "audio_questions": 2})
    answer(page, "runs", [ASKING, LIVE[1], queued, *history])
    downloads(downstream, tmp_path, page, seed=True)
    main = page.get_by_role("main")
    order = [
        main.get_by_role("heading", name="In progress", exact=True),
        main.get_by_role("region", name=ASKING["prompt"]["text"]),
        main.get_by_role("link", name=re.compile("^Ready to Import")),
        main.get_by_role("heading", name="Queued", exact=True),
        main.get_by_role("link", name="Catch-Up"),
        main.get_by_role("link", name="Languages, 2 need you"),  # in the sidebar's order (#196)
        main.get_by_role("link", name="Stats"),
        main.get_by_role("heading", name="History", exact=True),
    ]
    tops = [place.bounding_box()["y"] for place in order]
    assert tops == sorted(tops), tops
    expect(main.get_by_role("link", name=re.compile("^Languages"))).to_have_count(1)  # once, with its badge
    assert_accessible(page)


@pytest.mark.parametrize(
    "run, action, href",
    [
        ({"cause": "session expired"}, "Sign In", "#/services"),
        ({"cause": "Download failed", "auth_failures": {"ATVP": "2026-12-14T18:00:00"}}, "Sign In", "#/services"),
        ({"cause": "Download failed", "failure_code": "AUTH_FAILED"}, "Sign In", "#/services"),
        ({"outcome": "import", "cause": "Sonarr refused it"}, "Review Import", "#/downloads/waiting"),
        (
            {
                "cause": "A download of this episode already waits in the downloads folder",
                "detail": "Import it or delete it in Activity, Waiting in downloads, then try again",
            },
            "Review Import",
            "#/downloads/waiting",
        ),
        ({"cause": "No space left on device"}, "Review Storage", "#/settings/downloads"),
        ({"cause": "Download failed", "failure_stage": "storage"}, "Review Storage", "#/settings/downloads"),
        ({"cause": "Only 1 GB left; room kept free exceeded"}, "Review Storage", "#/settings/downloads"),
        (
            {
                "cause": "Only 2.1 GB free in /downloads, less than the 10 GB to keep free",
                "detail": "Make room in the downloads folder",
            },
            "Review Storage",
            "#/settings/downloads",
        ),
        ({"cause": "S01E03 on ATVP is another episode, by its title"}, "Review Numbering", "#/series/900001/setup"),
        ({"cause": "Title unmatched"}, "Review Numbering", "#/series/900001/setup"),
        ({"outcome": "unavailable", "cause": "Not on ATVP yet, service unavailable"}, "Retry Later", None),
        ({"cause": "Service timed out"}, None, None),  # Retry already tries it again
    ],
    ids=[
        "sign-in",
        "auth-failures-map",
        "failure-code-auth",
        "import",
        "waiting-in-downloads",
        "storage",
        "failure-stage-storage",
        "room-kept-free",
        "free-space-preflight",
        "numbering",
        "unmatched-numbering",
        "unavailable",
        "timed-out",
    ],
)
def test_a_failed_run_offers_the_step_that_fixes_it(downstream, tmp_path, page, run, action, href):
    page.set_viewport_size({"width": 390, "height": 844})
    answer(page, "runs", [{**FAILED, **run}])
    answer(page, "ui/download", {"outcome": "added"})
    downloads(downstream, tmp_path, page, f"#/downloads/log/{FAILED_RUN}")
    main = page.get_by_role("main")
    expect(main.get_by_role("link", name="Download Diagnostic Report")).to_be_visible()
    for other in ("Sign In", "Review Import", "Review Storage", "Review Numbering", "Retry Later", "Enter Code"):
        if other != action:
            expect(main.get_by_text(other, exact=True)).to_have_count(0)
    if href:
        expect(main.get_by_role("link", name=action)).to_have_attribute("href", href)
    elif action:
        with page.expect_request(re.compile(r"/api/ui/download$")) as asked:
            main.get_by_role("button", name=action).click()
        assert asked.value.post_data_json["episodeIds"] == [1003]
        assert asked.value.post_data_json.get("defer") is (action == "Retry Later")


@pytest.mark.browser_context_args(timezone_id="Australia/Melbourne")
def test_retry_later_puts_the_episode_off_and_says_when(downstream, tmp_path, screen):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    run = {**FAILED, "outcome": "unavailable", "cause": "Not on ATVP yet, service unavailable"}
    at = 1797000000  # the server's time for the retry, in epoch seconds
    shown = f"Retries at {datetime.fromtimestamp(at, ZoneInfo('Australia/Melbourne')):%H:%M}"
    cards = [run]
    screen.route(
        re.compile(r"/api/runs(\?.*)?$"),
        lambda route: route.fulfill(body=json.dumps(cards), content_type="application/json"),
    )

    def defer(route):
        cards[:] = [{**run, "retry_at": at}]  # what /api/runs answers once the retry is put off
        route.fulfill(body=json.dumps({"deferred": True, "retry_at": at}), content_type="application/json")

    screen.route(re.compile(r"/api/ui/download$"), defer)
    downloads(downstream, tmp_path, screen, f"#/downloads/log/{FAILED_RUN}")
    main = screen.get_by_role("main")
    with screen.expect_request(re.compile(r"/api/ui/download$")) as asked:
        main.get_by_role("button", name="Retry Later").click()
    assert asked.value.post_data_json == {"episodeIds": [1003], "retry": True, "defer": True}
    expect(main.get_by_text(shown, exact=True)).to_be_visible()
    expect(main.get_by_role("button", name="Retry Later")).to_have_count(0)
    expect(screen.locator("#live")).to_have_text(shown)
    assert_accessible(screen)


def test_a_run_whose_service_asks_for_a_code_offers_to_enter_it(downstream, tmp_path, screen):
    streams(screen, [ASKING])
    answer(screen, "runs", [ASKING, FAILED])
    downloads(downstream, tmp_path, screen, f"#/downloads/log/{FAILED_RUN}")
    screen.get_by_role("link", name="Enter Code").click()
    expect(screen.get_by_role("textbox", name=ASKING["prompt"]["text"])).to_be_visible()
    expect(screen.get_by_role("textbox", name=ASKING["prompt"]["text"])).to_be_focused()
    expect(screen.get_by_role("log")).to_be_visible()


def test_storage_failure_and_paused_job_keep_their_direct_recovery_actions(downstream, tmp_path, screen):
    paused_storage = [{**PAUSED[0], "pause": {"scope": "shared", "code": "storage"}}]
    storage_fail = {**FAILED, "cause": "No space left on device"}
    streams(screen, [ASKING])
    answer(screen, "runs", [ASKING, *paused_storage, storage_fail])
    downloads(downstream, tmp_path, screen, f"#/downloads/log/{FAILED_RUN}")
    main = screen.get_by_role("main")
    expect(main.get_by_role("link", name="Review Storage")).to_have_count(2)
    assert_accessible(screen)


def test_real_paginated_runs_filter_show_more_and_deep_link(downstream, tmp_path, wide):
    from downstream.web import state_db

    server = downstream(configured(tmp_path))
    db = state_db.StateDB(server.data / "state.db")
    try:
        db.upsert_runs(
            [
                (
                    f"20261217-12{i:04d}-000001-900001-S01E{i + 1:02d}",
                    {
                        "id": f"20261217-12{i:04d}-000001-900001-S01E{i + 1:02d}",
                        "series": "Harbor Lights",
                        "tvdbId": 900001,
                        "sxxeyy": f"S01E{i + 1:02d}",
                        "episodeId": 2000 + i,
                        "service": "ATVP",
                        "outcome": "failed" if i % 5 == 0 else "downloaded",
                        "cause": "Service timed out" if i % 5 == 0 else "",
                        "started": DONE["started"],
                        "ended": DONE["ended"],
                    },
                )
                for i in range(35)
            ]
        )
    finally:
        db.close()

    seen_urls: list[str] = []
    wide.on("request", lambda req: seen_urls.append(req.url) if "/api/runs?" in req.url else None)
    streams(wide, [])
    server.log_in(wide)
    wide.goto(f"{server.url}/#/downloads")
    expect(wide.locator(".hrow")).to_have_count(20)
    expect(wide.get_by_role("button", name="Show more (15)")).to_be_visible()
    assert any("paginated=1" in u and "limit=20" in u and "offset=0" in u for u in seen_urls)

    # Show more fetches offset=20 and appends the remaining 15 rows.
    wide.get_by_role("button", name="Show more (15)").click()
    expect(wide.locator(".hrow")).to_have_count(35)
    assert any("paginated=1" in u and "offset=20" in u for u in seen_urls)

    wide.get_by_role("radio", name="Needs attention", exact=True).click()
    expect(wide.locator(".hrow")).to_have_count(7)
    assert any("outcome=attention" in url for url in seen_urls)

    # Outcome filter fetches outcome=failed from server and renders the 7 failed rows.
    wide.get_by_role("button", name=re.compile(r"^Failed\b")).click()
    expect(wide.locator(".hrow")).to_have_count(7)
    expect(wide.locator('[data-hfilter="failed"]')).to_have_attribute("aria-pressed", "true")
    assert any("paginated=1" in u and "outcome=failed" in u for u in seen_urls)

    # Deep-linking to an older downloaded run (outside Failed and outside page 1) fetches run_id and opens it in place.
    old_id = "20261217-120001-000001-900001-S01E02"
    wide.goto(f"{server.url}/#/downloads/log/{old_id}")
    expect(wide.locator(f'[data-key="l:{old_id}"]')).to_be_visible()
    assert any(f"run_id={old_id}" in u for u in seen_urls)
    wide.wait_for_function(SETTLED)
    assert_accessible(wide)


def test_retry_failed_from_waiting_skips_imports_and_prevents_a_second_retry_in_history(downstream, tmp_path, screen):
    failed = {**FAILED, "batch": BATCH}
    imported = {**DONE, "batch": BATCH, "episodeId": 1004}
    streams(screen, [])
    answer(screen, "runs", [failed, imported, {**failed, "id": FAILED_RUN + "-older"}])
    asked = []
    screen.route(
        re.compile("/api/ui/download$"),
        lambda route: (asked.append(route.request.post_data_json), route.fulfill(json={"outcome": "added"})),
    )
    downloads(downstream, tmp_path, screen)
    waiting = screen.get_by_role("region", name="Waiting for input")
    expect(waiting).to_contain_text("1 imported · 1 failed")
    waiting.get_by_role("button", name="Retry failed").click()
    expect(waiting).to_contain_text("Nothing waiting")
    screen.get_by_role("button", name="Run log").first.click()
    expect(screen.get_by_role("log")).to_contain_text("This run log is no longer available.")
    expect(on_screen(screen, "Retry queued")).to_be_visible()
    expect(screen.get_by_role("button", name=re.compile("^Retry "))).to_have_count(0)
    screen.get_by_role("button", name="Close", exact=True).click()
    expect(screen.get_by_role("log")).to_have_count(0)
    assert asked == [{"episodeIds": [1003], "batch": BATCH, "retry": True}]


def test_offline_keeps_the_last_queue_and_disables_job_actions_until_reconnected(downstream, tmp_path, screen):
    queued = {**OTHER, "outcome": "running", "waiting": True, "batch": BATCH}
    streams(screen, [])
    answer(screen, "runs", [queued])
    downloads(downstream, tmp_path, screen)
    remove = screen.get_by_role("button", name="Remove Harbor Lights S01E07 from the queue")
    expect(remove).to_be_enabled()
    screen.evaluate("window.dispatchEvent(new Event('offline'))")
    expect(remove).to_be_visible()
    expect(remove).to_be_disabled()
    with screen.expect_response(re.compile(r"/api/runs(\?.*)?$")):
        screen.get_by_role("button", name="Reconnect", exact=True).click()
    expect(remove).to_be_disabled()
    screen.evaluate("window.dispatchEvent(new Event('online'))")
    expect(remove).to_be_enabled()

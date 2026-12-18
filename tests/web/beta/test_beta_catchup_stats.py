"""Catch-Up and Stats (#461), each state the design draws: the real server, some of its answers replaced where the fakes
do not reach the state (a refusal, Sonarr down, no history)."""

import json
import re

import pytest
from playwright.sync_api import Page, Route, expect

from beta_harness import (
    NOW,
    SERIES,
    assert_accessible,
    configured,
    on_screen,
    seed_history,
)

REFUSED = "Too many downloads requested at once: wait for some to finish"  # jobs.py capacity refusal, 429
SONARR_DOWN = "Can't reach Sonarr. Check its address in Settings › Sonarr and that Sonarr is running, then try again."


def answer(page: Page, path: str, body, status: int = 200) -> None:
    """The server's answer to /api/<path> replaced: JSON, or its own words (text/plain) when refused."""
    text, kind = (body, "text/plain") if status >= 400 else (json.dumps(body), "application/json")
    page.route(
        re.compile(rf"/api/{path}(\?.*)?$"),
        lambda route: route.fulfill(status=status, body=text, content_type=kind),
    )


def both_managed(tmp_path) -> dict:
    """Harbor Lights and The Long Field managed: each misses its E03 (aired 20 days ago) and E04 (3 days ago)."""
    config = configured(tmp_path)
    config["series"][900002] = {"service": "ATVP", "title": SERIES[1][3]}
    return config


def opened(downstream, tmp_path, page: Page, hash: str, config: dict | None = None, *, expand: bool = True):
    server = downstream(config or both_managed(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/{hash}")
    if expand and hash == "#/downloads/catchup":
        page.locator("[data-expand], .empty").first.wait_for()
        while page.locator('[data-expand][aria-expanded="false"]').count():
            page.locator('[data-expand][aria-expanded="false"]').first.click()
    return server


def tick(page: Page, name: str):
    return page.get_by_role("checkbox", name=re.compile(name))


def test_catch_up_lists_by_series_and_selects_a_whole_series(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "#/downloads/catchup")
    long_field = screen.get_by_role("region", name="The Long Field")
    expect(long_field.get_by_text("2 Episodes")).to_be_visible()
    expect(tick(screen, "^Harbor Lights Episode 3 S01E03 · Aired")).not_to_be_checked()
    long_field.get_by_role("button", name="Select All of The Long Field").click()
    expect(long_field.get_by_role("checkbox")).to_have_count(2)
    for box in long_field.get_by_role("checkbox").all():
        expect(box).to_be_checked()
    expect(on_screen(screen, "2 Selected")).to_be_visible()
    long_field.get_by_role("button", name="Deselect All of The Long Field").click()
    expect(on_screen(screen, "Select Episodes")).to_be_visible()
    expect(screen.locator("[data-get]")).to_be_disabled()
    assert_accessible(screen)


def test_catch_up_filters_by_days_and_says_when_nothing_is_missing(downstream, tmp_path, screen):
    opened(downstream, tmp_path, screen, "#/downloads/catchup", configured(tmp_path))
    expect(screen.get_by_label("Aired", exact=True)).to_be_enabled()  # a disabled select takes no focus
    screen.get_by_label("Aired", exact=True).focus()  # as a person changes it: select_option alone does not focus it
    screen.get_by_label("Aired", exact=True).select_option(label="Last 7 Days")
    expect(tick(screen, "Episode 4")).to_be_visible()
    expect(tick(screen, "Episode 3")).to_have_count(0)  # aired 20 days ago
    expect(screen.get_by_label("Aired", exact=True)).to_be_focused()
    answer(screen, "missing", {"items": []})
    screen.get_by_label("Aired", exact=True).select_option(label="Last 30 Days")
    expect(screen.get_by_role("heading", name="Nothing Missing")).to_be_visible()
    expect(on_screen(screen, "Nothing aired in the last 30 days is missing.")).to_be_visible()
    expect(screen.locator("[data-get]")).to_have_count(0)  # nothing to pick: no selection either
    assert_accessible(screen)
    screen.get_by_role("button", name="Show All Time").press("Enter")
    expect(screen.get_by_role("heading", name="Caught Up")).to_be_visible()
    expect(screen.get_by_label("Aired", exact=True)).to_have_value("")
    expect(screen.get_by_label("Aired", exact=True)).to_be_focused()  # where the design puts it, not lost on the page


def test_catch_up_shows_a_refusal_and_keeps_the_selection(downstream, tmp_path, screen):
    answer(screen, "ui/download", REFUSED, 429)
    opened(downstream, tmp_path, screen, "#/downloads/catchup")
    tick(screen, "^Harbor Lights Episode 3").check()
    screen.locator("[data-get]").click()
    screen.get_by_role("dialog", name="Review selection").get_by_role("button", name="Queue 1").click()
    expect(on_screen(screen, "Not Queued")).to_be_visible()
    expect(on_screen(screen, REFUSED)).to_be_visible()
    expect(screen.locator("#live")).to_have_text(REFUSED)
    expect(tick(screen, "^Harbor Lights Episode 3")).to_be_checked()
    expect(screen.locator("[data-get]")).to_be_enabled()
    assert_accessible(screen)


def test_catch_up_that_cant_reach_sonarr_says_why(downstream, tmp_path, screen):
    answer(screen, "missing", SONARR_DOWN, 502)
    opened(downstream, tmp_path, screen, "#/downloads/catchup", expand=False)
    expect(screen.get_by_role("heading", name="Can’t Load Missing Episodes")).to_be_visible()
    expect(on_screen(screen, SONARR_DOWN)).to_be_visible()
    expect(screen.get_by_role("button", name="Try Again")).to_be_visible()
    assert_accessible(screen)


def test_a_catch_up_download_answered_after_it_was_left_says_nothing(downstream, tmp_path, page):
    page.set_viewport_size({"width": 1280, "height": 800})
    held = []
    page.route(re.compile(r"/api/ui/download$"), lambda route: held.append(route))
    opened(downstream, tmp_path, page, "#/downloads/catchup")
    tick(page, "^Harbor Lights Episode 3").check()
    page.locator("[data-get]").click()
    page.get_by_role("dialog", name="Review selection").get_by_role("button", name="Queue 1").click()
    page.evaluate("location.hash = '#/series'")  # left before the server answers
    page.wait_for_function("() => document.title.startsWith('Series')")
    assert held, "the download was not asked"
    held[0].fulfill(status=429, content_type="text/plain", body=REFUSED)
    page.wait_for_timeout(300)
    expect(page.locator("#live")).not_to_have_text(REFUSED)
    expect(on_screen(page, REFUSED)).to_have_count(0)


def stream(page: Page) -> list[Route]:
    """The live stream held silent until the test answers it with sse()."""
    routes: list[Route] = []
    page.route(re.compile(r"/api/runs/live$"), lambda route: routes.append(route))
    return routes


def sse(*sends: list, retry: int = 600000, mark: str | None = None) -> dict:
    """The stream's answer, a message for each send (with the queue's mark, its id, when given), then quiet until it is
    asked again after retry ms."""
    head = "" if mark is None else f"id: {mark}\n"
    return {
        "status": 200,
        "content_type": "text/event-stream",
        "body": f"retry: {retry}\n\n" + "".join(f"{head}data: {json.dumps(send)}\n\n" for send in sends),
    }


def until(page: Page, check) -> None:
    """For what the page's own routes see: Playwright hands a request to its route only while the test waits on the page."""
    for _ in range(100):
        if check():
            return
        page.wait_for_timeout(50)
    raise AssertionError("still not true after 5 s")


def polled(page: Page, path: str = "/api/runs?live=1") -> list:
    """The page's reads of the queue from now on: liveRuns reads it each time the stream's set of runs changes."""
    seen: list = []
    page.on(
        "request",
        lambda request: seen.append(1) if request.url.endswith(path) else None,
    )
    return seen


def run(episode: int) -> dict:
    """A download of Harbor Lights going on, as the live stream carries it."""
    code = f"S01E{episode % 1000:02}"
    return {
        "id": f"{NOW:%Y%m%d-%H%M%S}-000009-900001-{code}",
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": code,
        "service": "ATVP",
        "episodeId": episode,
        "step": "downloading",
        "live": {"progress": 40},
        "outcome": "running",
    }


def test_catch_up_offers_again_an_episode_whose_download_from_here_ended_unfiled(downstream, tmp_path, page):
    answer(page, "ui/download", {})
    live = stream(page)
    opened(downstream, tmp_path, page, "#/downloads/catchup", configured(tmp_path))
    tick(page, "^Harbor Lights Episode 3").check()
    page.locator("[data-get]").click()
    page.get_by_role("dialog", name="Review selection").get_by_role("button", name="Queue 1").click()
    expect(tick(page, "^Harbor Lights Episode 3")).to_have_count(0)  # queued: not offered again
    assert live, "the live stream was not asked"
    live[0].fulfill(**sse([run(1003)], []))  # it ran, then failed: Sonarr still misses it
    expect(tick(page, "^Harbor Lights Episode 3")).to_be_visible()


def test_catch_up_keeps_hiding_an_episode_queued_here_behind_another_download(downstream, tmp_path, page):
    answer(page, "ui/download", {})
    live = stream(page)
    opened(downstream, tmp_path, page, "#/downloads/catchup", configured(tmp_path))
    expect(tick(page, "Episode 4")).to_be_visible()
    live[0].fulfill(
        **sse([run(1001)])
    )  # another download going on: Episode 4 waits its turn, which the stream does not carry
    tick(page, "Episode 4").check()
    page.locator("[data-get]").click()
    page.get_by_role("dialog", name="Review selection").get_by_role("button", name="Queue 1").click()
    expect(tick(page, "Episode 4")).to_have_count(0)
    page.get_by_label("Aired", exact=True).select_option(label="Last 30 Days")
    expect(tick(page, "Episode 3")).to_be_visible()
    expect(tick(page, "Episode 4")).to_have_count(0)
    expect(page.locator("#live")).to_have_text("1 missing episode")


JOB = f"{NOW:%Y%m%d-%H%M%S}-a1b2c3"  # the job a download from here was queued in: its cards' batch
QUEUED = {
    "running": True,
    "outcome": "added",
    "job_id": JOB,
}  # web.py _download's answer


def history(page: Page, cards: list) -> list:
    """/api/runs answered with whatever cards holds when the page asks; returns the page's reads of it from now on."""
    page.route(re.compile(r"/api/runs(\?(?!live=).*)?$"), lambda route: route.fulfill(json=cards))
    seen: list = []
    page.on(
        "request",
        lambda request: seen.append(1) if re.search(r"/api/runs(\?(?!live=).*)?$", request.url) else None,
    )
    return seen


def card(episode: int, outcome: str) -> dict:
    """An episode's card in the job from here: still waiting its turn ("waiting"), or over (failed, cancelled)."""
    if outcome == "waiting":
        return {
            **run(episode),
            "id": f"waiting-{episode}",
            "batch": JOB,
            "step": "queued",
            "live": {},
            "waiting": True,
            "ended": None,
        }
    return {**run(episode), "batch": JOB, "outcome": outcome, "ended": NOW.isoformat()}


def test_catch_up_offers_again_episodes_whose_downloads_failed_before_the_live_downloads_listed_them(
    downstream, tmp_path, page
):
    answer(page, "ui/download", QUEUED)
    cards: list = []
    reads = history(page, cards)
    stream(page)  # silent: each failed between two of its looks, 0.5 s apart
    opened(downstream, tmp_path, page, "#/downloads/catchup", configured(tmp_path))
    page.get_by_role("button", name="Select All of Harbor Lights").click()
    page.locator("[data-get]").click()
    page.get_by_role("dialog", name="Review selection").get_by_role("button", name="Queue 2").click()
    expect(page.get_by_role("heading", name="Caught Up")).to_be_visible()  # both queued: not offered
    cards += [card(1003, "failed"), card(1004, "failed")]
    until(page, lambda: reads)
    expect(tick(page, "^Harbor Lights Episode 3")).to_be_visible()
    expect(tick(page, "^Harbor Lights Episode 4")).to_be_visible()
    expect(page.get_by_role("heading", name="Caught Up")).to_have_count(0)


def test_catch_up_offers_again_an_episode_whose_download_never_started(downstream, tmp_path, page):
    config = configured(tmp_path)
    config["series"][900001]["episode_offset"] = -3  # the service's first episode is Sonarr's E04: E03 is not on it
    opened(downstream, tmp_path, page, "#/downloads/catchup", config)
    tick(page, "^Harbor Lights Episode 3").check()
    page.locator("[data-get]").click()
    page.get_by_role("dialog", name="Review selection").get_by_role("button", name="Queue 1").click()
    expect(page.locator("#live")).to_have_text("1 episode queued")
    expect(tick(page, "^Harbor Lights Episode 3")).to_have_count(0)  # queued: not offered until its card is read
    expect(tick(page, "^Harbor Lights Episode 3")).to_be_visible(timeout=5000)  # its card read, 2 s after the answer
    page.get_by_label("Aired", exact=True).select_option(label="Last 30 Days")
    expect(tick(page, "^Harbor Lights Episode 3")).to_be_visible()


def test_catch_up_offers_again_an_episode_taken_out_of_the_queue_elsewhere(downstream, tmp_path, page):
    answer(page, "ui/download", QUEUED)
    cards: list = []
    reads = history(page, cards)
    live = stream(page)
    opened(downstream, tmp_path, page, "#/downloads/catchup", configured(tmp_path))
    expect(tick(page, "Episode 4")).to_be_visible()
    live[0].fulfill(**sse([run(1001)]))  # another download going on: Episode 4 waits its turn
    tick(page, "Episode 4").check()
    page.locator("[data-get]").click()
    page.get_by_role("dialog", name="Review selection").get_by_role("button", name="Queue 1").click()
    cards.append(card(1004, "waiting"))
    expect(page.locator("#live")).to_have_text("1 episode queued")
    until(page, lambda: reads)
    expect(tick(page, "Episode 4")).to_have_count(0)  # still waiting: not offered
    cards[:] = [card(1004, "cancelled")]  # taken out of the queue in another tab (web.py unqueue)
    expect(tick(page, "Episode 4")).to_be_visible(timeout=5000)  # the history read again 2 s on


def test_catch_up_keeps_hiding_an_episode_queued_again_in_its_job_after_a_try_that_failed(downstream, tmp_path, page):
    answer(page, "ui/download", QUEUED)
    cards: list = []
    reads = history(page, cards)
    live = stream(page)
    opened(downstream, tmp_path, page, "#/downloads/catchup", configured(tmp_path))
    expect(tick(page, "Episode 4")).to_be_visible()
    live[0].fulfill(**sse([run(1001)]))  # another download going on: Episode 4 waits its turn
    tick(page, "Episode 4").check()
    page.locator("[data-get]").click()
    page.get_by_role("dialog", name="Review selection").get_by_role("button", name="Queue 1").click()
    cards += [
        card(1004, "waiting"),
        card(1004, "failed"),
    ]  # its job tried it before: that try's card is still there
    expect(page.locator("#live")).to_have_text("1 episode queued")
    until(page, lambda: reads)
    until(page, lambda: len(reads) > 1)  # read again 2 s on: the first answer was taken in
    expect(tick(page, "Episode 4")).to_have_count(0)  # waiting again: not offered


def test_catch_up_offers_again_an_episode_it_saw_queued_once_taken_out_of_the_queue(downstream, tmp_path, page):
    queue: list = []
    page.route(re.compile(r"/api/runs\?live=1$"), lambda route: route.fulfill(json=queue))
    live = stream(page)
    opened(downstream, tmp_path, page, "#/downloads/catchup", configured(tmp_path))
    expect(tick(page, "Episode 4")).to_be_visible()
    queue.append(card(1004, "waiting"))  # queued in another tab, behind another download
    live[0].fulfill(**sse([run(1001)]))
    expect(tick(page, "Episode 4")).to_have_count(0)
    queue.clear()  # taken out of the queue; the live downloads still list only the other one
    expect(tick(page, "Episode 4")).to_be_visible(timeout=8000)  # two reads of the queue without it, 3 s apart


def test_catch_up_hides_an_episode_queued_in_another_tab_behind_a_download_going_on(downstream, tmp_path, page):
    elsewhere: list = []
    reads: list = []
    page.route(
        re.compile(r"/api/runs\?live=1$"),
        lambda route: (reads.append(1), route.fulfill(json=elsewhere)),
    )
    live = stream(page)
    opened(downstream, tmp_path, page, "#/downloads/catchup", configured(tmp_path))
    expect(tick(page, "Episode 4")).to_be_visible()
    live[0].fulfill(**sse([run(1001)], retry=100))  # another download going on; the stream back 0.1 s after it ends
    until(page, lambda: len(reads) >= 2 and len(live) > 1)  # the queue read with it, still empty, and the stream again
    elsewhere.append(card(1004, "waiting"))  # queued in another tab, behind it
    live[1].fulfill(**sse([run(1001)], mark="1"))  # the same download; only the queue's mark changed (web.py runs_live)
    expect(tick(page, "Episode 4")).to_have_count(0)


def test_catch_up_reads_the_queue_again_when_the_read_its_mark_asked_for_fails(downstream, tmp_path, page):
    answers = [{"json": []}]
    queue(page, answers)
    live = stream(page)
    opened(downstream, tmp_path, page, "#/downloads/catchup", configured(tmp_path))
    until(page, lambda: not answers)
    expect(tick(page, "Episode 4")).to_be_visible()
    answers += [
        {"status": 500},
        {"json": [card(1004, "waiting")]},
    ]  # queued in another tab; the first read of it fails
    live[0].fulfill(**sse([], mark="1"))  # nothing else going on: no card known to wait
    expect(tick(page, "Episode 4")).to_have_count(0, timeout=8000)  # read again 3 s on


def queue(page: Page, answers: list) -> list[Route]:
    """/api/runs?live=1 answered with each of answers in turn (fulfill's arguments), then held: returns the reads held."""
    held: list[Route] = []
    page.route(
        re.compile(r"/api/runs\?live=1$"),
        lambda route: route.fulfill(**answers.pop(0)) if answers else held.append(route),
    )
    return held


def waited(downstream, tmp_path, page: Page, answers: list) -> list[Route]:
    """Catch-Up open, and Episode 4 seen waiting its turn behind another download, queued in another tab."""
    held = queue(page, answers)
    live = stream(page)
    opened(downstream, tmp_path, page, "#/downloads/catchup", configured(tmp_path))
    until(page, lambda: not answers)
    expect(tick(page, "Episode 4")).to_be_visible()
    answers.append({"json": [card(1004, "waiting")]})
    live[0].fulfill(**sse([run(1001)]))
    expect(tick(page, "Episode 4")).to_have_count(0)
    return held


def test_catch_up_keeps_hiding_an_episode_whose_turn_came_until_its_download_is_listed(downstream, tmp_path, page):
    answers = [{"json": []}]
    held = waited(downstream, tmp_path, page, answers)
    answers.append({"json": []})  # its turn: out of the queue, its download not yet listed by the live downloads
    until(page, lambda: not answers)
    until(page, lambda: held)  # read again 3 s on: the read without it was taken in
    expect(tick(page, "Episode 4")).to_have_count(0)
    held[0].fulfill(json=[])  # still not listed: taken out of the queue
    expect(tick(page, "Episode 4")).to_be_visible()


def test_catch_up_reads_the_queue_again_after_a_read_that_failed(downstream, tmp_path, page):
    answers = [{"json": []}]
    waited(downstream, tmp_path, page, answers)
    answers += [
        {"status": 500},
        {"json": []},
        {"json": []},
    ]  # taken out of the queue in another tab; one read fails
    expect(tick(page, "Episode 4")).to_be_visible(timeout=12000)  # the queue read again, 3 s apart


def test_catch_up_reads_again_when_a_download_ends_while_its_list_is_read(downstream, tmp_path, page):
    live = stream(page)
    opened(downstream, tmp_path, page, "#/downloads/catchup", configured(tmp_path))
    expect(tick(page, "Episode 3")).to_be_visible()
    live[0].fulfill(**sse([run(1003)], retry=100))  # Episode 3 downloading; the stream is asked again soon after
    expect(tick(page, "Episode 3")).to_have_count(0)
    held: list[Route] = []
    page.route(re.compile(r"/api/missing(\?.*)?$"), lambda route: held.append(route))
    page.get_by_label("Aired", exact=True).focus()  # as a person changes it
    page.get_by_label("Aired", exact=True).select_option(label="Last 30 Days")
    until(page, lambda: held and len(live) > 1)
    first, polls = held[0].fetch(), polled(page)
    live[1].fulfill(**sse([]))  # it ends while the list is being read, which Sonarr read before the import
    until(page, lambda: polls)  # the page has had it
    answer(page, "missing", {"items": []})  # read again: Sonarr has it
    held[0].fulfill(response=first)
    expect(page.get_by_role("heading", name="Nothing Missing")).to_be_visible()
    expect(page.locator("#live")).to_have_text("0 missing episodes")  # what is shown, not what the older list said
    expect(page.get_by_label("Aired", exact=True)).to_be_focused()  # back on it after the second read too


def test_catch_up_offers_again_an_episode_whose_download_ended_before_its_answer(downstream, tmp_path, page):
    held: list[Route] = []
    page.route(re.compile(r"/api/ui/download$"), lambda route: held.append(route))
    live = stream(page)
    opened(downstream, tmp_path, page, "#/downloads/catchup", configured(tmp_path))
    tick(page, "^Harbor Lights Episode 3").check()
    page.locator("[data-get]").click()
    page.get_by_role("dialog", name="Review selection").get_by_role("button", name="Queue 1").click()
    until(page, lambda: held and live)
    polls = polled(page)
    live[0].fulfill(**sse([run(1003)], []))  # it started and failed before the server's answer came
    until(page, lambda: len(polls) > 1)
    held[0].fulfill(json={})
    expect(page.locator("#live")).to_have_text("1 episode queued")  # the page has had the answer
    expect(tick(page, "^Harbor Lights Episode 3")).to_be_visible()
    expect(page.locator("[data-get]")).to_be_disabled()  # nothing picked once the ask is over


def test_catch_up_asks_once_while_a_download_is_out(downstream, tmp_path, page):
    held: list[Route] = []
    page.route(re.compile(r"/api/ui/download$"), lambda route: held.append(route))
    live = stream(page)
    opened(downstream, tmp_path, page, "#/downloads/catchup", configured(tmp_path))
    page.get_by_label("Aired", exact=True).select_option(label="Last 7 Days")  # Episode 4 alone
    tick(page, "Episode 4").check()
    page.locator("[data-get]").click()
    page.get_by_role("dialog", name="Review selection").get_by_role("button", name="Queue 1").click()
    until(page, lambda: held and live)
    polls = polled(page)
    live[0].fulfill(**sse([run(1004)], []))  # it started and failed before the server's answer came: offered again
    until(page, lambda: len(polls) > 1)
    expect(tick(page, "Episode 4")).not_to_be_checked()  # its row drawn again, the selection gone with it
    tick(page, "Episode 4").check()
    page.locator("[data-get]").click(force=True)  # pressed again, whatever it shows
    page.wait_for_timeout(300)
    assert len(held) == 1, "a second download was asked while the first was out"
    held[0].fulfill(json={})
    expect(page.locator("#live")).to_have_text("1 episode queued")
    expect(page.locator("[data-get]")).to_be_enabled()  # its busy state gone: the episode picked again can be asked


def test_catch_up_reads_the_missing_list_again_when_a_download_ends(downstream, tmp_path, page):
    live = stream(page)
    opened(downstream, tmp_path, page, "#/downloads/catchup", configured(tmp_path))
    expect(tick(page, "^Harbor Lights Episode 3")).to_be_visible()
    answer(page, "missing", {"items": []})  # Sonarr has imported it since
    live[0].fulfill(**sse([run(1003)], []))  # downloaded from another screen
    expect(page.get_by_role("heading", name="Caught Up")).to_be_visible()


def test_catch_up_announces_the_episodes_it_shows(downstream, tmp_path, page):
    live = stream(page)
    opened(downstream, tmp_path, page, "#/downloads/catchup", configured(tmp_path))
    expect(tick(page, "Episode 4")).to_be_visible()
    live[0].fulfill(**sse([run(1004)]))  # downloading: not offered
    expect(tick(page, "Episode 4")).to_have_count(0)
    page.get_by_label("Aired", exact=True).select_option(label="Last 7 Days")
    expect(page.get_by_role("heading", name="Nothing Missing")).to_be_visible()
    expect(page.locator("#live")).to_have_text("0 missing episodes")


@pytest.mark.browser_context_args(timezone_id="Australia/Melbourne")
def test_stats_adds_up_the_history(downstream, tmp_path, screen):
    seed_history(tmp_path)
    opened(downstream, tmp_path, screen, "#/downloads/stats", configured(tmp_path))
    month = screen.get_by_role("region", name="Last 30 Days")
    for value, label in (
        ("3", "Downloaded"),
        ("1", "Failed"),
        ("0", "Not Imported"),
        ("75%", "Succeeded"),
        ("6 min 40 s", "Average Time"),
    ):
        expect(month.get_by_text(label, exact=True).locator("..")).to_contain_text(value)
    expect(screen.get_by_role("table", name="By Week").get_by_role("row")).to_have_count(
        9
    )  # its heading and eight weeks
    services = screen.get_by_role("table", name="By Service")
    phone = (
        screen.viewport_size["width"] < 800
    )  # its own stylesheet loaded: a phone's table leaves out the last three columns
    expect(services.get_by_role("columnheader", name="Average")).to_be_visible(visible=not phone)
    expect(services.get_by_role("row", name=re.compile(r"^Apple TV\+ 100% 4 0"))).to_be_visible()
    expect(services.get_by_role("row", name=re.compile(r"^Disney\+ 0% 0 1"))).to_be_visible()
    assert_accessible(screen)


def test_stats_without_history_or_an_answer_say_so(downstream, tmp_path, screen):
    answer(screen, "stats", {"month": {}, "weeks": [], "services": [], "since": None})
    opened(downstream, tmp_path, screen, "#/downloads/stats", configured(tmp_path))
    expect(screen.get_by_role("heading", name="No Downloads Yet")).to_be_visible()
    assert_accessible(screen)
    screen.unroute(re.compile(r"/api/stats(\?.*)?$"))
    answer(screen, "stats", "DownStream stopped answering.", 500)
    screen.reload()
    expect(screen.get_by_role("heading", name="Can’t Load Stats")).to_be_visible()
    expect(on_screen(screen, "DownStream stopped answering.")).to_be_visible()
    assert_accessible(screen)


def test_stats_wraps_a_long_service_name_within_its_table(downstream, tmp_path, screen):
    name = "A Streaming Service With A Remarkably Long Name"
    month = {"downloaded": 1, "failed": 0, "kept": 0, "success": 100, "average": 90}
    answer(
        screen,
        "stats",
        {
            "month": month,
            "weeks": [],
            "since": NOW.isoformat(),
            "services": [
                {
                    "service": name,
                    "success": 100,
                    "downloaded": 1,
                    "failed": 0,
                    "kept": 0,
                    "average": 90,
                    "last_success": NOW.isoformat(),
                }
            ],
        },
    )
    opened(downstream, tmp_path, screen, "#/downloads/stats", configured(tmp_path))
    table = screen.get_by_role("region", name="By Service").locator(".tblw")
    expect(table.get_by_role("row", name=re.compile(name))).to_be_visible()
    assert table.evaluate("e => e.scrollWidth <= e.clientWidth"), "a column of By Service is pushed out of sight"


def test_catch_up_reviews_without_a_profile_and_excludes_a_new_live_job(downstream, tmp_path, screen):
    live = stream(screen)
    asked = []
    screen.route(
        re.compile("/api/ui/download$"),
        lambda route: (asked.append(route.request.post_data_json), route.fulfill(json=QUEUED)),
    )
    opened(downstream, tmp_path, screen, "#/downloads/catchup", configured(tmp_path))
    screen.get_by_role("button", name="Select eligible").click()
    review = screen.get_by_role("dialog", name="Review selection")
    screen.get_by_role("button", name="Review 2").click()
    expect(review.get_by_role("button", name="Queue 2")).to_be_visible()
    review.get_by_role("button", name="Back").click()
    assert not asked
    screen.get_by_role("button", name="Review 2").click()
    live[0].fulfill(**sse([run(1003)]))
    expect(review).to_contain_text("already queued")
    review.get_by_role("button", name="Queue 1").click()
    expect(on_screen(screen, "1 queued · 1 skipped")).to_be_visible()
    assert asked == [{"episodeIds": [1004]}]

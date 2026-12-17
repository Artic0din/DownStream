"""Regression tests for #313: bounded incremental logs, SSE filtering/backoff/pause, timezone consistency,
non-Sxx keys, route-leave cleanup, and versioned Movies CSS loading."""

import json
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import Page, Route, expect

from beta_harness import (
    FAILED_RUN,
    FILM,
    configured,
    on_screen,
    seed_downloads,
    wait_until,
    with_radarr,
)


def _live_stream_route(page: Page, initial: list[dict], queue: str = "0"):
    """Control EventSource('/api/runs/live') from Python tests via a mock EventSource on window."""
    page.add_init_script(
        f"""(() => {{
  window.__es = [];
  window.__esDelays = [];
  const origSetTimeout = window.setTimeout.bind(window);
  window.setTimeout = (fn, ms, ...args) => {{
    if (window.__recordRetryDelays && ms >= 500 && ms <= 60000) window.__esDelays.push(ms);
    return origSetTimeout(fn, ms, ...args);
  }};
  class MockEventSource {{
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSED = 2;
    constructor(url) {{
      this.url = url;
      this.readyState = 1;
      this.closed = false;
      this.onmessage = null;
      this.onerror = null;
      this.onopen = null;
      window.__es.push(this);
      if (window.__esAutoFail) {{
        queueMicrotask(() => {{
          if (this.closed) return;
          this.readyState = window.__esFailState ?? 2;
          this.onerror?.(new Event('error'));
        }});
        return;
      }}
      queueMicrotask(() => {{
        if (this.closed) return;
        this.onopen?.(new Event('open'));
        if (window.__esInitial !== undefined) {{
          this.onmessage?.({{ data: window.__esInitial, lastEventId: window.__esQueue ?? '{queue}' }});
        }}
      }});
    }}
    close() {{
      this.closed = true;
      this.readyState = 2;
    }}
    emit(data, id = '{queue}') {{
      if (this.closed) return;
      this.onmessage?.({{ data: typeof data === 'string' ? data : JSON.stringify(data), lastEventId: String(id) }});
    }}
    fail(state = 2) {{
      this.readyState = state;
      this.onerror?.(new Event('error'));
    }}
  }}
  window.__esInitial = {json.dumps(json.dumps(initial))};
  window.__esQueue = {json.dumps(queue)};
  window.EventSource = MockEventSource;
}})();"""
    )


def test_terminal_log_defers_ws_caps_lines_and_preserves_selection(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 800})
    seed_downloads(tmp_path)
    lines = [f"line-{i:04d} payload" for i in range(1, 2201)]
    (tmp_path / "runs" / f"{FAILED_RUN}.log").write_text("\n".join(lines) + "\n")
    running = {
        "id": "run-live-1",
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": "S01E05",
        "title": "Episode 5",
        "service": "ATVP",
        "outcome": "running",
        "step": "downloading",
        "episodeId": 1005,
        "live": {"progress": 10, "speed": "10 MB/s"},
    }
    _live_stream_route(page, [running])
    ws_urls: list[str] = []
    page.on("websocket", lambda ws: ws_urls.append(ws.url))
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/downloads/log/{FAILED_RUN}")
    expect(page.get_by_role("button", name="View Details")).to_be_visible()
    page.wait_for_timeout(200)
    assert not ws_urls, f"WS should not connect while log panel is hidden: {ws_urls}"

    page.get_by_role("button", name="View Details").click()
    log = page.get_by_role("log")
    expect(log).to_contain_text("line-2200 payload")
    assert len(ws_urls) == 1

    # Retained lines must be capped so long runs cannot grow DOM unboundedly.
    rendered_lines = log.evaluate("e => e.textContent.trim().split('\\n')")
    assert len(rendered_lines) <= 2000, f"expected bounded log lines, got {len(rendered_lines)}"
    assert rendered_lines[-1] == "line-2200 payload"
    assert "line-0001 payload" not in rendered_lines

    # Select text in an existing line and keep a reference to its DOM node across 500ms SSE ticks.
    selected = page.evaluate(
        """() => {
  const pre = document.querySelector('pre[data-own]');
  const node = pre.childNodes[10];
  window.__logNode = node;
  const range = document.createRange();
  range.selectNodeContents(node);
  const sel = window.getSelection();
  sel.removeAllRanges();
  sel.addRange(range);
  return sel.toString();
}"""
    )
    assert selected.strip().startswith("line-")

    # Push several SSE progress ticks while log is open.
    for pct in (25, 50, 75):
        page.evaluate(
            "(card) => window.__es.at(-1).emit([card])",
            {**running, "live": {"progress": pct, "speed": "12 MB/s"}},
        )
    expect(on_screen(page, "75%")).to_be_visible()

    kept_node, kept_selection = page.evaluate(
        """() => {
  const pre = document.querySelector('pre[data-own]');
  return [pre.contains(window.__logNode), window.getSelection().toString()];
}"""
    )
    assert kept_node is True, "SSE progress draw replaced existing log DOM nodes"
    assert kept_selection == selected, f"SSE progress draw wiped selection: {kept_selection!r} != {selected!r}"

    # Hiding the tab closes the terminal WS; showing it again reopens it.
    page.evaluate(
        """() => {
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
  document.dispatchEvent(new Event('visibilitychange'));
}"""
    )
    expect(log).to_have_text("")
    page.evaluate(
        """() => {
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
  document.dispatchEvent(new Event('visibilitychange'));
}"""
    )
    expect(log).to_contain_text("line-2200 payload")
    assert len(ws_urls) == 2


def test_terminal_log_caps_huge_single_line_without_newlines(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 800})
    seed_downloads(tmp_path)
    (tmp_path / "runs" / f"{FAILED_RUN}.log").write_text("x" * 100_000 + "TAIL_END")
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/downloads/log/{FAILED_RUN}")
    page.get_by_role("button", name="View Details").click()
    log = page.get_by_role("log")
    expect(log).to_contain_text("TAIL_END")
    length = log.evaluate("e => e.textContent.length")
    assert length <= 32768, f"expected bounded single-line tail, got {length} chars"


def test_inbox_ignores_progress_only_sse_frames(downstream, tmp_path, page: Page):
    running = {
        "id": "run-live-1",
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": "S01E05",
        "title": "Episode 5",
        "service": "ATVP",
        "outcome": "running",
        "step": "downloading",
        "episodeId": 1005,
        "live": {"progress": 5},
    }
    _live_stream_route(page, [running], queue="0")
    server = downstream(configured(tmp_path))
    server.log_in(page)
    inbox_hits: list[str] = []
    page.on("request", lambda r: inbox_hits.append(r.url) if r.url.endswith("/api/inbox") else None)
    with page.expect_request(re.compile(r"/api/inbox$")):
        page.goto(f"{server.url}/#/inbox")
    expect(page.get_by_role("dialog", name="Notifications")).to_be_visible()
    page.wait_for_timeout(150)
    baseline = len(inbox_hits)
    assert baseline >= 1

    for pct in (15, 30, 45, 60, 75):
        page.evaluate("(c) => window.__es.at(-1).emit([c], '0')", {**running, "live": {"progress": pct}})
    page.wait_for_timeout(300)
    assert len(inbox_hits) == baseline, f"Progress-only SSE frames triggered {len(inbox_hits) - baseline} inbox fetches"

    # A new prompt or ended run should trigger a refetch.
    with page.expect_request(re.compile(r"/api/inbox$")):
        page.evaluate(
            "(c) => window.__es.at(-1).emit([c], '0')",
            {**running, "prompt": {"id": "p1", "service": "ATVP", "text": "Enter code"}},
        )
    assert len(inbox_hits) == baseline + 1


def test_movies_avoids_state_and_movies_refetch_on_progress_sse(downstream, tmp_path, page: Page, monkeypatch):
    tv_run = {
        "id": "run-tv-1",
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": "S01E05",
        "title": "Episode 5",
        "service": "ATVP",
        "outcome": "running",
        "step": "downloading",
        "episodeId": 1005,
        "live": {"progress": 10},
    }
    movie_run = {
        "id": "run-mv-1",
        "series": "The Long Harbor (2021)",
        "tvdbId": None,
        "sxxeyy": "",
        "title": None,
        "childId": f"job1:direct:ATVP:the-long-harbor:tmdb-{FILM['tmdbId']}",
        "service": "ATVP",
        "outcome": "running",
        "step": "downloading",
        "episodeId": None,
        "live": {"progress": 15},
    }
    _live_stream_route(page, [tv_run], queue="0~0")
    server = downstream(with_radarr(tmp_path))
    monkeypatch.setattr(server.web.movies, "imports_ended", 0)
    server.sonarr.radarr = [FILM]
    server.log_in(page)
    page.goto(f"{server.url}/#/series")
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()

    state_hits: list[str] = []
    movies_hits: list[str] = []
    page.on("request", lambda r: state_hits.append(r.url) if r.url.endswith("/api/state") else None)
    page.on("request", lambda r: movies_hits.append(r.url) if r.url.endswith("/api/movies") else None)

    page.goto(f"{server.url}/#/movies/{FILM['tmdbId']}")
    expect(page.get_by_role("heading", name=FILM["title"], level=1)).to_be_visible()
    base_state, base_movies = len(state_hits), len(movies_hits)

    # 500ms TV download progress and TV run start/stop must not refetch /api/state or /api/movies.
    for pct in (20, 40, 60):
        page.evaluate("(c) => window.__es.at(-1).emit([c], '0~0')", {**tv_run, "live": {"progress": pct}})
    page.evaluate("() => window.__es.at(-1).emit([], '0~0')")
    page.wait_for_timeout(300)
    assert len(state_hits) == base_state, f"Unexpected /api/state refetches: {len(state_hits) - base_state}"
    assert len(movies_hits) == base_movies, f"Unexpected /api/movies refetches: {len(movies_hits) - base_movies}"

    # Starting this movie's own download (realistic compound childId) refreshes /api/movies once, never /api/state.
    with page.expect_request(re.compile(r"/api/movies$")):
        page.evaluate("(c) => window.__es.at(-1).emit([c], '0~0')", movie_run)
    assert len(movies_hits) == base_movies + 1
    assert len(state_hits) == base_state

    # Progress updates on the same movie run must not refetch /api/movies or /api/state.
    for pct in (35, 70):
        page.evaluate("(c) => window.__es.at(-1).emit([c], '0~0')", {**movie_run, "live": {"progress": pct}})
    page.wait_for_timeout(300)
    assert len(movies_hits) == base_movies + 1
    assert len(state_hits) == base_state

    # Ending the movie download refreshes /api/movies once, without refetching /api/state.
    with page.expect_request(re.compile(r"/api/movies$")):
        page.evaluate("() => window.__es.at(-1).emit([], '0~0')")
    assert len(movies_hits) == base_movies + 2
    assert len(state_hits) == base_state

    # An actual movie import ending refreshes /api/movies once, without refetching /api/state.
    with page.expect_request(re.compile(r"/api/movies$")):
        page.evaluate("() => window.__es.at(-1).emit([], '0~1')")
    assert len(movies_hits) == base_movies + 3
    assert len(state_hits) == base_state, "Movie refresh should reuse already-loaded /api/state"


def test_non_sxx_episode_keys_do_not_throw_in_detail_and_setup(downstream, tmp_path, page: Page):
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    server = downstream(configured(tmp_path))
    server.log_in(page)
    probe_payload = {
        "series": "Harbor Lights",
        "titles": [{"key": "Special 1"}, {"key": "OVA-02"}, {"key": "2026-01-01"}],
        "season_map": {},
        "checked": datetime.now(timezone.utc).isoformat(),
    }
    page.route(
        re.compile(r"/api/probe(?:/\d+)?$"),
        lambda route: route.fulfill(json=probe_payload),
    )
    with page.expect_response(re.compile(r"/api/probe/900001$")):
        page.goto(f"{server.url}/#/series/900001")
    expect(page.get_by_role("heading", name="Harbor Lights", exact=True)).to_be_visible()
    assert not errors, f"Uncaught pageerror on non-Sxx keys in detail: {errors}"

    page.goto(f"{server.url}/#/series/900001/setup")
    panel = page.get_by_role("dialog", name="Episode matching")
    expect(panel).to_be_visible()
    panel.get_by_role("button", name="Check match", exact=True).click()
    expect(panel.locator(".m31-good")).to_contain_text("3 episodes")
    assert not errors, f"Uncaught pageerror on non-Sxx keys in setup: {errors}"


@pytest.mark.browser_context_args(timezone_id="Pacific/Auckland")
def test_timezone_consistency_in_auckland_without_weekday_drift(downstream, tmp_path, page: Page):
    """East of Melbourne (+12/+13): local midnight must not format as the previous weekday in Melbourne."""
    tz = ZoneInfo("Pacific/Auckland")
    # Mon 8 Jun 2026 10:00 NZST; episode airs Wed 10 Jun 2026 20:00 NZST.
    fixed_now = datetime(2026, 6, 8, 10, 0, tzinfo=tz)
    ep_air = datetime(2026, 6, 10, 20, 0, tzinfo=tz)
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.clock.set_fixed_time(fixed_now)
    air_iso = ep_air.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    def patch_state(route: Route):
        body = route.fetch().json()
        for s in body["series"]:
            if s["tvdbId"] == 900001:
                s["nextAiring"] = air_iso
        route.fulfill(json=body)

    page.route(re.compile(r"/api/state$"), patch_state)
    page.goto(f"{server.url}/#/series")
    tile = page.get_by_role("link", name=re.compile("^Harbor Lights"))
    expect(tile).to_contain_text("Wed 20:00")
    expect(tile).not_to_contain_text("Tue")


@pytest.mark.browser_context_args(timezone_id="America/New_York")
def test_timezone_consistency_in_new_york_across_app_and_schedule(downstream, tmp_path, page: Page):
    """West of UTC (-4/-5): timestamps and schedule headings must align to New York, not Melbourne or UTC-1."""
    tz = ZoneInfo("America/New_York")
    fixed_now = datetime(2026, 6, 8, 10, 0, tzinfo=tz)  # Mon 8 Jun 2026 10:00 EDT
    ep_air = datetime(2026, 6, 10, 20, 0, tzinfo=tz)  # Wed 10 Jun 2026 20:00 EDT (Thu 10:00 in Melbourne)
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.clock.set_fixed_time(fixed_now)
    air_iso = ep_air.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    page.route(
        re.compile(r"/api/calendar\?"),
        lambda route: route.fulfill(
            json=[
                {
                    "tvdbId": 900001,
                    "series": "Harbor Lights",
                    "sxxeyy": "S01E06",
                    "title": "Episode 6",
                    "airDateUtc": air_iso,
                    "managed": True,
                    "hasFile": False,
                    "waitingImport": False,
                },
                {
                    "tvdbId": 900002,
                    "series": "The Long Field",
                    "sxxeyy": "S01E06",
                    "title": "Episode 6",
                    "airDateUtc": air_iso,
                    "managed": False,
                    "hasFile": False,
                    "waitingImport": False,
                },
            ]
        ),
    )
    page.goto(f"{server.url}/#/schedule")
    page.get_by_role("button", name="Week", exact=True).click()
    expect(page.get_by_role("heading", name=re.compile(r"Wednesday,? 10 June"))).to_be_visible()
    expect(page.locator("[data-span]")).to_have_text(re.compile(r"^8 Jun(e)? – 14 Jun(e)?$"))
    expect(page.locator(".sched-item", has_text="Harbor Lights")).to_contain_text("8:00 pm")


@pytest.mark.browser_context_args(timezone_id="America/New_York")
def test_zoneless_release_time_matches_between_series_and_schedule_outside_server_tz(downstream, tmp_path, page: Page):
    """Server in Melbourne with zoneless release_time=19:30 across DST shows identical local time on Series & Schedule."""
    config = configured(tmp_path)
    config["settings"]["timezone"] = "Australia/Melbourne"
    config["series"][900001]["release_time"] = "19:30"
    server = downstream(config)
    server.log_in(page)
    # 2026-04-04T13:30:00Z is 2026-04-05 00:30 AEDT -> release 2026-04-05 19:30 AEST = 2026-04-05T09:30:00Z = Sun 05:30 EDT.
    page.clock.set_fixed_time(datetime(2026, 4, 2, 10, 0, tzinfo=ZoneInfo("America/New_York")))
    air_iso = "2026-04-04T13:30:00Z"
    rel_iso = "2026-04-05T09:30:00Z"

    def patch_state(route: Route):
        body = route.fetch().json()
        for s in body["series"]:
            if s["tvdbId"] == 900001:
                s["nextAiring"] = air_iso
        route.fulfill(json=body)

    page.route(re.compile(r"/api/state$"), patch_state)
    page.goto(f"{server.url}/#/series")
    expect(page.get_by_role("link", name=re.compile("^Harbor Lights"))).to_contain_text("Sun 05:30")

    page.route(
        re.compile(r"/api/calendar\?"),
        lambda route: route.fulfill(
            json=[
                {
                    "tvdbId": 900001,
                    "series": "Harbor Lights",
                    "sxxeyy": "S01E06",
                    "title": "Episode 6",
                    "airDateUtc": air_iso,
                    "release": rel_iso,
                    "managed": True,
                    "hasFile": False,
                    "waitingImport": False,
                }
            ]
        ),
    )
    page.goto(f"{server.url}/#/schedule")
    page.get_by_role("button", name="Week", exact=True).click()
    expect(page.get_by_role("heading", name=re.compile(r"Sunday,? 5 Apr(il)?"))).to_be_visible()
    expect(page.locator(".sched-item", has_text="Harbor Lights")).to_contain_text("5:30 am")


def test_stale_async_modals_and_timers_do_not_leak_after_route_leave(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 800})
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    _live_stream_route(page, [], queue="0")
    server = downstream(configured(tmp_path))
    server.log_in(page)

    # 1. Series Settings sheet held while navigating away must not open on the next screen.
    held_rel: list[Route] = []
    page.route(re.compile(r"/api/series/900001/release"), lambda r: held_rel.append(r))
    # Also return a running upgrade scan to test upgradesOf timer cancellation on leave.
    upgrade_hits: list[str] = []
    page.route(
        re.compile(r"/api/upgrades"),
        lambda r: (
            upgrade_hits.append(r.request.url),
            r.fulfill(json={"items": [], "scanned": False, "scan": {"running": True, "sonarr": "", "series": ""}}),
        )[1],
    )
    page.goto(f"{server.url}/#/series/900001")
    expect(page.get_by_role("button", name="Series Settings")).to_be_visible()
    page.get_by_role("button", name="Series Settings").click()
    wait_until(lambda: len(held_rel) == 1)

    # Navigate away before release request finishes and before 1500ms upgrade poll fires.
    page.evaluate("location.hash = '#/downloads/stats'")
    expect(page.get_by_role("heading", name="Stats", level=1)).to_be_visible()
    left_upgrades = len(upgrade_hits)

    held_rel[0].fulfill(json={"suggestion": None, "seen": 0})
    page.wait_for_timeout(1900)
    assert page.locator("dialog[open]").count() == 0, "Stale Series Settings dialog opened after route leave"
    assert len(upgrade_hits) == left_upgrades, "upgradesOf timer kept polling after leaving series detail"

    # 2. Downloads showReference closed before response must not throw; openJobOpts left must not open sheet.
    held_ref: list[Route] = []
    held_opts: list[Route] = []
    page.route(re.compile(r"/api/downloader/log\?ref="), lambda r: held_ref.append(r))
    options_url = "**/api/jobs/job-1/options"
    page.route(options_url, lambda r: held_opts.append(r))
    run_with_ref = {
        "id": FAILED_RUN,
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": "S01E03",
        "title": "Episode 3",
        "service": "ATVP",
        "outcome": "failed",
        "cause": "Download failed (ref abc12345)",
        "episodeId": 1003,
        "batch": "job-1",
    }
    live_batch = {
        "id": "run-live-2",
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": "S01E05",
        "title": "Episode 5",
        "service": "ATVP",
        "outcome": "running",
        "step": "downloading",
        "episodeId": 1005,
        "batch": "job-1",
        "live": {"progress": 20},
    }
    page.route(re.compile(r"/api/runs(\?.*)?$"), lambda r: r.fulfill(json=[run_with_ref, live_batch]))
    page.goto(f"{server.url}/#/downloads/log/{FAILED_RUN}")
    expect(page.get_by_role("button", name="Error ref abc12345")).to_be_visible()
    page.get_by_role("button", name="Error ref abc12345").click()
    wait_until(lambda: len(held_ref) == 1)
    page.get_by_role("dialog").get_by_role("button", name="Close").click()
    held_ref[0].fulfill(json={"log": "late trace"})
    page.wait_for_timeout(150)
    assert page.locator("dialog.sheet pre").text_content() == "Loading…", "Closed sheet was mutated by late response"
    assert not errors, f"Closing showReference mid-flight threw: {errors}"

    # 2b. Downloads openJobOpts held while navigating away must not open sheet on next screen.
    page.evaluate("(c) => window.__es.at(-1).emit([c], '0')", live_batch)
    page.goto(f"{server.url}/#/downloads")
    page.evaluate("(c) => window.__es.at(-1).emit([c], '0')", live_batch)
    retry_options = page.get_by_role("button", name="Retry With Options", exact=True)
    expect(retry_options).to_be_hidden()
    page.get_by_role("link", name=re.compile("^Harbor Lights S01E03")).click()
    expect(retry_options).to_be_visible()
    job_options = page.get_by_role("button", name="Options", exact=True)
    expect(job_options).to_be_visible()
    with page.expect_request(options_url, timeout=5000):
        job_options.click()
    page.evaluate("location.hash = '#/downloads/stats'")
    expect(page.get_by_role("heading", name="Stats", level=1)).to_be_visible()
    assert len(held_opts) == 1
    held_opts[0].fulfill(json={"options": {}, "service_options": {}})
    page.wait_for_timeout(200)
    assert page.locator("dialog[open]").count() == 0, "Stale Job Options dialog opened after route leave"

    # 3. Catch-Up checking timer must cancel on route leave.
    runs_after: list[str] = []
    page.unroute(re.compile(r"/api/runs(\?.*)?$"))
    page.route(
        re.compile(r"/api/runs(\?.*)?$"),
        lambda r: (runs_after.append(r.request.url), r.fulfill(json=[]))[1],
    )
    page.route(
        re.compile(r"/api/ui/download$"),
        lambda r: r.fulfill(json={"job_id": "job-cu-1"}),
    )
    page.goto(f"{server.url}/#/downloads/catchup")
    page.locator("[data-expand]").first.click()
    page.get_by_role("checkbox", name=re.compile("Episode 3")).check()
    page.get_by_role("button", name="Download").click()
    expect(page.locator("#live")).to_have_text("1 episode queued")
    page.evaluate("location.hash = '#/downloads/stats'")
    expect(page.get_by_role("heading", name="Stats", level=1)).to_be_visible()
    before_cu = len(runs_after)
    page.wait_for_timeout(2400)
    assert len(runs_after) == before_cu, "Catch-Up checking timer kept polling /api/runs after leaving"
    assert not errors


def test_sse_survives_bad_json_backs_off_and_pauses_when_hidden(downstream, tmp_path, page: Page):
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    _live_stream_route(page, [], queue="0")
    server = downstream(configured(tmp_path))
    server.log_in(page)
    page.goto(f"{server.url}/#/series")
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()

    # 1. Malformed JSON frame must not throw an uncaught error.
    page.evaluate("() => window.__es.at(-1).emit('{not-json', '1')")
    page.wait_for_timeout(100)
    assert not errors, f"Malformed SSE JSON caused uncaught error: {errors}"

    # 2. Consecutive SSE errors (including CONNECTING state) must schedule increasing exponential backoff delays.
    page.evaluate(
        """() => {
  window.__esDelays = [];
  window.__recordRetryDelays = true;
  window.__esAutoFail = true;
  window.__esFailState = 0;
  window.__es.at(-1).fail(0);
}"""
    )
    wait_until(lambda: len(page.evaluate("window.__esDelays")) >= 2, 10)
    delays = page.evaluate("window.__esDelays")
    assert delays[1] > delays[0], f"Expected exponential backoff, got delays={delays}"

    # 3. Going hidden pauses SSE and closes the active EventSource; becoming visible resumes it.
    page.evaluate(
        """() => {
  window.__esAutoFail = false;
  window.__recordRetryDelays = false;
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
  document.dispatchEvent(new Event('visibilitychange'));
}"""
    )
    count_while_hidden = page.evaluate("window.__es.length")
    assert page.evaluate("window.__es.every(es => es.closed)")
    page.wait_for_timeout(300)
    assert page.evaluate("window.__es.length") == count_while_hidden

    page.evaluate(
        """() => {
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
  document.dispatchEvent(new Event('visibilitychange'));
}"""
    )
    wait_until(lambda: page.evaluate("window.__es.length") == count_while_hidden + 1)
    assert page.evaluate("!window.__es.at(-1).closed")


def test_movies_loads_versioned_stylesheets_without_import_waterfall(downstream, tmp_path, page: Page):
    from urllib.parse import urlsplit
    from beta_harness import vite_asset

    server = downstream(with_radarr(tmp_path))
    server.sonarr.radarr = [FILM]
    server.log_in(page)
    css_paths: list[str] = []
    page.on(
        "response",
        lambda r: (
            css_paths.append(urlsplit(r.url).path)
            if urlsplit(r.url).path.startswith("/assets/") and urlsplit(r.url).path.endswith(".css")
            else None
        ),
    )
    page.goto(f"{server.url}/#/movies")
    expect(page.get_by_role("heading", name="Library", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Movies", exact=True)).to_have_attribute("aria-pressed", "true")
    expected = vite_asset("app.css")
    assert expected in css_paths, f"Expected hashed stylesheet {expected} to load for Movies, saw {css_paths}"
    expect(page.locator("#app")).to_have_attribute("data-screen", "series detail movies")


def test_downloads_encodes_special_ids_in_action_urls(downstream, tmp_path, page: Page):
    page.set_viewport_size({"width": 1280, "height": 800})
    special_run = "run#1?a=b"
    special_batch = "job#2?x=y"
    asking = {
        "id": special_run,
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": "S01E05",
        "title": "Episode 5",
        "service": "ATVP",
        "outcome": "running",
        "step": "downloading",
        "episodeId": 1005,
        "prompt": {"id": "p1", "service": "ATVP", "text": "Enter code"},
    }
    paused = {
        "id": "waiting-1",
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": "S01E06",
        "title": "Episode 6",
        "service": "ATVP",
        "waiting": True,
        "paused": True,
        "batch": special_batch,
        "outcome": "running",
        "episodeId": 1006,
    }
    hist = {
        "id": special_run,
        "series": "Harbor Lights",
        "tvdbId": 900001,
        "sxxeyy": "S01E03",
        "title": "Episode 3",
        "service": "ATVP",
        "outcome": "failed",
        "cause": "Failed",
        "episodeId": 1003,
    }
    _live_stream_route(page, [asking])
    server = downstream(configured(tmp_path))
    server.log_in(page)
    seen_urls: list[str] = []
    page.route(re.compile(r"/api/runs(\?.*)?$"), lambda r: r.fulfill(json=[paused, hist]))
    page.route(
        re.compile(r"/api/(runs|jobs)/"),
        lambda r: (seen_urls.append(r.request.url), r.fulfill(json={}))[1],
    )
    page.goto(f"{server.url}/#/downloads")
    page.get_by_role("textbox", name="Enter code").fill("1234")
    page.get_by_role("button", name="Send").click()
    wait_until(lambda: any("/input" in u for u in seen_urls))
    assert any("run%231%3Fa%3Db/input" in u for u in seen_urls), f"Unencoded input URL: {seen_urls}"

    page.get_by_role("button", name="Stop Harbor Lights S01E05").click()
    wait_until(lambda: any("/stop" in u for u in seen_urls))
    assert any("run%231%3Fa%3Db/stop" in u for u in seen_urls), f"Unencoded stop URL: {seen_urls}"

    page.get_by_role("button", name="Resume Harbor Lights").click()
    wait_until(lambda: any("/resume" in u for u in seen_urls))
    assert any("job%232%3Fx%3Dy/resume" in u for u in seen_urls), f"Unencoded resume URL: {seen_urls}"

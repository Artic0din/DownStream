"""Offline browser checks for the benchmark's public API, including the wrong-content control."""

import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from aiohttp import web
from conftest import serve
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import Page
from pytest_playwright import CreateContextCallback

from tools.ci import benchmark_frontend as runner
from tools.ci import benchmark_observer as observer

READY = "() => document.querySelector('main h1')?.textContent === 'Correct'"
DOCUMENT = """<!doctype html><link rel="icon" href="data:,">
<main><h1>Correct</h1><button>Go</button><input></main>"""


@pytest.fixture
def hits():
    return []


@contextmanager
def serve_site(hits):
    async def index(request):
        return web.Response(
            text=DOCUMENT,
            content_type="text/html",
            headers={"Content-Security-Policy": "script-src 'self'; object-src 'none'"},
        )

    async def asset(request):
        hits.append(request.path)
        if request.path == "/sw.js":
            return web.Response(
                text="self.addEventListener('install', () => {});",
                status=503 if "fail" in request.query else 200,
                content_type="application/javascript",
                headers={"Cache-Control": "no-store"},
            )
        if request.path == "/broken":
            broken = web.StreamResponse(headers={"Content-Length": "100"})
            await broken.prepare(request)
            await broken.write(b"short")
            request.transport.close()
            return broken
        if request.path in ("/events", "/held"):
            mime = "text/event-stream" if request.path == "/events" else "image/png"
            stream = web.StreamResponse(headers={"Content-Type": mime})
            await stream.prepare(request)
            await stream.write(b"data: ready\n\n")
            await asyncio.Event().wait()
        if request.path == "/failed":
            raise web.HTTPServiceUnavailable()
        if request.path == "/slow":
            await asyncio.sleep(0.12)
        return web.Response(
            text='<svg xmlns="http://www.w3.org/2000/svg" width="20" height="30"><rect width="20" height="30"/></svg>',
            content_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=3600" if request.path == "/cached" else "no-store"},
        )

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/{asset}", asset)
    url, stop = serve(app)
    try:
        yield url
    finally:
        stop()


@pytest.fixture
def site(hits):
    with serve_site(hits) as url:
        yield url


@pytest.fixture
def tab(new_context: CreateContextCallback, site: str):
    # The beta suite adds a route to its page fixture. Keep the observer's cache behaviour intact.
    with new_context() as context:
        page = context.new_page()
        page.add_init_script("""window.violations = 0;
            addEventListener("securitypolicyviolation", () => window.violations++);""")
        observer.install(page)
        page.goto(site)
        yield page
        assert page.evaluate("window.violations") == 0


def test_csp_navigation_starts_in_the_next_document(tab: Page, site: str):
    for _ in range(2):
        observer.arm(tab, READY, "navigation")
        tab.goto(site + "/?private=value")
        sample = observer.finish(tab)
        assert sample["online_start"] is sample["online_end"] is True
        assert sample["online_events"] == sample["offline_events"] == 0
        assert sample["requests"] == 1
        assert sample["transfer_bytes"] >= len(DOCUMENT)
        assert 0 <= sample["dom_ms"] <= sample["visible_ms"] <= sample["settled_ms"]
        assert sample["visible_lower_ms"] == sample["visible_ms"] < sample["visible_upper_ms"]
        assert sample["overflow_px"] == 0
        assert sample["dropped_frames"] is None
        assert "private" not in json.dumps(sample)
        assert site not in json.dumps(sample)


def attempt(tab, activate, ready=READY, trigger="click", timeout=1500):
    events = []
    accepted = runner.record(
        SimpleNamespace(send=events.append), "probe", 50, lambda: runner.measure(tab, trigger, ready, activate, timeout)
    )
    return accepted, events[-1][2]


def click(tab):
    tab.evaluate("document.querySelector('button').click()")


@pytest.mark.parametrize("offline", [False, True])
def test_incomplete_attempt_retains_link_and_progress_then_rearms(tab, site, offline):
    def activate():
        tab.evaluate("""document.querySelector('main').insertAdjacentHTML("beforeend", "<p role=alert>private</p>")""")
        click(tab)
        if offline:
            tab.context.set_offline(True)
            tab.wait_for_function("!navigator.onLine")

    accepted, sample = attempt(tab, activate, ready="() => true", timeout=250)
    assert tab.request.get(site).ok
    assert not accepted
    assert sample == {
        "outcome": "TimeoutError",
        "failed_requests": 0,
        "failed_worker_requests": 0,
        "online_start": True,
        "online_end": not offline,
        "offline_events": int(offline),
        "online_events": 0,
        "triggered": True,
        "dom_ready": False,
        "visible_ready": False,
        "settled_ready": False,
    }
    tab.context.set_offline(False)
    tab.wait_for_function("navigator.onLine")
    tab.evaluate("document.querySelector('[role=alert]').remove()")
    accepted, clean = attempt(tab, lambda: click(tab))
    assert accepted
    assert clean["online_start"] is clean["online_end"] is True
    assert clean["offline_events"] == clean["online_events"] == 0


@pytest.mark.parametrize("trigger", ["click", "navigation"])
def test_recovery_before_completion_is_not_an_ordinary_timing(tab, site, trigger):
    def activate():
        if trigger == "click":
            click(tab)
        tab.context.set_offline(True)
        tab.wait_for_function("!navigator.onLine")
        tab.context.set_offline(False)
        tab.wait_for_function("navigator.onLine")
        if trigger == "navigation":
            tab.goto(site)
        tab.evaluate("window.usable = true")

    accepted, sample = attempt(tab, activate, ready="() => window.usable === true", trigger=trigger)
    assert not accepted
    assert sample["outcome"] == "connectivity-changed"
    assert sample["online_start"] is sample["online_end"] is True
    assert sample["offline_events"] == sample["online_events"] == 1
    accepted, clean = attempt(tab, lambda: click(tab))
    assert accepted and clean["offline_events"] == clean["online_events"] == 0


@pytest.mark.parametrize("complete", [True, False])
def test_delayed_link_delivery_cannot_move_a_reconnect_to_the_next_visit(tab, complete):
    tab.evaluate("""() => {
        window.deferred = [];
        const deliver = window.__benchmarkLink;
        window.__benchmarkLink = (...args) => deferred.push(() => deliver(...args));
    }""")

    def reconnect():
        click(tab)
        tab.context.set_offline(True)
        tab.context.set_offline(False)
        tab.wait_for_function("deferred.length === 2")
        if complete:
            tab.evaluate("window.ready = true")

    def next_visit():
        click(tab)
        tab.evaluate("Promise.all(deferred.map(deliver => deliver()))")

    accepted, interrupted = attempt(tab, reconnect, ready="() => window.ready === true")
    clean, following = attempt(tab, next_visit)
    assert not accepted and interrupted["outcome"] == ("connectivity-changed" if complete else "TimeoutError")
    assert interrupted["offline_events"] == interrupted["online_events"] == 1
    assert clean and following["offline_events"] == following["online_events"] == 0


@pytest.mark.parametrize("complete", [True, False])
def test_navigation_rejects_a_reconnect_even_if_the_old_document_loses_its_messages(tab, site, complete):
    def replace():
        tab.evaluate("""() => {
            window.lost = 0;
            window.__benchmarkLink = () => lost++;
        }""")
        tab.context.set_offline(True)
        tab.context.set_offline(False)
        tab.wait_for_function("lost === 2")
        tab.goto(site + "?replacement")

    accepted, sample = attempt(tab, replace, READY if complete else "() => false", trigger="navigation", timeout=500)
    assert not accepted and sample["outcome"] == ("connectivity-changed" if complete else "TimeoutError")
    assert sample["offline_events"] == sample["online_events"] == 1
    assert tab.context.pages == [tab]
    assert tab.evaluate("document.hasFocus() && !document.hidden")
    if complete:
        assert sample["requests"] == 1
    assert attempt(tab, lambda: click(tab))[0]


def test_navigation_counts_changes_on_both_sides_of_document_replacement(tab, site):
    def navigate():
        for url in (site + "?next", None):
            tab.context.set_offline(True)
            tab.wait_for_function("!navigator.onLine")
            tab.context.set_offline(False)
            tab.wait_for_function("navigator.onLine")
            if url:
                tab.goto(url)
        tab.evaluate("window.ready = true")

    accepted, sample = attempt(tab, navigate, ready="() => window.ready === true", trigger="navigation")
    assert not accepted and sample["outcome"] == "connectivity-changed"
    assert sample["offline_events"] == sample["online_events"] == 2


@pytest.mark.parametrize("outcome", ["ok", "offline", "connectivity-changed"])
def test_only_interrupted_visits_count_failures_before_the_trigger(tab, outcome):
    def activate():
        assert tab.evaluate("fetch('/failed?before').then(r => r.status)") == 503
        tab.evaluate("() => new Promise(requestAnimationFrame)")
        click(tab)
        assert tab.evaluate("fetch('/failed?after').then(r => r.status)") == 503
        if outcome != "ok":
            tab.context.set_offline(True)
            tab.wait_for_function("!navigator.onLine")
            if outcome == "connectivity-changed":
                tab.context.set_offline(False)
                tab.wait_for_function("navigator.onLine")
        tab.evaluate("window.ready = true")

    accepted, sample = attempt(tab, activate, ready="() => window.ready === true")
    assert accepted == (outcome == "ok")
    assert sample["outcome"] == outcome
    assert sample["failed_requests"] == (1 if accepted else 2)
    if accepted:
        assert sample["requests"] == 1


@pytest.mark.parametrize("failure", ["timeout", "browser"])
def test_interruption_retains_failed_reads_and_available_progress(tab, failure):
    def activate():
        click(tab)
        assert tab.evaluate("fetch('/failed?private').then(r => r.status)") == 503
        tab.context.set_offline(True)
        assert tab.evaluate("fetch('/offline?private').then(() => false, () => true)")
        if failure == "browser":
            tab.evaluate("""Object.defineProperty(window.__benchmarkObserver, 'result', {
                get() { throw Error('private') }, set(value) {}
            })""")

    accepted, sample = attempt(tab, activate, ready="() => false", timeout=250)
    assert not accepted and sample["outcome"] == ("TimeoutError" if failure == "timeout" else "Error")
    assert sample["failed_requests"] == 2
    assert sample["online_start"] and not sample["online_end"] and sample["offline_events"] == 1
    assert sample["triggered"] and not sample["dom_ready"]
    assert "private" not in json.dumps(sample)
    assert "visible_ms" not in sample


@pytest.mark.parametrize("trigger", ["click", "navigation"])
def test_closed_page_preserves_observed_evidence_without_inventing_final_state(new_context, site, trigger):
    with new_context() as context:
        page = context.new_page()
        observer.install(page)
        page.goto(site)

        def close():
            if trigger == "click":
                click(page)
            else:
                page.goto(site + "?new")
            assert page.evaluate("fetch('/failed').then(r => r.status)") == 503
            context.set_offline(True)
            page.wait_for_function("!navigator.onLine")
            page.close()

        accepted, sample = attempt(page, close, ready="() => false", trigger=trigger)
        assert not context.pages
        assert not accepted and sample["outcome"] == "TargetClosedError"
        assert sample["online_start"] and sample["offline_events"] == 1
        assert sample["failed_requests"] == 1
        assert "online_end" not in sample and "visible_ms" not in sample


def test_usable_frame_while_already_offline_is_rejected(tab):
    tab.context.set_offline(True)
    tab.wait_for_function("!navigator.onLine")
    accepted, sample = attempt(tab, lambda: click(tab))
    assert not accepted
    assert sample["outcome"] == "offline"
    assert sample["online_start"] is sample["online_end"] is False
    assert sample["offline_events"] == sample["online_events"] == 0


@pytest.mark.parametrize("failure", [AssertionError, TimeoutError, BrowserError])
def test_activation_failure_does_not_leak_or_prevent_rearming(tab, failure):
    def fail():
        raise failure("private activation error")

    accepted, sample = attempt(tab, fail)
    assert not accepted and sample["outcome"] == failure.__name__
    assert sample["online_start"] is sample["online_end"] is True
    assert "private" not in json.dumps(sample)
    assert sample["triggered"] is False
    assert attempt(tab, lambda: click(tab))[0]


def test_timeout_distinguishes_blocked_controls_from_missing_input(tab):
    tab.evaluate("document.querySelector('main').inert = true")
    accepted, blocked = attempt(tab, lambda: click(tab), timeout=250)
    assert not accepted and blocked["outcome"] == "TimeoutError"
    assert blocked["triggered"] and blocked["dom_ready"] and not blocked["visible_ready"]
    for trigger in ("keydown", "navigation"):
        accepted, missing = attempt(tab, lambda: None, trigger=trigger, timeout=250)
        assert not accepted and missing["outcome"] == "TimeoutError"
        assert missing["triggered"] is missing["dom_ready"] is False
        assert missing["online_start"] is missing["online_end"] is True


@pytest.mark.parametrize(
    "markup",
    [
        "<h1>Wrong record</h1>",
        "<h1 data-lazy-fallback>Correct</h1>",
        "<h1>Correct</h1><i class=sk>placeholder</i>",
        "<h1>Correct</h1><div class=spin>waiting</div>",
        "<h1>Correct</h1><section aria-busy=true>waiting</section>",
        "<h1>Correct</h1><p>Checking quality…</p>",
        "<h1>Correct</h1><p role=status>Checking configured services</p>",
        "<h1>Correct</h1><div class=empty><span class='eicon bad'></span>Failed</div>",
        "<h1>Correct</h1><p role=alert>Failed</p>",
        "<h1>Correct</h1><img width=20 height=30 src='data:image/png,broken'>",
    ],
)
def test_false_success_times_out_and_can_be_rearmed(tab: Page, markup: str):
    observer.arm(tab, READY, "click")
    tab.evaluate(
        """html => {
        document.body.addEventListener("click", () => document.querySelector("main").innerHTML = html);
        document.querySelector('button').click();
    }""",
        markup,
    )
    with pytest.raises(TimeoutError):
        observer.finish(tab, timeout_ms=200)
    observer.arm(tab, READY, "hashchange")
    tab.evaluate("""() => {
        document.querySelector('main').innerHTML = '<h1>Correct</h1><div hidden class="sk">hidden</div>';
        location.hash = 'new';
    }""")
    assert observer.finish(tab)["requests"] == 0


@pytest.mark.parametrize("trigger", ["click", "keydown", "input", "hashchange"])
def test_waits_for_its_own_event_and_excludes_setup(tab: Page, trigger: str):
    observer.arm(tab, "() => window.activated === true", trigger)
    tab.evaluate(
        """async trigger => {
        await (await fetch('/before')).text();
        await new Promise(resolve => setTimeout(resolve, 80));
        addEventListener(trigger, event => {
            window.expectedStart = event.timeStamp;
            window.activated = true;
            requestAnimationFrame(() => window.firstFrame = performance.now());
        }, {once: true});
    }""",
        trigger,
    )
    if trigger == "click":
        tab.locator("button").click()
    elif trigger == "keydown":
        tab.keyboard.press("Enter")
    elif trigger == "input":
        tab.locator("input").fill("text")
    else:
        tab.evaluate("location.hash = 'changed'")
    sample = observer.finish(tab)
    assert sample["requests"] == 0
    assert sample["transfer_bytes"] == 0
    first_frame = tab.evaluate("window.firstFrame - window.expectedStart")
    # The next rAF confirms the observation. Billing that frame would fail this bound.
    assert sample["visible_ms"] <= first_frame + 2
    assert sample["visible_upper_ms"] >= first_frame
    assert sample["visible_ms"] == sample["settled_ms"]


@pytest.mark.parametrize("trigger", ["keydown", "navigation"])
def test_untriggered_sample_cannot_return_previous_result(tab: Page, trigger: str):
    observer.arm(tab, READY, "click")
    tab.evaluate("document.querySelector('button').click()")
    observer.finish(tab)
    observer.arm(tab, READY, trigger)
    tab.evaluate("document.querySelector('button').click()")
    with pytest.raises(TimeoutError):
        observer.finish(tab, timeout_ms=200)


def test_blocked_controls_delay_usability_but_not_dom_readiness(tab: Page):
    observer.arm(tab, READY, "click")
    tab.evaluate("""() => {
        document.querySelector('button').onclick = event => {
            const main = document.querySelector('main');
            main.inert = true;
            const entrance = main.animate([{opacity: 0}, {opacity: 1}], 150);
            entrance.finished.then(() => {
                main.inert = false;
                window.enabledAt = performance.now() - event.timeStamp;
            });
        };
        document.querySelector('button').click();
    }""")
    sample = observer.finish(tab)
    enabled = tab.evaluate("window.enabledAt")
    assert sample["dom_ms"] < enabled <= sample["visible_ms"]


def test_noop_after_document_replacement(tab: Page):
    tab.set_content(DOCUMENT)
    observer.arm(tab, READY, "click")
    tab.evaluate("""() => {
        const button = document.querySelector("button");
        button.onclick = event => requestAnimationFrame(() => window.first = performance.now() - event.timeStamp);
        button.click();
    }""")
    sample = observer.finish(tab, timeout_ms=1000)
    assert sample["visible_ms"] <= tab.evaluate("window.first") <= sample["visible_upper_ms"]


def test_open_stream_does_not_block_and_failed_read_is_counted(tab: Page):
    observer.arm(tab, "() => window.streamReady === true", "click")
    tab.evaluate("""() => {
        document.querySelector('button').onclick = async () => {
            await (await fetch('/failed')).text();
            const stream = new EventSource('/events');
            stream.onmessage = () => window.streamReady = true;
        };
        document.querySelector('button').click();
    }""")
    sample = observer.finish(tab, timeout_ms=1500)
    assert sample["requests"] == 2
    assert sample["failed_requests"] == 1
    assert sample["resource_entries"] == 1
    assert sample["completed_requests"] == 1
    assert sample["open_streams"] == 1
    assert sample["pending_requests"] == sample["transport_failures"] == 0


def test_immediate_request_survives_document_clock_rounding(tab: Page):
    # Browser timestamps lose sub-millisecond precision independently of the network process.
    tab.evaluate("""() => {
        Object.defineProperty(performance, 'timeOrigin', { value: performance.timeOrigin + 0.9 });
        document.querySelector('button').onclick = async () => {
            await (await fetch('/immediate')).text();
            window.readComplete = true;
        };
    }""")
    observer.arm(tab, "() => window.readComplete === true", "click")
    tab.evaluate("document.querySelector('button').click()")
    sample = observer.finish(tab)
    assert sample["requests"] == sample["resource_entries"] == 1


def test_needs_decode_and_tracks_the_current_image_only(tab: Page):
    observer.arm(tab, READY, "click")
    tab.evaluate("""() => {
        document.querySelector("button").onclick = event => {
            const poster = new Image(20, 30);
            poster.src = '/slow';
            const decode = poster.decode.bind(poster);
            poster.decode = async () => {
                await decode();
                await new Promise(resolve => setTimeout(resolve, 60));
                window.decoded = performance.now() - event.timeStamp;
            };
            document.querySelector("main").append(poster);
            document.body.insertAdjacentHTML("beforeend",
                '<img hidden src="data:,bad"><img style="position:absolute;top:200vh" width=40 height=50 src="data:,bad">');
        };
        document.querySelector('button').click();
    }""")
    sample = observer.finish(tab)
    assert sample["dom_ms"] < tab.evaluate("window.decoded") <= sample["visible_ms"]
    assert sample["visible_images"] == 1
    assert sample["requests"] == 1
    assert sample["transfer_bytes"] > 0


def test_replacing_artwork_while_decode_is_pending(tab: Page):
    observer.arm(tab, READY, "click")
    tab.evaluate("""() => {
        document.querySelector('button').onclick = event => {
            const poster = new Image(20, 30);
            const decode = poster.decode.bind(poster);
            poster.decode = async () => {
                await decode();
                if (poster.src.endsWith('/first')) {
                    poster.src = '/slow';
                } else {
                    window.replacementDecoded = performance.now() - event.timeStamp;
                }
            };
            poster.src = '/first';
            document.body.append(poster);
        };
        document.querySelector('button').click();
    }""")
    sample = observer.finish(tab)
    assert sample["requests"] == 2
    assert tab.evaluate("window.replacementDecoded") <= sample["visible_ms"]


def test_measures_downstream_scroll_container_overflow(tab: Page):
    tab.evaluate("""() => {
        const scroller = document.createElement('div');
        scroller.className = 'scroll';
        scroller.style.cssText = 'width: 320px; overflow:auto';
        document.body.append(scroller);
        scroller.append(document.querySelector("main"));
    }""")
    observer.arm(tab, READY, "click")
    tab.evaluate("""() => {
        document.querySelector("main").style.width = "349px";
        document.querySelector("button").click();
    }""")
    assert observer.finish(tab)["overflow_px"] == 29


def test_view_transition_does_not_report_the_outgoing_snapshot(tab: Page):
    observer.arm(tab, "() => document.querySelector('h1')?.textContent === 'New'", "click")
    tab.evaluate("""() => {
        document.querySelector('button').onclick = event => {
            const transition = document.startViewTransition(() => {
                document.querySelector('h1').textContent = 'New';
            });
            transition.finished.then(() => window.done = performance.now() - event.timeStamp);
        };
        document.querySelector('button').click();
    }""")
    sample = observer.finish(tab)
    assert sample["dom_ms"] <= tab.evaluate("window.done") <= sample["visible_ms"]


def test_motion_stalls_overflow_and_duplicate_reads(tab: Page):
    observer.arm(tab, "() => window.responseCount === 2", "click")
    tab.evaluate("""() => {
        document.querySelector('button').onclick = async event => {
            const main = document.querySelector('main');
            document.body.style.margin = '0';
            main.style.width = 'calc(100vw + 31px)';
            const until = performance.now() + 80;
            while (performance.now() < until) {}
            for (let i = 0; i < 2; i++) await (await fetch('/private?value=secret')).text();
            window.responseCount = 2;
            const animation = main.animate([{opacity: .6}, {opacity: 1}], 180);
            animation.finished.then(() => window.finishedAt = performance.now() - event.timeStamp);
        };
        document.querySelector('button').click();
    }""")
    sample = observer.finish(tab)
    assert sample["dom_ms"] >= 75
    assert sample["visible_ms"] < tab.evaluate("window.finishedAt") <= sample["settled_ms"] + 2
    assert sample["requests"] == 2
    assert sample["duplicate_requests"] == 1
    assert sample["transfer_bytes"] > 0
    assert sample["overflow_px"] == 31
    assert sample["stalls"] >= 1
    assert sample["max_frame_gap_ms"] >= 75
    if tab.evaluate("PerformanceObserver.supportedEntryTypes.includes('longtask')"):
        assert sample["long_tasks"] >= 1
    else:
        assert sample["long_tasks"] is None
    assert "secret" not in json.dumps(sample)


def test_empty_form_live_region_does_not_block_success(tab: Page):
    tab.evaluate("""() => document.querySelector('main').insertAdjacentHTML(
        'beforeend', '<p role="alert" class="fnote bad"></p>')""")
    observer.arm(tab, READY, "click")
    tab.evaluate("document.querySelector('button').click()")
    assert observer.finish(tab, timeout_ms=500)["requests"] == 0


def test_library_contract_checks_the_populated_shelf_and_exact_count(tab: Page):
    from tools.ci.benchmark_journeys import journey_table

    movies = next(j for j in journey_table("run", scale=1) if j.name == "movies")
    tab.evaluate("""() => {
        location.hash = '#/movies';
        document.querySelector('main').innerHTML = `
          <input aria-label="Filter Movies">
          ${'<a class="lib-open"><img alt="" src="/poster">Movies</a>'.repeat(48)}
          <small class="lib-pos-text">Title 1 of 1</small>`;
    }""")
    tab.evaluate("() => Promise.all([...document.images].map(img => img.decode()))")
    assert not tab.evaluate(movies.ready_js())
    tab.evaluate("""document.querySelector('.lib-pos-text').innerText = 'Title 1 of 1101'""")
    assert tab.evaluate(movies.ready_js())
    tab.evaluate("document.querySelector('.lib-open').remove()")
    assert not tab.evaluate(movies.ready_js())


def test_run_log_waits_for_the_selected_runs_contents(tab: Page):
    from tools.ci.benchmark_journeys import journey_table

    log = next(j for j in journey_table("run-1") if j.name == "run-log")
    tab.evaluate("""() => {
        location.hash = '#/downloads/log/run-1';
        document.querySelector('main').innerHTML = `
          <button data-details="run-1">Harbor Lights</button>
          <pre id="log-other" role="log">Download failed: session expired</pre>
          <pre id="log-run-1" role="log"></pre>`;
    }""")
    assert not tab.evaluate(log.ready_js())
    tab.evaluate("document.getElementById('log-run-1').innerText = 'Download failed: session expired'")
    assert tab.evaluate(log.ready_js())


@pytest.mark.parametrize("held", ["artwork", "stream"])
def test_network_evidence_does_not_wait_for_held_bodies(tab, site, hits, held):
    observer.arm(tab, "() => window.done === true", "click")
    tab.evaluate(
        """async held => {
        await (await fetch('/failed?before')).text();
        await new Promise(requestAnimationFrame);
        document.querySelector('button').click();
        await new Promise(requestAnimationFrame);
        await (await fetch('/asset?private')).text();
        if (held === 'stream') {
            window.feed = new EventSource('/events');
            await new Promise(resolve => feed.onmessage = resolve);
        } else {
            window.art = await fetch('/held');
        }
        window.done = true;
    }""",
        held,
    )
    sample = observer.finish(tab, timeout_ms=1500)
    assert hits == ["/failed", "/asset", "/events" if held == "stream" else "/held"]
    assert sample["requests"] == 2
    assert sample["completed_requests"] == sample["matched_entries"] == sample["resource_entries"] == 1
    assert sample["failed_requests"] == sample["transport_failures"] == 0
    assert sample["open_streams"] == int(held == "stream")
    assert sample["pending_requests"] == int(held == "artwork")
    assert sample["known_transfer_bytes"] > 0
    assert sample["transfer_bytes"] == (sample["known_transfer_bytes"] if held == "stream" else None)
    assert site not in json.dumps(sample) and "private" not in json.dumps(sample)
    assert not {"start", "end", "resource_names"} & sample.keys()


def start_network_probe(tab, ready="() => window.done === true"):
    observer.arm(tab, ready, "click")
    click(tab)
    # Keep these requests away from the rounded input boundary tested separately.
    tab.evaluate("() => new Promise(requestAnimationFrame)")


def test_transport_failure_is_neither_pending_nor_a_completed_http_error(tab, hits):
    start_network_probe(tab, "() => window.failed === true")
    tab.evaluate("fetch('/broken').then(r => r.text()).catch(() => window.failed = true)")
    sample = observer.finish(tab)
    assert hits == ["/broken"]
    assert sample["requests"] == sample["failed_requests"] == sample["transport_failures"] == 1
    assert sample["pending_requests"] == sample["completed_requests"] == sample["open_streams"] == 0
    assert sample["transfer_bytes"] is None


def test_reusing_decoded_artwork_does_not_invent_another_transfer(tab, hits):
    for visit in range(2):
        start_network_probe(tab, "() => document.images.length === 1")
        tab.evaluate("""async () => {
            const img = new Image();
            img.src = '/cached';
            document.querySelector('main').append(img);
            await img.decode();
        }""")
        sample = observer.finish(tab)
        assert sample["visible_images"] == 1
        assert hits == ["/cached"]
        assert sample["requests"] == sample["completed_requests"] == sample["resource_entries"] == 1 - visit
        assert sample["cached_entries"] in (0, None)
        assert (sample["transfer_bytes"] > 0) == (visit == 0)
        tab.evaluate("document.querySelector('img').remove()")


@pytest.mark.parametrize("size", ["undefined", "0"])
def test_unavailable_or_unexplained_zero_transfer_keeps_only_the_known_bytes(tab, size):
    tab.evaluate(f"""() => {{
        const proto = PerformanceResourceTiming.prototype;
        const read = Object.getOwnPropertyDescriptor(proto, 'transferSize').get;
        Object.defineProperty(proto, 'transferSize', {{ get() {{
            return this.name.endsWith('/other') ? {size} : read.call(this);
        }} }});
    }}""")
    start_network_probe(tab)
    tab.evaluate("""async () => {
        await (await fetch('/asset')).text();
        await (await fetch('/other')).text();
        window.done = true;
    }""")
    sample = observer.finish(tab)
    assert sample["requests"] == sample["completed_requests"] == sample["resource_entries"] == 2
    assert sample["cached_entries"] in (0, None)
    assert sample["unknown_transfer_entries"] == 1
    assert sample["known_transfer_bytes"] > 0
    assert sample["transfer_bytes"] is None


def test_warm_fetch_only_claims_reported_cache_hits(tab, hits, browser_name):
    tab.evaluate("fetch('/cached').then(r => r.text())")
    hits.clear()
    start_network_probe(tab)
    tab.evaluate("fetch('/cached').then(r => r.text()).then(() => window.done = true)")
    sample = observer.finish(tab)
    assert sample["completed_requests"] == sample["resource_entries"] == 1
    if browser_name == "chromium":
        assert hits == []
        assert sample["cached_entries"] == 1
        assert sample["transfer_bytes"] == 0
    else:
        assert hits == ["/cached"]
        assert sample["cached_entries"] in (0, None)
        assert sample["transfer_bytes"] > 0


@pytest.mark.parametrize("unsupported", [False, True])
def test_missing_or_unrelated_resource_evidence_cannot_establish_a_total(tab, unsupported):
    if unsupported:
        tab.evaluate("void Object.defineProperty(PerformanceObserver, 'supportedEntryTypes', {value: []})")
    else:
        tab.evaluate("""Object.defineProperty(PerformanceResourceTiming.prototype, 'name',
            {get: () => location.origin + '/unrelated'})""")
    start_network_probe(tab)
    tab.evaluate("fetch('/asset').then(r => r.text()).then(() => window.done = true)")
    sample = observer.finish(tab)
    assert sample["requests"] == sample["completed_requests"] == 1
    assert sample["transfer_bytes"] is None
    if unsupported:
        assert sample["resource_entries"] is sample["matched_entries"] is None
        assert sample["unknown_transfer_entries"] is sample["known_transfer_bytes"] is sample["cached_entries"] is None
    else:
        assert sample["resource_entries"] == 1 and sample["matched_entries"] == 0
        assert sample["known_transfer_bytes"] > 0
        assert "unrelated" not in json.dumps(sample)


def register_worker(page, fail=False):
    return page.evaluate(
        """script => navigator.serviceWorker.register(script, { updateViaCache: 'none' })
            .then(() => true, () => false)""",
        "/sw.js?private" + ("&fail" if fail else ""),
    )


@pytest.mark.browser_context_args(service_workers="allow")
@pytest.mark.parametrize("trigger", ["click", "navigation"])
@pytest.mark.parametrize("fail", [False, True])
def test_worker_registration_and_warm_revisit(tab, site, hits, browser_name, trigger, fail):
    context_starts, page_starts = [], []
    tab.context.on("request", lambda request: context_starts.append(request))
    tab.on("request", lambda request: page_starts.append(request))
    if trigger == "navigation":
        observer.arm(tab, "() => window.done === true", trigger)
        tab.goto(site)
    else:
        start_network_probe(tab)
    assert register_worker(tab, fail) == (not fail)
    tab.evaluate("window.done = true")
    sample = observer.finish(tab)

    assert hits == ["/sw.js"]
    assert tab.context.pages == [tab]
    assert len(context_starts) == 1 + int(trigger == "navigation")
    assert sample["requests"] == len(page_starts)
    assert (sample["transfer_bytes"] is None) == (browser_name == "chromium")
    assert sample["requests"] + sample["worker_requests"] == len(context_starts)
    assert sample["failed_requests"] + sample["failed_worker_requests"] == int(fail)
    assert sample["worker_requests"] == int(browser_name == "chromium")
    assert sample["failed_worker_requests"] == int(fail and browser_name == "chromium")
    assert sample["matched_entries"] == sample["completed_requests"] == sample["requests"]
    assert site not in json.dumps(sample) and "private" not in json.dumps(sample)

    accepted, warm = attempt(tab, lambda: click(tab))
    assert accepted and hits == ["/sw.js"]
    assert warm["worker_requests"] == warm["failed_worker_requests"] == 0
    assert warm["requests"] == warm["transfer_bytes"] == 0


@pytest.mark.browser_context_args(service_workers="allow")
@pytest.mark.parametrize("finish", ["cancel", "timeout", "success", "reconnect"])
def test_worker_error_before_trigger_is_retained_only_on_interruption(tab, hits, browser_name, finish):
    observer.arm(tab, READY, "click")
    assert not register_worker(tab, fail=True)
    assert hits == ["/sw.js"]
    if finish == "cancel":
        sample = observer.cancel(tab)
    elif finish == "timeout":
        with pytest.raises(observer.ObservationTimeout) as error:
            observer.finish(tab, timeout_ms=100)
        sample = error.value.evidence
    else:
        if finish == "reconnect":
            tab.context.set_offline(True)
            tab.wait_for_function("!navigator.onLine")
            tab.context.set_offline(False)
            tab.wait_for_function("navigator.onLine")
        tab.evaluate("() => new Promise(requestAnimationFrame)")
        click(tab)
        sample = observer.finish(tab)
        assert sample["requests"] == sample["worker_requests"] == 0
        assert sample["offline_events"] == sample["online_events"] == int(finish == "reconnect")
        if finish == "success":
            assert sample["transfer_bytes"] == 0
    if finish in ("cancel", "timeout"):
        assert "requests" not in sample and "worker_requests" not in sample
    assert sample["failed_requests"] + sample["failed_worker_requests"] == int(finish != "success")
    assert sample["failed_worker_requests"] == int(browser_name == "chromium" and finish != "success")
    assert attempt(tab, lambda: click(tab))[1]["worker_requests"] == 0


@pytest.mark.browser_context_args(service_workers="allow")
def test_page_fetch_of_worker_script_and_other_tabs_are_not_worker_traffic(tab, hits):
    with serve_site(hits) as other_site, tab.context.new_page() as other:
        other.goto(other_site)
        assert other.evaluate("location.origin") != tab.evaluate("location.origin")
        tab.bring_to_front()
        start_network_probe(tab)
        assert not register_worker(other, fail=True)
        assert other.evaluate("fetch('/failed').then(r => r.status)") == 503
        assert tab.evaluate("fetch('/sw.js').then(r => r.text())")
        tab.evaluate("window.done = true")
        sample = observer.finish(tab)
    assert hits == ["/sw.js", "/failed", "/sw.js"]
    assert sample["worker_requests"] == sample["failed_worker_requests"] == 0
    assert sample["requests"] == 1 and sample["failed_requests"] == 0
    assert sample["transfer_bytes"] > 0


@pytest.mark.browser_context_args(service_workers="allow")
def test_shared_origin_cannot_attribute_a_frameless_worker_to_one_tab(tab, site, hits, browser_name):
    with tab.context.new_page() as other:
        other.goto(site)
        tab.bring_to_front()
        start_network_probe(tab)
        assert not register_worker(other, fail=True)
        tab.evaluate("window.done = true")
        sample = observer.finish(tab)
    assert hits == ["/sw.js"]
    assert sample["requests"] == sample["failed_requests"] == 0
    expected = None if browser_name == "chromium" else 0
    assert sample["worker_requests"] == sample["failed_worker_requests"] == sample["transfer_bytes"] == expected

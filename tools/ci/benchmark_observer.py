"""Observe one main-document interaction at a time, without changing routing or the cache.

The caller supplies a trusted, synchronous JS predicate for the *specific* current
record, populated sections, counts and operable controls. Never interpolate user
data into code. A false predicate, incomplete frame or missing trigger times out.

visible_ms is the lower edge of a presentation opportunity. The next animation
frame confirms eligibility and supplies visible_upper_ms, without adding a frame
to the measured latency. Neither engine exposes when arbitrary pixels reached the
display. A budget inside this interval is inconclusive. settled_ms uses the same
convention after finite document animations stop. Perpetual effects are excluded.

requests counts Playwright page requests, including cache hits and open streams.
worker_requests counts worker-owned starts absent from the measured page.
Resource Timing covers completed HTTP(S) entries and the navigation, where present.
Its transferSize includes browser-estimated headers. Partial coverage is reported
separately. No URLs, DOM data, absolute times or response bodies leave this API.
"""

from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from itertools import count
from pathlib import Path
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary, ref

from playwright.sync_api import Error as BrowserError
from playwright.sync_api import Page, Request, Response
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from tools.ci.benchmark_scorecard import connection_failure, transfer_total

_SCRIPT = Path(__file__).with_suffix(".js").read_text(encoding="utf-8")
_TRIGGERS = {"navigation", "click", "keydown", "input", "hashchange"}
_attempts = count()


class ObservationError(Exception):
    def __init__(self, outcome: str, evidence: dict):
        super().__init__(outcome)
        self.sample = {**evidence, "outcome": outcome}


class ObservationTimeout(TimeoutError):
    def __init__(self, evidence: dict):
        super().__init__("No confirmed usable and settled benchmark frame")
        self.evidence = evidence


def _in_window(stamp: float, start: float, end: float) -> bool:
    # Include unavailable starts and the rounding margin on both clocks.
    return stamp <= 0 or start - 1 <= stamp <= end + 1


@dataclass
class _Sample:
    cleanup: ExitStack = field(init=False)
    requests: list[Request] = field(default_factory=list)
    worker_request_has_unique_client: dict[Request, bool] = field(default_factory=dict)
    errors: set[Request] = field(default_factory=set)
    finished: set[Request] = field(default_factory=set)
    streams: set[Request] = field(default_factory=set)
    online_start: bool | None = None
    attempt: int = field(default_factory=_attempts.__next__)
    links: dict[bool, tuple[int, int]] = field(default_factory=dict)
    monitor_counts: tuple[int, int] = (0, 0)

    def watch_navigation(self, page: Page, stack: ExitStack) -> None:
        # Neither document owns the full interval while the browser replaces the page.
        monitor = stack.enter_context(page.context.new_page())
        page.bring_to_front()
        monitor.evaluate("""() => {
            window.changes = { offline: 0, online: 0 };
            addEventListener("offline", () => changes.offline++);
            addEventListener("online", () => changes.online++);
        }""")

        def snapshot() -> None:
            counts = monitor.evaluate("window.changes")
            self.monitor_counts = counts["offline"], counts["online"]

        stack.callback(snapshot)

    def observe_link(self, link: dict) -> None:
        if link["attempt"] != self.attempt:
            return
        incoming = link["incoming"]
        offline, online = self.links.get(incoming, (0, 0))
        self.links[incoming] = max(offline, link["offline"]), max(online, link["online"])

    def connectivity(self) -> dict:
        online = sum(online for _, online in self.links.values())
        offline = sum(offline for offline, _ in self.links.values())
        monitor_offline, monitor_online = self.monitor_counts
        return {
            "online_start": self.online_start,
            "online_events": max(online, monitor_online),
            "offline_events": max(offline, monitor_offline),
        }

    def failures(self, requests: list[Request]) -> int:
        return sum(r in self.errors or r.failure is not None for r in requests)

    def worker_counts(self, window: tuple[float, float] | None) -> dict:
        workers = [
            request
            for request in self.worker_request_has_unique_client.keys() - self.requests
            if window is None or _in_window(request.timing["startTime"], *window)
        ]
        attributable = all(self.worker_request_has_unique_client[r] for r in workers)
        counts = {"failed_worker_requests": self.failures(workers) if attributable else None}
        if window is not None:
            counts["worker_requests"] = len(workers) if attributable else None
        return counts

    def interrupted(self) -> dict:
        return {**self.connectivity(), **self.worker_counts(None), "failed_requests": self.failures(self.requests)}

    def request(self, request: Request) -> None:
        self.requests.append(request)

    def request_finished(self, request: Request) -> None:
        self.finished.add(request)

    def response(self, response: Response) -> None:
        if response.status >= 400:
            self.errors.add(response.request)
        elif (
            response.status == 200
            and response.request.resource_type == "eventsource"
            and response.headers.get("content-type", "").partition(";")[0].strip().lower() == "text/event-stream"
        ):
            self.streams.add(response.request)

    def network(self, start: float, end: float, resource_names: list[str] | None) -> dict:
        included = []
        boundary = untimed = 0
        for request in self.requests:
            stamp = request.timing["startTime"]
            if not _in_window(stamp, start, end):
                continue
            if stamp <= 0:
                untimed += 1
            elif not start <= stamp <= end:
                boundary += 1
            included.append(request)

        seen = set()
        duplicates = pending = streams = failed = 0
        completed = Counter()
        for request in included:
            if request.failure is not None:
                failed += 1
            elif request in self.finished:
                completed[request.url.partition("#")[0]] += 1
            elif request in self.streams:
                streams += 1
            else:
                pending += 1
            if request.method in {"GET", "HEAD"}:
                key = (request.method, request.url)
                duplicates += int(key in seen)
                seen.add(key)
        resources = Counter(name.partition("#")[0] for name in resource_names or ())
        return {
            **self.worker_counts((start, end)),
            "requests": len(included),
            "completed_requests": completed.total(),
            "matched_entries": (resources & completed).total() if resource_names is not None else None,
            "pending_requests": pending,
            "open_streams": streams,
            "transport_failures": failed,
            "duplicate_requests": duplicates,
            "failed_requests": self.failures(included),
            "untimed_requests": untimed,
            "boundary_requests": boundary,
        }


# Page listeners own the active sample. Its cleanup stack holds the page in return.
_samples: WeakKeyDictionary[Page, ref[_Sample]] = WeakKeyDictionary()


def install(page: Page) -> None:
    """Install on a page created with browser.new_context() before its first navigation."""

    def link_changed(source, link: dict) -> None:
        active = _samples.get(source["page"])
        if active and (sample := active()) and source["frame"] == source["page"].main_frame:
            sample.observe_link(link)

    page.expose_binding("__benchmarkLink", link_changed)
    page.add_init_script(script=_SCRIPT)
    page.evaluate(_SCRIPT)


def arm(page: Page, ready_js: str, trigger: str) -> None:
    """Observe the next matching input or the next document, starting at navigation time zero."""
    if trigger not in _TRIGGERS:
        raise ValueError("Unknown benchmark trigger")
    if page in _samples:
        raise RuntimeError("Finish the previous observation first")

    sample = _Sample()

    def worker_request(request: Request) -> None:
        worker = request.service_worker
        if worker is None:
            return
        origin = urlsplit(worker.url)[:2]
        if urlsplit(page.url)[:2] == origin:
            # A worker has no frame.
            clients = [tab for tab in page.context.pages if urlsplit(tab.url)[:2] == origin]
            sample.worker_request_has_unique_client[request] = clients == [page]

    def worker_response(response: Response) -> None:
        if response.request in sample.worker_request_has_unique_client:
            sample.response(response)

    with ExitStack() as stack:
        for target, event, listener in (
            (page, "request", sample.request),
            (page, "response", sample.response),
            (page, "requestfinished", sample.request_finished),
            (page.context, "request", worker_request),
            (page.context, "response", worker_response),
        ):
            target.on(event, listener)
            stack.callback(target.remove_listener, event, listener)

        _samples[page] = ref(sample)
        stack.callback(_samples.pop, page, None)

        # Compile as Playwright script source. Page-side eval/Function would violate strict CSP.
        if trigger == "navigation":
            sample.watch_navigation(page, stack)
            # Init scripts can execute in either order.
            script = f"""if (window === top) {{
                window.__benchmarkNavigation = {{ ready: ({ready_js}), attempt: {sample.attempt} }};
                window.__benchmarkObserver?.navigate();
            }}"""
            stack.enter_context(page.add_init_script(script=script))
        predicate = "null" if trigger == "navigation" else ready_js
        sample.online_start = page.evaluate(
            f"() => window.__benchmarkObserver.arm('{trigger}', ({predicate}), {sample.attempt})"
        )
        sample.cleanup = stack.pop_all()


def _cancel(page: Page, sample: _Sample) -> dict:
    progress = {}
    with suppress(BrowserError):
        progress = page.evaluate("() => window.__benchmarkObserver?.cancel()") or {}
    if link := progress.pop("link", None):
        sample.observe_link(link)
    return sample.interrupted() | progress


def cancel(page: Page) -> dict:
    """Release an armed observation if the action failed before finish."""
    active = _samples.get(page)
    if not active or not (sample := active()):
        return {}
    with suppress(BrowserError):
        sample.cleanup.close()
    return _cancel(page, sample)


def finish(page: Page, timeout_ms: int = 10000) -> dict:
    """Return numeric diagnostics or raise TimeoutError, leaving the page ready to rearm."""
    sample = _samples[page]()
    if sample is None:
        raise RuntimeError("Missing active benchmark observation")
    try:
        with sample.cleanup:
            handle = page.wait_for_function("() => window.__benchmarkObserver?.result", timeout=timeout_ms)
            sample.cleanup.callback(handle.dispose)
            result = handle.evaluate("sample => ({...sample, ...window.__benchmarkObserver.cancel()})")
            sample.observe_link(result.pop("link"))
            network = sample.network(result.pop("start"), result.pop("end"), result.pop("resource_names"))
        observed = result | network | sample.connectivity()
        if connection_failure(observed):
            observed.update(sample.interrupted())
        observed["transfer_bytes"] = transfer_total(observed)
        return observed
    except PlaywrightTimeoutError:
        raise ObservationTimeout(_cancel(page, sample)) from None
    except BrowserError as exc:
        raise ObservationError(type(exc).__name__, _cancel(page, sample)) from None

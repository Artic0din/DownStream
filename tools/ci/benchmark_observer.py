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
Resource Timing covers completed HTTP(S) entries and the navigation, where present.
Its transferSize includes browser-estimated headers. Partial coverage is reported
separately. No URLs, DOM data, absolute times or response bodies leave this API.
"""

from __future__ import annotations

from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from pathlib import Path
from weakref import WeakKeyDictionary

from playwright.sync_api import Error as BrowserError
from playwright.sync_api import Page, Request, Response
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

_SCRIPT = Path(__file__).with_suffix(".js").read_text(encoding="utf-8")
_TRIGGERS = {"navigation", "click", "keydown", "input", "hashchange"}


class ObservationTimeout(TimeoutError):
    def __init__(self, evidence: dict):
        super().__init__("No confirmed usable and settled benchmark frame")
        self.evidence = evidence


@dataclass
class _Sample:
    cleanup: ExitStack = field(init=False)
    requests: list[Request] = field(default_factory=list)
    errors: set[Request] = field(default_factory=set)
    online_start: bool = field(init=False)
    online_events: int = 0
    offline_events: int = 0

    def connectivity(self) -> dict:
        return {
            "online_start": self.online_start,
            "online_events": self.online_events,
            "offline_events": self.offline_events,
        }

    def request(self, request: Request) -> None:
        self.requests.append(request)

    def response(self, response: Response) -> None:
        if response.status >= 400:
            self.errors.add(response.request)

    def network(self, start: float, end: float, resource_entries: int) -> dict:
        included = []
        boundary = []
        untimed = 0
        for request in self.requests:
            stamp = request.timing["startTime"]
            if stamp <= 0:
                # Pending/failed requests can lack timing. Keep them visible, flagged as uncertain.
                untimed += 1
                included.append(request)
            elif start <= stamp <= end:
                included.append(request)
            elif start - 1 <= stamp <= end + 1:
                boundary.append(request)

        # Network and document timestamps round independently. Count a request just
        # outside the window only when Resource Timing confirms a missing entry.
        confirmed = boundary[: max(0, resource_entries - len(included))]
        included.extend(confirmed)
        seen = set()
        duplicates = errors = 0
        for request in included:
            errors += int(request in self.errors or request.failure is not None)
            if request.method in {"GET", "HEAD"}:
                key = (request.method, request.url)
                duplicates += int(key in seen)
                seen.add(key)
        return {
            "requests": len(included),
            "duplicate_requests": duplicates,
            "failed_requests": errors,
            "untimed_requests": untimed,
            "boundary_requests": len(confirmed),
        }


_samples: WeakKeyDictionary[Page, _Sample] = WeakKeyDictionary()


def install(page: Page) -> None:
    """Install before the first navigation, including on the initial blank document."""

    def forget(closed: Page) -> None:
        _samples.pop(closed, None)

    def link_changed(source, event: str) -> None:
        sample = _samples.get(source["page"])
        if sample is None or source["frame"] != source["page"].main_frame:
            return
        if event == "online":
            sample.online_events += 1
        elif event == "offline":
            sample.offline_events += 1

    page.once("close", forget)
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
    with ExitStack() as stack:
        page.on("request", sample.request)
        stack.callback(page.remove_listener, "request", sample.request)
        page.on("response", sample.response)
        stack.callback(page.remove_listener, "response", sample.response)

        _samples[page] = sample
        stack.callback(_samples.pop, page, None)

        # Compile as Playwright script source. Page-side eval/Function would violate strict CSP.
        if trigger == "navigation":
            # Init scripts can execute in either order.
            script = f"""if (window === top) {{
                window.__benchmarkNavigation = ({ready_js});
                window.__benchmarkObserver?.navigate();
            }}"""
            stack.enter_context(page.add_init_script(script=script))
        predicate = "null" if trigger == "navigation" else ready_js
        sample.online_start = page.evaluate(f"() => window.__benchmarkObserver.arm('{trigger}', ({predicate}))")
        sample.cleanup = stack.pop_all()


def _cancel(page: Page, sample: _Sample) -> dict:
    progress = {}
    with suppress(BrowserError):
        progress = page.evaluate("() => window.__benchmarkObserver?.cancel()") or {}
    return sample.connectivity() | progress


def cancel(page: Page) -> dict:
    """Release an armed observation if the action failed before finish."""
    sample = _samples.get(page)
    if sample is None:
        return {}
    with sample.cleanup:
        return _cancel(page, sample)


def finish(page: Page, timeout_ms: int = 10000) -> dict:
    """Return numeric diagnostics or raise TimeoutError, leaving the page ready to rearm."""
    sample = _samples[page]
    with sample.cleanup:
        try:
            handle = page.wait_for_function("() => window.__benchmarkObserver?.result", timeout=timeout_ms)
            sample.cleanup.callback(handle.dispose)
            result = handle.evaluate("sample => ({...sample, ...window.__benchmarkObserver.cancel()})")
        except PlaywrightTimeoutError:
            raise ObservationTimeout(_cancel(page, sample)) from None

        network = sample.network(result.pop("start"), result.pop("end"), result["resource_entries"])
        if network["requests"] and not result["resource_entries"]:
            result["transfer_bytes"] = None
        return result | network | sample.connectivity()

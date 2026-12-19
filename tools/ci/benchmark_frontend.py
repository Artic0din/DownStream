#!/usr/bin/env python3
"""Profile an isolated build. Keep every attempt, including failures, in the selected output file."""

from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import os
import platform
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import closing, suppress
from pathlib import Path

from playwright.sync_api import Error as BrowserError
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.ci import benchmark_observer as observer  # noqa: E402
from tools.ci.benchmark_journeys import journey_table  # noqa: E402
from tools.ci.benchmark_scorecard import connection_failure, summarize  # noqa: E402

FINAL_CHECK_SECONDS = 5
PROFILES = {
    "desktop": {"viewport": {"width": 1280, "height": 800}, "device_scale_factor": 1},
    "mobile": {
        "viewport": {"width": 390, "height": 844},
        "device_scale_factor": 3,
        "has_touch": True,
        "is_mobile": True,
    },
}


def record(cells, name, budget, action):
    cells.send(("start", name, budget))
    try:
        result = action()
    except observer.ObservationTimeout as exc:
        result = {**exc.evidence, "outcome": "TimeoutError"}
    except observer.ObservationError as exc:
        result = exc.sample
    except (BrowserError, TimeoutError, AssertionError) as exc:
        result = {"outcome": type(exc).__name__}
    if result["outcome"] == "ok" and (failure := connection_failure(result)):
        result = {**result, "outcome": failure}
    cells.send(("sample", name, result))
    if result["outcome"] != "ok":
        print(name, result["outcome"], file=sys.stderr, flush=True)
    return result.get("outcome") == "ok"


def measure(page, trigger, ready, activate, timeout):
    observer.arm(page, ready, trigger)
    try:
        activate()
    except BaseException as exc:
        evidence = observer.cancel(page)
        if isinstance(exc, TimeoutError):
            raise observer.ObservationTimeout(evidence) from None
        if isinstance(exc, (BrowserError, AssertionError)):
            raise observer.ObservationError(type(exc).__name__, evidence) from None
        raise
    observed = observer.finish(page, timeout_ms=timeout)
    return {"outcome": "ok", **observed}


def open_page(browser, profile, server):
    context = browser.new_context(timezone_id="Australia/Melbourne", **PROFILES[profile])
    try:
        page = context.new_page()
        server.log_in(page)
        observer.install(page)
        return page
    except BaseException:
        context.close()
        raise


def visit(page, server, journey, trigger, timeout):
    def activate():
        if trigger == "navigation":
            page.goto(server.url + "/" + journey.url, wait_until="commit", timeout=timeout)
        else:
            page.evaluate("url => { location.hash = url; }", journey.url)

    return measure(page, trigger, journey.ready_js(), activate, timeout)


def sweep(browser, server, journeys, cells, args):
    if args.state == "cold":
        for journey in journeys:
            if args.runs == 1:
                print("cold/" + journey.name, file=sys.stderr, flush=True)
            page = open_page(browser, args.profile, server)
            with closing(page.context):
                record(
                    cells,
                    "cold/" + journey.name,
                    journey.budget,
                    lambda j=journey, p=page: visit(p, server, j, "navigation", args.timeout),
                )
        return

    by_name = {j.name: j for j in journey_table(server.failed_run, scale=args.scale)}
    for journey in journeys:
        page = open_page(browser, args.profile, server)
        with closing(page.context):
            origin = by_name["movies" if journey.name == "tv" else "tv"]
            page.set_default_timeout(args.timeout)
            visit(page, server, origin, "navigation", args.timeout)
            for state in ("first", "repeat"):
                if not record(
                    cells,
                    f"{state}/hash/{journey.name}",
                    16 if state == "repeat" else 50 if journey.name == "home" else journey.budget,
                    lambda j=journey, p=page: visit(p, server, j, "hashchange", args.timeout),
                ):
                    break
                if state == "first":
                    if page.locator("dialog[open]").count():
                        page.keyboard.press("Escape")
                        page.locator("dialog[open]").first.wait_for(state="hidden", timeout=args.timeout)
                    if page.evaluate("location.hash") != origin.url:
                        visit(page, server, origin, "hashchange", args.timeout)
                    else:
                        page.wait_for_function(origin.ready_js(), timeout=args.timeout)


def library(browser, server, journeys, cells, args):
    page = open_page(browser, args.profile, server)
    with closing(page.context):
        page.set_default_timeout(args.timeout)
        shelves = {j.name: j for j in journeys}
        visit(page, server, shelves["tv"], "navigation", args.timeout)
        method = "keydown" if args.state == "keyboard" else "tap" if args.profile == "mobile" else "click"
        for name, label, state in (
            ("movies", "Movies", "first"),
            ("tv", "TV Shows", "repeat"),
            ("movies", "Movies", "repeat"),
        ):
            journey = shelves[name]
            target = page.get_by_role("button", name=label, exact=True)
            action = (lambda button=target: button.press("Enter")) if method == "keydown" else getattr(target, method)
            trigger = "keydown" if method == "keydown" else "click"
            if not record(
                cells,
                f"{state}/{method}/{name}",
                16 if state == "repeat" else 50,
                lambda j=journey, a=action, trigger=trigger: measure(page, trigger, j.ready_js(), a, args.timeout),
            ):
                break


def workflows(browser, server, journeys, cells, args):
    shelves = {j.name: j for j in journeys}
    for shelf, label, title, key in (
        ("tv", "TV Shows", "Harbor Lights", "900001"),
        ("movies", "Movies", "The Long Harbor", "700001"),
    ):
        shelf_workflow(browser, server, shelves[shelf], cells, args, label, title, key)


def shelf_workflow(browser, server, journey, cells, args, label, title, key):
    shelf = journey.name
    page = open_page(browser, args.profile, server)
    with closing(page.context):
        page.set_default_timeout(args.timeout)
        visit(page, server, journey, "navigation", args.timeout)
        method = "tap" if args.profile == "mobile" else "click"

        def step(name, selector, ready, *, input_text=None, budget=50):
            target = page.locator(selector)
            action = getattr(target, method) if input_text is None else lambda: target.fill(input_text)
            trigger = "click" if input_text is None else "input"
            return record(
                cells,
                f"{shelf}/{trigger}/{name}",
                budget,
                lambda: measure(page, trigger, ready, action, args.timeout),
            )

        for layout in ("list", "grid"):
            toggle = f'button[aria-label="{layout.title()} view"]'
            ready = f"""() => Boolean(document.querySelector('{toggle}[aria-pressed="true"]') &&
                document.querySelectorAll('.lib-{layout} .lib-open').length >= 2)"""
            if not step(layout, toggle, ready, budget=16):
                break
        else:
            ready = f"""() => document.querySelectorAll('.lib-open').length === 1 &&
                document.querySelector('[data-item-key="{key}"] .lib-open')?.innerText.includes('{title}') &&
                document.querySelector('.lib-pos-text')?.innerText === 'Title 1 of 1'"""
            if not step("filter", f'input[aria-label="Filter {label}"]', ready, input_text=title, budget=16):
                return
            if not step(
                "clear-filter",
                ".lib-search-clear",
                """() => document.querySelectorAll('.lib-open').length >= 48 &&
                    document.querySelector('.lib-search input')?.value === ''""",
                budget=16,
            ):
                return
            if not step(
                "sort-filter",
                ".lib-filter-btn",
                """() => Boolean(document.querySelector('dialog[open] #lib-sf-title') &&
                    document.activeElement?.matches('dialog[open] select'))""",
            ):
                return
            page.keyboard.press("Escape")
            page.locator("dialog[open]").wait_for(state="hidden")
            if shelf == "tv":
                if not step(
                    "open-search",
                    "[data-global-search-trigger]",
                    """() =>
                        document.activeElement?.matches('dialog[open] .gs-input') === true""",
                ):
                    return
                step(
                    "search",
                    ".gs-input",
                    """() => {
                    const titles = [...document.querySelectorAll('dialog[open] .gs-row .t')].map(e => e.innerText);
                    return titles.includes("Harbor Lights") && titles.includes("The Long Harbor");
                }""",
                    input_text="Harbor",
                    budget=16,
                )
            elif method == "click":
                ready = """() => Boolean(document.activeElement?.matches('dialog[open] .cmd-input') &&
                        document.querySelector('dialog[open] #cmd-list [role="option"]'))"""
                page.keyboard.down("Control")
                try:
                    record(
                        cells,
                        "shell/keydown/command-palette",
                        50,
                        lambda ready=ready: measure(
                            page, "keydown", ready, lambda: page.keyboard.press("k"), args.timeout
                        ),
                    )
                finally:
                    page.keyboard.up("Control")


def run_browser(cells, args, server):
    from tools.ci.benchmark_fixture import verify_fixture

    with sync_playwright() as playwright, getattr(playwright, args.browser).launch() as browser:
        page = open_page(browser, args.profile, server)
        with closing(page.context):
            dataset = verify_fixture(server, page, args.scale)
            frame_ms = page.evaluate("""() => new Promise(resolve => {
                const timestamps = [];
                function frame(now) {
                    timestamps.push(now);
                    if (timestamps.length < 22) return requestAnimationFrame(frame);
                    const gaps = timestamps.slice(1).map((t, i) => t - timestamps[i]).sort((a,b) => a-b);
                    resolve(gaps[10]);
                }
                requestAnimationFrame(frame);
            })""")
        conditions = {
            "schema": 1,
            "dataset": dataset,
            "scale": args.scale,
            "engine": args.browser,
            "version": browser.version,
            "profile": PROFILES[args.profile],
            "mode": args.state,
            "timezone": "Australia/Melbourne",
            "system": platform.platform(),
            "cpu_count": os.cpu_count(),
            "host": hashlib.sha256(platform.node().encode()).hexdigest(),
            "motion": "default",
            "throttling": "none",
        }
        journeys = journey_table(server.failed_run, scale=args.scale)
        if args.only:
            journeys = [j for j in journeys if j.name in args.only]
        cells.send(("conditions", conditions, frame_ms))
        run = {"library": library, "keyboard": library, "workflows": workflows}.get(args.state, sweep)
        for _ in range(args.runs):
            run(browser, server, journeys, cells, args)
    cells.send(("done",))


def supervise(worker, args, server, report, *, deadline):
    """The WebKit driver can stop responding even to Playwright's own timeouts."""
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe()
    child = context.Process(target=worker, args=(sender, args, server))
    origin = time.monotonic()

    def offset_ms():
        return (time.monotonic() - origin) * 1000

    def complete(sample):
        samples, started = pending
        samples.append({**sample, "attempt_start_ms": started, "attempt_end_ms": offset_ms()})

    child.start()
    sender.close()
    pending = None
    try:
        while True:
            if not receiver.poll(deadline):
                report["aborted"] = "driver-timeout"
                if pending is not None:
                    complete({"outcome": "driver-timeout"})
                raise TimeoutError("Browser driver did not complete the current operation")
            event, *values = receiver.recv()
            if event == "done":
                return
            if event == "conditions":
                report["conditions"], report["frame_ms"] = values
            elif event == "start":
                name, budget = values
                cell = report["cells"].setdefault(name, {"budget_ms": budget, "samples": []})
                pending = cell["samples"], offset_ms()
            elif event == "sample":
                _, sample = values
                complete(sample)
                pending = None
    except EOFError:
        report["aborted"] = "driver-exit"
        if pending is not None:
            complete({"outcome": "driver-exit"})
        raise RuntimeError("Browser driver exited before completing the run") from None
    finally:
        if child.is_alive() and report.get("aborted"):
            child.terminate()
        child.join(3)
        if child.is_alive():
            child.kill()
            child.join()
        child.close()
        receiver.close()


def benchmark(args, folder, report):
    from tools.ci.benchmark_fixture import start_offline_server, verify_fixture

    server, stop = start_offline_server(folder, scale=args.scale, profile=args.state == "api")
    try:
        if args.state == "api":
            from types import SimpleNamespace
            from tools.ci.benchmark_backend import collect

            with sync_playwright() as playwright:
                client = SimpleNamespace(request=playwright.request.new_context())
                server.log_in(client)
                dataset = verify_fixture(server, client, args.scale)
                report["conditions"] = {
                    "schema": 1,
                    "dataset": dataset,
                    "mode": "isolated-profiled-http",
                    "reads": args.only,
                    "system": platform.platform(),
                    "python": platform.python_version(),
                    "host": hashlib.sha256(platform.node().encode()).hexdigest(),
                    "timezone": "Australia/Melbourne",
                }
                report["server_process_peak_rss_bytes"] = collect(
                    client.request, server, dataset, args.runs, report["cells"], args.only
                )
            return
        supervise(run_browser, args, server, report, deadline=max(30, args.timeout / 1000 * 3))
    finally:
        stop()


def fingerprint(paths):
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def file_provenance():
    tools = ROOT / "tools/ci"
    sources = [
        *tools.glob("benchmark_*.py"),
        tools / "benchmark_observer.js",
        ROOT / "tests/web/beta/beta_harness.py",
    ]
    dist = ROOT / "downstream/web/dist"
    return {
        "instrumentation": fingerprint(sources),
        "bundle": fingerprint(p for p in dist.rglob("*") if p.is_file()) if (dist / "index.html").is_file() else None,
    }


def checkout_output(child, deadline):
    timeout = None if deadline is None else deadline - time.monotonic()
    data, _ = child.communicate(timeout=timeout)
    if child.returncode:
        raise subprocess.CalledProcessError(child.returncode, child.args)
    return data


def provenance(*, deadline=None):
    def git(*args):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError
        with subprocess.Popen(
            ["git", *args], cwd=ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        ) as child:
            try:
                return checkout_output(child, deadline).strip()
            except BaseException:
                child.kill()
                raise

    checkout = {
        "build": git("log", "-1", "--format=%H", "--", "downstream", "frontend"),
        "harness": git("rev-parse", "HEAD"),
        "dirty": bool(git("status", "--porcelain", "--untracked-files=normal")),
    }
    if deadline is None:
        return checkout | file_provenance()

    # Only the detached verifier may exit mid-read, and only once Git has been reaped.
    watchdog = threading.Timer(deadline - time.monotonic(), os._exit, (1,))
    watchdog.start()
    try:
        return checkout | file_provenance()
    finally:
        watchdog.cancel()


def final_provenance():
    deadline = time.monotonic() + FINAL_CHECK_SECONDS
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import json, sys; from tools.ci.benchmark_frontend import provenance; "
            "print(json.dumps(provenance(deadline=float(sys.argv[1]))))",
            str(deadline),
        ],
        cwd=ROOT,
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        return json.loads(checkout_output(child, deadline))
    except BaseException as error:
        # A single-process kill would strand Git if it beat the verifier's timeout cleanup.
        if os.name != "posix" or isinstance(error, subprocess.TimeoutExpired):
            with suppress(subprocess.TimeoutExpired):
                child.wait(timeout=deadline + 1 - time.monotonic())
        # Git can outlive a crashed verifier. Its process group still has the verifier's PID.
        with suppress(ProcessLookupError):
            if os.name == "posix":
                os.killpg(child.pid, signal.SIGKILL)
            else:
                child.kill()
        with suppress(subprocess.TimeoutExpired):
            child.wait(timeout=1)
        raise
    finally:
        child.stdout.close()


def host_load():
    return os.getloadavg() if hasattr(os, "getloadavg") else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=["chromium", "webkit"])
    parser.add_argument("--profile", choices=PROFILES)
    parser.add_argument("--scale", type=int, choices=[1, 3], default=1)
    parser.add_argument("--runs", type=int, default=30)
    parser.add_argument("--state", choices=["cold", "routes", "library", "keyboard", "workflows", "api"], required=True)
    parser.add_argument("--only", nargs="+")
    parser.add_argument("--timeout", type=int, default=10000)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.state == "api":
        from tools.ci.benchmark_backend import READS

        if args.browser or args.profile:
            parser.error("API reads do not take a browser or profile.")
        args.only = args.only or list(READS)
        if len(args.only) != len(set(args.only)) or set(args.only).difference(READS):
            parser.error("Choose unique API reads from " + ", ".join(READS))
    elif not args.browser or not args.profile:
        parser.error("Browser and profile are required for UI runs.")
    elif args.only and args.state in {"cold", "routes"}:
        names = [j.name for j in journey_table("$run", scale=args.scale)]
        if len(args.only) != len(set(args.only)) or set(args.only).difference(names):
            parser.error("Choose unique journeys from " + ", ".join(names))
    if args.runs < 1 or args.timeout < 1 or (args.only and args.state in {"library", "keyboard", "workflows"}):
        parser.error("Use positive runs and timeout. Library always measures both shelves.")
    if args.output.resolve().is_relative_to(ROOT):
        parser.error("Save performance samples outside the checkout")
    identity = provenance()
    report = {
        "run_id": uuid.uuid4().hex,
        **identity,
        "runs": args.runs,
        "cells": {},
        "load": host_load(),
    }
    os.environ["TZ"] = "Australia/Melbourne"
    with args.output.open("x") as output, tempfile.TemporaryDirectory(prefix="downstream-bench-") as folder:
        try:
            benchmark(args, Path(folder), report)
        except BaseException:
            report.setdefault("aborted", "incomplete")
            raise
        finally:
            if "conditions" in report:
                report["conditions"]["instrumentation"] = identity["instrumentation"]
            checkout_error = "checkout-unverified"
            try:
                with suppress(OSError, subprocess.SubprocessError, UnicodeError, json.JSONDecodeError):
                    checkout_error = "checkout-changed" if identity != final_provenance() else None
            finally:
                if checkout_error:
                    report["checkout_error" if "aborted" in report else "aborted"] = checkout_error
                report["load_end"] = host_load()
                json.dump(report, output, indent=2, allow_nan=False)
    failed = bool(report.get("aborted"))
    api = args.state == "api"
    for name, cell in report["cells"].items():
        summary = summarize(cell["samples"], "http_ms" if api else "visible_ms", api=api)
        print(name, json.dumps(summary))
        failed |= bool(
            summary["failed_requests"]
            or (not api and any(row.get("failed_worker_requests") for row in cell["samples"]))
            or summary["failed"]
            or (not api and summary["overflow_px"] != 0)
            or summary["attempts"] != args.runs
        )
    return int(failed or not report["cells"])


if __name__ == "__main__":
    raise SystemExit(main())

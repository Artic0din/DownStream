#!/usr/bin/env python3
"""Profile an isolated build. Keep every attempt, including failures, in the selected output file."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import uuid
from contextlib import closing
from pathlib import Path

from playwright.sync_api import Error as BrowserError
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.ci.benchmark_journeys import journey_table  # noqa: E402
from tools.ci.benchmark_scorecard import summarize  # noqa: E402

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
    cell = cells.setdefault(name, {"budget_ms": budget, "samples": []})
    try:
        result = action()
    except (BrowserError, TimeoutError, AssertionError) as exc:
        result = {"outcome": type(exc).__name__}
    cell["samples"].append(result)
    return result.get("outcome") == "ok"


def measure(page, trigger, ready, activate, timeout):
    from tools.ci import benchmark_observer as observer

    observer.arm(page, ready, trigger)
    activate()
    observed = observer.finish(page, timeout_ms=timeout)
    return {"outcome": "ok", **observed}


def open_page(browser, profile, server):
    from tools.ci import benchmark_observer as observer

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
            page = open_page(browser, args.profile, server)
            with closing(page.context):
                record(
                    cells,
                    "cold/" + journey.name,
                    300,
                    lambda j=journey, p=page: visit(p, server, j, "navigation", args.timeout),
                )
        return

    for journey in journeys:
        page = open_page(browser, args.profile, server)
        with closing(page.context):
            origin = "#/movies" if journey.name == "tv" else "#/series"
            page.set_default_timeout(args.timeout)
            page.goto(server.url + "/" + origin, timeout=args.timeout)
            for state in ("first", "repeat"):
                page.locator(".lib-open").first.wait_for(timeout=args.timeout)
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
                    page.evaluate("url => { location.hash = url; }", origin)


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


def benchmark(args, folder, report):
    from tools.ci.benchmark_fixture import start_offline_server, verify_fixture

    server, stop = start_offline_server(folder, scale=args.scale)
    try:
        with sync_playwright() as playwright, getattr(playwright, args.browser).launch() as browser:
            page = open_page(browser, args.profile, server)
            with closing(page.context):
                dataset = verify_fixture(server, page, args.scale)
            report["conditions"] = {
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
            journeys = journey_table(server.failed_run)
            if args.only:
                journeys = [j for j in journeys if j.name in args.only]
                if {j.name for j in journeys} != set(args.only):
                    raise ValueError("Unknown journey")
            cells = report["cells"]
            run = library if args.state in {"library", "keyboard"} else sweep
            for _ in range(args.runs):
                run(browser, server, journeys, cells, args)
    finally:
        stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=["chromium", "webkit"], required=True)
    parser.add_argument("--profile", choices=PROFILES, required=True)
    parser.add_argument("--scale", type=int, choices=[1, 3], default=1)
    parser.add_argument("--runs", type=int, default=30)
    parser.add_argument("--state", choices=["cold", "routes", "library", "keyboard"], required=True)
    parser.add_argument("--only", nargs="+")
    parser.add_argument("--timeout", type=int, default=10000)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.runs < 1 or args.timeout < 1 or (args.only and args.state in {"library", "keyboard"}):
        parser.error("Use positive runs and timeout. Library always measures both shelves.")
    if args.output.resolve().is_relative_to(ROOT):
        parser.error("Save performance samples outside the checkout")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()  # nosec B603,B607
    report = {"run_id": uuid.uuid4().hex, "build": revision, "runs": args.runs, "cells": {}, "load": os.getloadavg()}
    os.environ["TZ"] = "Australia/Melbourne"
    with args.output.open("x") as output, tempfile.TemporaryDirectory(prefix="downstream-bench-") as folder:
        try:
            benchmark(args, Path(folder), report)
        finally:
            json.dump(report, output, indent=2, allow_nan=False)
    failed = False
    for name, cell in report["cells"].items():
        summary = summarize(cell["samples"])
        print(name, json.dumps(summary))
        failed |= bool(summary["failed"] or summary["overflow_px"] != 0 or summary["attempts"] != args.runs)
    return int(failed or not report["cells"])


if __name__ == "__main__":
    raise SystemExit(main())

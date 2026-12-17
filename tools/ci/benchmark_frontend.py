#!/usr/bin/env python3
"""Repeatable populated-data cold/warm navigation benchmark for DownStream frontend migration (#411).

Covers the live route inventory derived from app.js ROUTES (20 route patterns / 37 views,
including 19 Settings views across 14 destinations) using the shared beta_harness rich() fixture.
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import importlib
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
BETA_DIR = ROOT / "tests" / "web" / "beta"
for entry in (str(ROOT), str(BETA_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import requests  # noqa: E402
from playwright.sync_api import Page, sync_playwright  # noqa: E402

import beta_harness  # noqa: E402
import conftest as beta_conftest  # noqa: E402
import downstream.web.sync as web_sync  # noqa: E402
import downstream.web.web as web_mod  # noqa: E402
from test_beta_late_answers import ROUTES, every  # noqa: E402


def route_inventory() -> tuple[list[str], list[str], int]:
    all_views: list[str] = []
    for pattern, _module in ROUTES:
        all_views.extend(every(pattern))
    settings_views = [h for h in all_views if h == "#/settings" or h.startswith("#/settings/")]
    settings_destinations = {"#/settings" if h == "#/settings" else "/".join(h.split("/")[:3]) for h in settings_views}
    return all_views, settings_views, len(settings_destinations)


def wait_settled(page: Page, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        ready = page.evaluate(
            "() => !!document.querySelector('main:not(:has(.sk)) h1, main:not(:has(.sk)) .empty, dialog[open] [name=password]')"
        )
        if ready:
            return
        page.wait_for_timeout(15)
    raise TimeoutError(f"Route did not settle within {timeout_s}s at {page.url}")


def start_offline_server(tmp_path: Path):
    os.environ["DOWNSTREAM_DATA"] = str(tmp_path)
    os.environ["SETUP_TOKEN"] = beta_harness.SETUP_CODE
    for name in beta_conftest.SETTINGS_ENV:
        os.environ.pop(name, None)

    tmdb = beta_harness.FakeTMDB()
    sonarr = beta_harness.FakeSonarr(tmp_path / "downloads", tmdb)
    downloader = beta_harness.FakeDownloader(tmp_path)
    orig_request = requests.Session.request
    requests.Session.request = sonarr.request  # type: ignore[method-assign]

    importlib.reload(web_sync)
    web_sync.set_engine(downloader.engine)
    web = importlib.reload(web_mod)
    for folder in ("downloads", "cookies", "downloader/WVDs", "downloader/PRDs"):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
    (tmp_path / "downloader" / "downstream.yaml").write_text("serve:\n  api_secret: x\n", encoding="utf8")
    beta_harness.seed_downloads(tmp_path)
    cfg = beta_harness.rich(tmp_path)
    auth = {
        "password": web.hash_password(beta_harness.PASSWORD),
        "secret": "beta" * 16,
        "changed": beta_harness.NOW.isoformat(),
    }
    web.write_config({**cfg, "auth": auth})
    url, stop = beta_conftest.serve(web.app)
    server = beta_conftest.Server(url, tmp_path, web, sonarr, tmdb, downloader)

    def cleanup() -> None:
        try:
            stop()
        finally:
            requests.Session.request = orig_request  # type: ignore[method-assign]

    return server, cleanup


def visit_route(page: Page, route: str) -> None:
    same_path = page.evaluate(
        """(target) => {
            const cur = location.hash.split('?')[0];
            const nxt = target.split('?')[0];
            window.__benchPrev = document.querySelector('main');
            location.hash = target;
            return cur === nxt;
        }""",
        route,
    )
    if not same_path:
        page.wait_for_function("() => document.querySelector('main') !== window.__benchPrev || location.hash === ''")
    wait_settled(page)
    pwd = page.locator("dialog[open] [name=password]")
    if pwd.count():
        pwd.fill(beta_harness.PASSWORD)
        pwd.press("Enter")
        page.wait_for_function("() => !document.querySelector('dialog[open] [name=password]')")
        wait_settled(page)


def run_benchmark(runs: int) -> dict:
    os.environ["TZ"] = "Australia/Melbourne"
    all_views, settings_views, settings_dest_count = route_inventory()
    cold_series_ms: list[float] = []
    warm_all_ms: list[float] = []
    warm_settings_ms: list[float] = []
    decoded_bytes = 0
    gzip_bytes = 0
    asset_count = 0

    with tempfile.TemporaryDirectory(prefix="downstream-bench-") as tmp:
        tmp_path = Path(tmp)
        server, stop = start_offline_server(tmp_path)
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch()
                try:
                    for idx in range(runs):
                        context = browser.new_context(viewport={"width": 1280, "height": 800})
                        page = context.new_page()
                        page.route(beta_conftest.ELSEWHERE, lambda route: route.abort())
                        server.log_in(page)
                        sizes: dict[str, tuple[int, int]] = {}
                        if idx == 0:

                            def _on_response(resp, captured: dict[str, tuple[int, int]] = sizes) -> None:
                                path = urlsplit(resp.url).path
                                if resp.url.startswith(server.url) and not path.startswith("/api/") and resp.ok:
                                    if path not in captured:
                                        body = resp.body()
                                        captured[path] = (len(body), len(gzip.compress(body)))

                            page.on("response", _on_response)

                        t0 = time.perf_counter()
                        page.goto(f"{server.url}/#/series", wait_until="load")
                        wait_settled(page)
                        cold_series_ms.append((time.perf_counter() - t0) * 1000.0)

                        if idx == 0:
                            asset_count = len(sizes)
                            decoded_bytes = sum(d for d, _ in sizes.values())
                            gzip_bytes = sum(g for _, g in sizes.values())

                        # Navigate through all 37 views (start from #/inbox so the first #/series visit changes routes)
                        visit_route(page, "#/inbox")
                        t_all_start = time.perf_counter()
                        for route in all_views:
                            visit_route(page, route)
                        warm_all_ms.append((time.perf_counter() - t_all_start) * 1000.0)

                        visit_route(page, "#/series")
                        t_set_start = time.perf_counter()
                        for route in settings_views:
                            visit_route(page, route)
                        warm_settings_ms.append((time.perf_counter() - t_set_start) * 1000.0)

                        context.close()
                finally:
                    browser.close()
        finally:
            stop()

    commit = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True).strip()  # nosec B603,B607
    return {
        "commit": commit,
        "host": f"{platform.system()} {platform.machine()} ({os.cpu_count()} CPUs)",
        "timezone": os.environ["TZ"],
        "fixture": "beta_harness.rich + seed_downloads",
        "runs": runs,
        "inventory": {
            "route_patterns": len(ROUTES),
            "total_views": len(all_views),
            "settings_views": len(settings_views),
            "settings_destinations": settings_dest_count,
        },
        "first_load_assets": {
            "count": asset_count,
            "decoded_bytes": decoded_bytes,
            "gzip_bytes": gzip_bytes,
        },
        "medians_ms": {
            "cold_series": round(statistics.median(cold_series_ms), 1),
            "warm_all_views": round(statistics.median(warm_all_ms), 1),
            "warm_settings_views": round(statistics.median(warm_settings_ms), 1),
        },
        "samples_ms": {
            "cold_series": [round(x, 1) for x in cold_series_ms],
            "warm_all_views": [round(x, 1) for x in warm_all_ms],
            "warm_settings_views": [round(x, 1) for x in warm_settings_ms],
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=5, help="number of runs for median calculation (default: 5)")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    with contextlib.redirect_stdout(sys.stderr):
        result = run_benchmark(args.runs)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()

"""Opt-in probes for the benchmark child only. No production routes or persistence."""

from __future__ import annotations

import asyncio
import json
import resource
import sqlite3
import sys
from collections import Counter
from contextvars import ContextVar
from time import perf_counter_ns

from aiohttp import web

_active: ContextVar[dict | None] = ContextVar("benchmark_request", default=None)


def _elapsed(start):
    return (perf_counter_ns() - start) / 1_000_000


def _count_sql(_statement):
    if (row := _active.get()) is not None:
        row["statements"] += 1


class _MeasuredConnection(sqlite3.Connection):
    def execute(self, *args, **kwargs):
        row = _active.get()
        if row is None:
            return super().execute(*args, **kwargs)
        start = perf_counter_ns()
        try:
            return super().execute(*args, **kwargs)
        finally:
            elapsed = _elapsed(start)
            row["execute_ms"] += elapsed
            row["slowest_execute_ms"] = max(row["slowest_execute_ms"], elapsed)


def install_sql():
    """Attach before DownStream opens its connection pool. Do not retain SQL or bound values."""
    connect = sqlite3.connect

    def measured(*args, **kwargs):
        kwargs.setdefault("factory", _MeasuredConnection)
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(_count_sql)
        return connection

    sqlite3.connect = measured


def install(app, beta, engine):
    import requests

    request = requests.Session.request
    record = engine._core.record
    to_thread = asyncio.to_thread
    json_response = web.json_response

    def encoded(*args, **kwargs):
        start = perf_counter_ns()
        result = json_response(*args, **kwargs)
        if (row := _active.get()) is not None:
            row["json_response_ms"] += _elapsed(start)
        return result

    def outbound(method, url, *args, **kwargs):
        if (row := _active.get()) is not None:
            source = (
                "sonarr"
                if url.startswith(beta.SONARR_URL + "/")
                else "radarr"
                if url.startswith(beta.RADARR_URL + "/")
                else "other"
            )
            row["upstream"][source] += 1
            if source == "sonarr":
                path = url.split("?", 1)[0].rsplit("/", 1)[-1]
                if path in {"series", "episode", "calendar", "episodefile"}:
                    row["sonarr_calls"][path] += 1
                if path == "episode" and (params := kwargs.get("params")) and "seriesId" in params:
                    row["_episode_ids"].add(int(params["seriesId"]))
        return request(method, url, *args, **kwargs)

    def operation(name, *args, **kwargs):
        if (row := _active.get()) is not None:
            row["engine"][name] += 1
        return record(name, *args, **kwargs)

    async def worker(function, /, *args, **kwargs):
        row = _active.get()
        if row is None:
            return await to_thread(function, *args, **kwargs)
        submitted = perf_counter_ns()

        def run():
            row["queue_ms"] += _elapsed(submitted)
            row["workers"] += 1
            return function(*args, **kwargs)

        return await to_thread(run)

    engine._core.record = operation
    requests.Session.request = staticmethod(outbound)
    asyncio.to_thread = worker
    web.json_response = encoded
    app.middlewares.insert(0, metrics)


@web.middleware
async def metrics(request, handler):
    if not request.path.startswith("/api/") or request.path == "/api/runs/live":
        return await handler(request)
    row = dict(
        statements=0,
        execute_ms=0.0,
        slowest_execute_ms=0.0,
        json_response_ms=0.0,
        queue_ms=0.0,
        workers=0,
        sonarr_calls=Counter(),
        _episode_ids=set(),
        upstream=Counter(),
        engine=Counter(),
    )
    token = _active.set(row)
    before = resource.getrusage(resource.RUSAGE_SELF)
    start = perf_counter_ns()
    try:
        response = await handler(request)
        duration = _elapsed(start)
        after = resource.getrusage(resource.RUSAGE_SELF)
        row.update(
            unique_episode_lists=len(row.pop("_episode_ids")),
            server_ms=duration,
            cpu_ms=((after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)) * 1000,
            peak_rss_bytes=after.ru_maxrss * (1 if sys.platform == "darwin" else 1024),
            input_blocks=after.ru_inblock - before.ru_inblock,
            output_blocks=after.ru_oublock - before.ru_oublock,
        )
        if not response.prepared:
            response.headers["X-Benchmark"] = json.dumps(row, separators=(",", ":"))
        return response
    finally:
        _active.reset(token)


def reads(dataset):
    return {
        "state": lambda data: (
            len(data["series"]) == dataset["series"] and data["services"] and not data["downloader_error"]
        ),
        "movies": lambda data: data["radarr"] and len(data["movies"]) == dataset["movies"],
        "series/1/episodes": lambda data: len(data) == 20 and data[2]["id"] == 1003,
        "cdm": lambda data: len(data["devices"]) == dataset["devices"] and not data["details_error"],
        "counts": lambda data: data["unread"] == dataset["inbox"] // 2,
        "runs": lambda data: len(data) == dataset["runs"],
        "inbox": lambda data: len(data["items"]) == dataset["inbox"],
        "stats": lambda data: len(data["weeks"]) == 8 and data["services"],
        "upgrades": lambda data: data["checked"] and data["items"][0]["episodeId"] == 1002,
        "schedule": lambda data: data["missing"] and data["nextSync"],
        "status": lambda data: all(data[name]["ok"] for name in ("sonarr", "radarr", "downloader")),
        "status?auth=1": lambda data: "DSNP" in data["authentication_methods"],
        "missing": lambda data: data["items"],
        "leftovers": lambda data: len(data["items"]) == 2,
        "ui/config": lambda data: data["config"]["quality_ladders"][1]["profile"],
    }


def collect(client, server, dataset, runs, cells):
    """Time through receipt of the whole HTTP body. Validation and JSON decoding follow the timer."""
    for index in range(runs + 1):
        for path, valid in reads(dataset).items():
            if index:
                cell = cells.setdefault("warm/api/" + path, {"budget_ms": 30, "samples": []})
            start = perf_counter_ns()
            response = client.get(server.url + "/api/" + path, max_redirects=0, timeout=10000)
            try:
                body = response.body()
                duration = _elapsed(start)
                if response.status != 200 or not valid(json.loads(body)):
                    raise ValueError(f"Incorrect fixture response for {path} (HTTP {response.status})")
                details = json.loads(response.headers["x-benchmark"])
                if index:
                    cell["samples"].append(
                        {
                            "outcome": "ok",
                            "http_ms": duration,
                            "decoded_bytes": len(body),
                            "external_calls": sum(details["upstream"].values()),
                            "engine_calls": sum(details["engine"].values()),
                            **details,
                        }
                    )
            finally:
                response.dispose()

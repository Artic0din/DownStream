"""Library availability rechecks use one schedule and one active run per library."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp import web

from downstream.web import recheck, sonarr
from downstream.web.coordinator import JobCoordinator
from downstream.web.web import check_settings, checked_config


async def test_schedule_off_exact_due_time_manual_overlap_restart_and_isolation(tmp_path):
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    coord = JobCoordinator(data_dir=tmp_path, clock=lambda: now)
    movies, tv = coord.rechecks["movies"], coord.rechecks["tv"]
    called = []
    gate = asyncio.Event()

    async def work(policy, run):
        called.append((policy.mode, policy.ttl.total_seconds()))
        await gate.wait()
        run.total = run.checked = 3

    off = recheck.Policy()
    every_two = recheck.Policy(days=2, mode="full")
    assert not await movies.start(off, work)
    assert await movies.start(every_two, work)
    assert not await movies.start(every_two, work, mode="partial")
    assert await tv.start(off, work, mode="partial")
    await asyncio.sleep(0)
    assert (await movies.status())["running"]["mode"] == "full"
    assert sorted(called) == [("full", 172800), ("partial", 86400)]
    gate.set()
    await asyncio.gather(movies.task, tv.task)
    assert (await movies.status())["last"]["checked"] == 3
    assert (await movies.status())["last"]["finished_at"] == 1780272000

    restarted = JobCoordinator(data_dir=tmp_path, clock=lambda: now).rechecks["movies"]
    now += timedelta(seconds=172799)
    assert not await restarted.start(every_two, work)
    now += timedelta(seconds=1)
    assert await restarted.start(every_two, work)
    await restarted.task
    assert len(called) == 3
    assert await restarted.start(every_two, work, mode="partial")
    await restarted.task
    assert called[-1] == ("partial", 172800)
    assert not await tv.start(off, work)


async def test_failure_backoff_recovery_and_shutdown(tmp_path):
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    runner = JobCoordinator(data_dir=tmp_path, clock=lambda: now).rechecks["tv"]
    policy = recheck.Policy(days=7)

    async def fail(policy, run):
        raise OSError("http://user:secret@host")

    assert await runner.start(policy, fail)
    await runner.task
    result = await runner.status()
    assert result["last"]["error"] and "secret" not in json.dumps(result)
    now += timedelta(seconds=3599)
    assert not await runner.start(policy, fail)

    async def recover(policy, run):
        run.total = run.checked = 1

    now += timedelta(seconds=1)
    assert await runner.start(policy, recover)
    await runner.task
    assert (await runner.status())["last"]["checked"] == 1
    assert not (await runner.status())["last"]["error"]

    async def block(policy, run):
        await asyncio.Event().wait()

    assert await runner.start(policy, block, mode="full")
    await runner.stop()
    assert runner.task.done()
    assert (await runner.status())["running"] is None
    assert (await runner.status())["last"]["checked"] == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("days", -1),
        ("days", 366),
        ("days", True),
        ("days", 1.5),
        ("days", "2"),
        ("scope", "some"),
        ("mode", "force"),
        ("services", "STAN"),
        ("services", ["../x"]),
        ("services", [1]),
        ("services", ["STAN", "STAN"]),
    ],
)
def test_reject_invalid_settings(field, value):
    with pytest.raises(web.HTTPBadRequest):
        check_settings({f"movies_recheck_{field}": value}, {})


def test_old_settings_and_older_clients():
    assert recheck.Policy.read("tv", check_settings({}, {})) == recheck.Policy()
    saved = {"tv_recheck_days": 12, "tv_recheck_services": ["STAN"], "movies_recheck_scope": "missing"}
    settings = check_settings({}, saved)
    assert recheck.Policy.read("tv", settings) == recheck.Policy(days=12, services=("STAN",))
    assert recheck.Policy.read("movies", settings) == recheck.Policy(scope="missing")


@pytest.mark.parametrize("library,id_key", [("movies", "tmdbId"), ("tv", "tvdbId")])
def test_title_scopes_deduplicate_after_selection(library, id_key):
    rows = [
        {id_key: 1, "hasFile": True, "missing": 0},
        {id_key: 2, "hasFile": False, "missing": 2},
        {id_key: 1, "monitored": True, "hasFile": True, "missing": 0},
        {id_key: 3, "monitored": True, "hasFile": False, "missing": 1},
        {id_key: 0},
        {},
        {id_key: False},
    ]
    for scope, expected in (("all", [1, 2, 3]), ("monitored", [1, 3]), ("missing", [2, 3])):
        assert [r[id_key] for r in recheck.Policy(scope=scope).titles(library, rows)] == expected


def test_partial_tv_selected_services_retry_errors_and_preserve_unselected_age():
    from downstream.web import availability

    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    services = [{"tag": tag} for tag in ("AA", "BB", "CC", "DD", "EE")]
    sigs = {s["tag"]: "sig" for s in services}
    old = (now - timedelta(days=2)).isoformat()
    fresh = (now - timedelta(days=1)).isoformat()
    rows = [
        {"service": tag, "status": state, "probed_at": stamp}
        for tag, state, stamp in [
            ("AA", "found", fresh),
            ("BB", "not_found", old),
            ("CC", "error", fresh),
            ("DD", "found", old),
        ]
    ]
    entry = {"services": rows, "checked": fresh, "service_signatures": sigs}
    selected = ["AA", "BB", "CC", "EE"]

    def plan(cached, *, full=False):
        return availability.plan_availability_refresh(
            services,
            sigs,
            cached,
            now=now,
            service_ttl=timedelta(days=2),
            only_services=selected,
            partial=not full,
            force_refresh=full,
        )

    assert [s["tag"] for s in plan(entry).to_probe] == ["BB", "CC", "EE"]
    assert [s["tag"] for s in plan(entry, full=True).to_probe] == selected
    stale = {**rows[0], "seasons": {"1": {"quality_stale": True, "quality": {"height": 1080}}}}
    retry = plan({**entry, "services": [stale]})
    assert retry.cached_rows_for_delta["AA"] == [stale]
    assert not retry.force_tracks_by_service["AA"]
    merged = availability.merge_availability_cache_entry(
        entry,
        probed_rows=[{"service": "AA", "status": "error"}, {"service": "BB", "status": "found"}],
        current_tags=list(sigs),
        service_signatures=sigs,
        full_probe_signature="all",
        probe_started=1,
        checked=now.isoformat(),
    )
    assert [s["tag"] for s in plan(merged).to_probe] == ["AA", "CC", "EE"]
    assert next(row for row in merged["services"] if row["service"] == "DD") == rows[-1]


async def test_authenticated_tv_rechecks_include_extra_libraries_and_reuse_cache(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    from downstream.web import sonarr
    from tests.web.test_availability import _reload_web, _seed_fbi_fake_engine

    default = tmp_path / "default"
    default.mkdir()
    ui = _reload_web(default, monkeypatch)
    engine = _seed_fbi_fake_engine(tmp_path)
    show = {"id": 1, "tvdbId": 349422, "title": "FBI", "year": 2018, "monitored": True}
    extra = {**show, "id": 2, "tvdbId": 202, "title": "Other Show"}
    sonarr_client = sonarr.FakeSonarr(series={"": [show], "extra": [show, extra]})
    coord = JobCoordinator(data_dir=tmp_path, sonarr=sonarr_client, engine=engine)
    settings = {
        "sonarr_url": "http://main",
        "sonarr_api_key": "first",
        "sonarrs": [{"name": "extra", "url": "http://extra", "api_key": "second"}],
        "tv_recheck_services": ["STAN"],
        "country": "AU",
        "cookies_dir": str(tmp_path / "cookies"),
    }
    ui.write_config(
        {
            **ui.read_config(coord),
            "auth": {"password": ui.hash_password("available"), "secret": "x" * 32},
            "settings": settings,
        },
        coord,
    )
    before = (tmp_path / "config.yaml").read_bytes()
    app = ui.build_app(coordinator=coord, register_loops=False)
    path = "/api/availability/rechecks"
    headers = {"X-DownStream": "1"}
    action = {"library": "tv", "mode": "full"}
    async with TestClient(TestServer(app)) as client:
        assert (await client.get(path)).status == 401
        assert (await client.post(path, headers=headers, json=action)).status == 401
        assert (await client.post("/api/login", headers=headers, json={"password": "available"})).status == 200
        assert (await client.post(path, json=action)).status == 403
        for bad in ({"library": "books"}, {"mode": "delete"}, {"scope": "all"}):
            assert (await client.post(path, headers=headers, json={**action, **bad})).status == 400
        assert (await client.post(path, headers=headers, json={**action, "library": "movies"})).status == 409
        status = await (await client.get(path + "?services=1")).json()
        assert "STAN" in status["tv"]["services"] and not status["movies"]["connected"]
        for mode, checked, skipped in [("full", 2, 0), ("partial", 0, 2), ("full", 2, 0)]:
            response = await client.post(path, headers=headers, json={**action, "mode": mode})
            assert response.status == 202
            assert (await response.json())["running"]["mode"] == mode
            await coord.rechecks["tv"].task
            last = (await (await client.get(path)).json())["tv"]["last"]
            assert (last["total"], last["checked"], last["skipped"], last["failed"]) == (2, checked, skipped, 0), last

    cache = ui._read_availability_entries(coord)
    assert set(cache) == {"202", "349422"}
    assert [(row["service"], row["status"]) for row in cache["349422"]["services"]] == [("STAN", "found")]
    assert not (tmp_path / "availability_cache.json").exists()
    assert ui._read_availability_entries(default / "availability_cache.json") == {}
    assert not (default / "availability_cache.json").exists()
    assert (tmp_path / "config.yaml").read_bytes() == before


async def test_partial_outage_keeps_the_configured_full_recheck_interval(tmp_path):
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    runner = JobCoordinator(data_dir=tmp_path, clock=lambda: now).rechecks["tv"]
    weekly = recheck.Policy(days=7, mode="full")

    async def incomplete(policy, run):
        run.total = run.checked = 2
        run.error = "Another Sonarr is offline"

    assert await runner.start(weekly, incomplete)
    await runner.task
    now += timedelta(seconds=604799)
    assert not await runner.start(weekly, incomplete)
    now += timedelta(seconds=1)
    assert await runner.start(weekly, incomplete)
    await runner.task


def test_movie_worker_service_is_allowed_but_unknown_service_is_rejected():
    route = {"REMOTE": {"backend": "one"}}
    previous = {"settings": {}, "auth": {}, "notifications": {}, "hidden_series": [], "service_defaults": route}
    payload = {
        "settings": {"movies_recheck_services": ["REMOTE"]},
        "service_defaults": {"REMOTE": {"backend": "one", "options": {}, "service_options": {}}},
    }
    saved = checked_config(payload, previous, {})
    assert saved["settings"]["movies_recheck_services"] == ["REMOTE"]
    assert saved["service_defaults"] == route
    for stale in ({"worker": "removed"}, {"backend": "one", "ladder": "removed"}):
        defaults = {"REMOTE": stale}
        with pytest.raises(web.HTTPBadRequest):
            checked_config({**payload, "service_defaults": defaults}, {**previous, "service_defaults": defaults}, {})
    for library in ("tv", "movies"):
        with pytest.raises(web.HTTPBadRequest, match="Bad Request"):
            checked_config({"settings": {library + "_recheck_services": ["UNKNOWN"]}}, previous, {})


async def test_diffs_batch_only_probed_results_and_continue_past_a_failed_title():
    run = recheck.Run("partial", 1)
    batches = []

    async def probe(title):
        key = title["tmdbId"]
        if key == 1:
            return None
        if key == 2:
            raise RuntimeError("broken")
        return {"movie": key}, key != 3

    await run.check([{"tmdbId": k} for k in range(1, 54)], "tmdbId", probe, batches.append)
    assert [len(batch) for batch in batches] == [25, 25, 1]
    assert batches[0]["3"] == {"movie": 3}
    assert (run.total, run.checked, run.skipped, run.failed) == (53, 50, 1, 2)


async def test_saved_schedule_starts_in_coordinator_and_stops_with_app(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer
    from tests.web.test_availability import _reload_web, _seed_fbi_fake_engine

    default = tmp_path / "default"
    default.mkdir()
    ui = _reload_web(default, monkeypatch)
    coord = JobCoordinator(data_dir=tmp_path, engine=_seed_fbi_fake_engine(tmp_path))
    policy = recheck.Policy(days=3, mode="full", scope="missing", services=("STAN",))
    settings = {
        "sonarr_url": "http://main",
        "sonarr_api_key": "first",
        "radarr_url": "http://movies",
        "radarr_api_key": "second",
        **policy.settings("tv"),
    }
    ui.write_config({**ui.read_config(coord), "settings": settings}, coord)
    started = asyncio.Event()
    observed = []

    async def scheduled(owner, library, saved, run):
        observed.append((owner, library, saved))
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(ui, "_run_recheck", scheduled)
    coord.loops.register("watch_rechecks", lambda: ui.watch_rechecks(coord))
    async with TestClient(TestServer(ui.build_app(coordinator=coord, register_loops=False))):
        await asyncio.wait_for(started.wait(), 3)
        assert observed == [(coord, "tv", policy)]
        assert coord.rechecks["movies"].task is None
        assert not await ui._start_recheck(coord, "tv", coord.settings(), mode="partial")
    assert coord.rechecks["tv"].task.cancelled()
    assert not (tmp_path / "tv_recheck.json").exists()


async def test_managed_refresh_does_not_block_schedules_and_queues_one_wakeup(tmp_path, monkeypatch, capsys):
    from tests.web.test_availability import _reload_web

    ui = _reload_web(tmp_path, monkeypatch)
    coord = JobCoordinator(data_dir=tmp_path)
    started, release, retried, stopped = (asyncio.Event() for _ in range(4))
    scheduled = asyncio.Queue()
    scans = 0

    async def refresh(owner):
        nonlocal scans
        scans += 1
        if scans == 1:
            started.set()
            await release.wait()
            raise KeyError("private title")
        retried.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def schedule(owner, library, settings):
        scheduled.put_nowait(library)
        if library == "movies":
            raise KeyError("private movie")

    monkeypatch.setattr(ui, "_refresh_managed", refresh)
    monkeypatch.setattr(ui, "_library_connected", lambda *args: True)
    monkeypatch.setattr(ui, "_start_recheck", schedule)
    coord.managed_refresh.set()
    watcher = asyncio.create_task(ui.watch_rechecks(coord))
    try:
        await asyncio.wait_for(started.wait(), 3)
        coord.managed_refresh.set()
        coord.managed_refresh.set()
        for tick in range(2):
            if tick:
                loop = asyncio.get_running_loop()
                clock = loop.time
                monkeypatch.setattr(loop, "time", lambda: clock() + 61)
            assert [await asyncio.wait_for(scheduled.get(), 3) for _ in range(2)] == ["movies", "tv"]
        assert scans == 1
        release.set()
        await asyncio.wait_for(retried.wait(), 3)
        assert scans == 2
        output = capsys.readouterr().out
        assert "Could not refresh managed series: KeyError" in output
        assert output.count("Could not schedule movies rechecks: KeyError") == 2
        assert "private" not in output
    finally:
        watcher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watcher
    assert stopped.is_set()


@pytest.mark.parametrize("error", sonarr.SONARR_ERRORS)
async def test_due_discovery_sonarr_failure_returns_control_to_sync(tmp_path, monkeypatch, capsys, error):
    from aiohttp.test_utils import TestClient, TestServer
    from tests.web.test_availability import _reload_web, _seed_fbi_fake_engine

    ui = _reload_web(tmp_path, monkeypatch)
    coord = JobCoordinator(data_dir=tmp_path, engine=_seed_fbi_fake_engine(tmp_path))

    async def fail(*args):
        raise error("private response")

    monkeypatch.setattr(ui, "_discover_due", fail)
    async with TestClient(TestServer(ui.build_app(coordinator=coord, register_loops=False))):
        await asyncio.to_thread(coord.discover_due, {"tvdbId": 1}, {"managed": True})
        output = capsys.readouterr().out
        assert f"Could not refresh due series: {error.__name__}" in output and "private response" not in output
    assert coord.discover_due is None


async def test_aborted_batch_retries_after_one_hour_even_when_titles_were_found(tmp_path):
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    runner = JobCoordinator(data_dir=tmp_path, clock=lambda: now).rechecks["movies"]
    weekly = recheck.Policy(days=7)

    async def interrupted(policy, run):
        run.total = 30
        run.checked = 25
        raise OSError("Could not save results")

    assert await runner.start(weekly, interrupted)
    await runner.task
    restarted = JobCoordinator(data_dir=tmp_path, clock=lambda: now).rechecks["movies"]
    now += timedelta(seconds=3599)
    assert not await restarted.start(weekly, interrupted)
    now += timedelta(seconds=1)
    assert await restarted.start(weekly, interrupted)
    await restarted.task

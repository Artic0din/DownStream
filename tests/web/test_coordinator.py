"""Interface-level tests for ConfigStore, JobCoordinator, LoopSupervisor, event-loop offloading, and lazy web.app."""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from downstream.downloader.core.engine import FakeEngine
from downstream.web import jobs
from downstream.web.config_store import ConfigStore
from downstream.web.coordinator import JobCoordinator, LoopSupervisor, SlotCancelledError


def _reload_web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    import downstream.web.sync
    import downstream.web.web

    importlib.reload(downstream.web.sync)
    return importlib.reload(downstream.web.web)


# ---- ConfigStore tests (Audit Must-fix #7) ----


def test_config_store_immutable_snapshots_never_tear_under_concurrent_writes(tmp_path: Path):
    cfg_path = tmp_path / "config.yaml"
    store = ConfigStore(cfg_path, data_dir=tmp_path)
    store.write({"settings": {"country": "AU"}, "generation": 0, "marker": "v0"})

    stop = threading.Event()
    errors: list[str] = []

    def writer() -> None:
        for gen in range(1, 60):
            store.write({"settings": {"country": "AU"}, "generation": gen, "marker": f"v{gen}"})
            # Ensure mtime/size changes across fast iterations on coarse filesystems.
            os.utime(cfg_path, ns=(time.time_ns() + gen * 10_000, time.time_ns() + gen * 10_000))
        stop.set()

    def reader() -> None:
        while not stop.is_set():
            snap = store.snapshot()
            raw = snap.raw
            if not raw:
                continue
            gen = raw.get("generation")
            marker = raw.get("marker")
            if marker != f"v{gen}":
                errors.append(f"torn snapshot: generation={gen!r}, marker={marker!r}")
            with pytest.raises(TypeError):
                raw["injected"] = True  # type: ignore[index]

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        f_writer = pool.submit(writer)
        f_readers = [pool.submit(reader) for _ in range(4)]
        f_writer.result(timeout=15)
        for fut in f_readers:
            fut.result(timeout=15)

    assert not errors
    final = store.read_copy()
    assert final["generation"] == 59
    assert final["marker"] == "v59"


def test_config_store_external_reload_fires_once_and_ignores_own_writes(tmp_path: Path):
    cfg_path = tmp_path / "config.yaml"
    reloads: list[dict] = []
    store = ConfigStore(cfg_path, data_dir=tmp_path, on_external_reload=reloads.append)

    store.write({"settings": {"country": "AU"}})
    assert store.read_copy()["settings"]["country"] == "AU"
    assert reloads == []  # own write invalidated cache; first read after write is not an external edit

    # Hand-edit on disk with a bumped timestamp.
    cfg_path.write_text("settings:\n  country: GB\n", encoding="utf8")
    os.utime(cfg_path, ns=(time.time_ns() + 10**9,) * 2)

    barrier = threading.Barrier(4)

    def read_concurrently() -> str:
        barrier.wait(timeout=5)
        return store.read_copy()["settings"]["country"]

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = [fut.result(timeout=10) for fut in [pool.submit(read_concurrently) for _ in range(4)]]

    assert results == ["GB", "GB", "GB", "GB"]
    assert len(reloads) == 1
    assert reloads[0]["settings"]["country"] == "GB"


def test_sync_and_web_share_one_config_store_without_legacy_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web = _reload_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync

    assert web.CONFIG_STORE is sync.CONFIG_STORE
    assert web.COORDINATOR is sync.COORDINATOR
    assert web.CONFIG_LOCK is web.CONFIG_STORE.lock
    assert not hasattr(sync, "_READ")
    assert not hasattr(web, "config_read")


# ---- Isolated JobCoordinator tests ----


def test_isolated_job_coordinators_do_not_share_state(tmp_path: Path):
    clock_a = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    coord_a = JobCoordinator(
        data_dir=tmp_path / "a",
        engine=FakeEngine(services=[{"tag": "ATVP"}]),
        clock=lambda: clock_a,
        timezone_provider=lambda: ZoneInfo("Australia/Melbourne"),
        capacity_limit=2,
    )
    coord_b = JobCoordinator(
        data_dir=tmp_path / "b",
        engine=FakeEngine(services=[{"tag": "NF"}]),
        capacity_limit=2,
    )

    assert coord_a.now() == clock_a
    assert coord_a.local_timezone() == ZoneInfo("Australia/Melbourne")
    assert coord_a.reserve_start("batch-1") is True
    assert coord_a.reserve_start("batch-2") is True
    assert coord_a.reserve_start("batch-3") is False  # capacity limit reached on coord_a only
    assert coord_b.reserve_start("batch-1") is True  # coord_b is completely isolated

    req = jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 42),), {"kind": "manual"}, None)
    admitted = coord_b.admit_download(req, "20260601-100000-abcdef")
    assert isinstance(admitted, jobs.Added)
    assert coord_b.durable_work_pending(admitted.job_id, 42) is True
    assert coord_a.durable_work_pending(admitted.job_id, 42) is False

    coord_b.pause_job(admitted.job_id, True)
    assert coord_b.is_paused(admitted.job_id) is True
    assert coord_a.is_paused(admitted.job_id) is False

    snap_a = coord_a.queue_snapshot()
    snap_b = coord_b.queue_snapshot()
    assert snap_a.reserved_batches == frozenset({"batch-1", "batch-2"})
    assert snap_b.paused_batches == frozenset({admitted.job_id})


def test_coordinator_download_slot_fairness_and_cancellation(tmp_path: Path):
    coord = JobCoordinator(data_dir=tmp_path, engine=FakeEngine())
    coord.config_store.write({"settings": {"downloads_at_once": 1}})

    first_in = threading.Event()
    release_first = threading.Event()
    order: list[str] = []

    def holder() -> None:
        with coord.download_slot("main", job="job-1", batch="job-1", limit_provider=lambda: 1):
            order.append("job-1")
            first_in.set()
            assert release_first.wait(5)

    def cancelled_waiter() -> str:
        try:
            with coord.download_slot(
                "main",
                job="job-2",
                batch="job-2",
                run_id="run-cancel",
                limit_provider=lambda: 1,
            ):
                order.append("job-2")
                return "ran"
        except SlotCancelledError:
            return "cancelled"

    def retry_waiter() -> None:
        with coord.download_slot(
            "main",
            job="job-retry",
            batch="job-retry",
            kind="retry",
            limit_provider=lambda: 1,
        ):
            order.append("job-retry")

    t1 = threading.Thread(target=holder, daemon=True)
    t1.start()
    assert first_in.wait(5)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_cancel = pool.submit(cancelled_waiter)
        f_retry = pool.submit(retry_waiter)
        # Wait briefly until waiters enter the slot queue, then cancel run-cancel and release job-1.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with coord.slots:
                if len(coord.slot_line.get("main", [])) >= 2:
                    break
            time.sleep(0.01)
        coord.stop_waiting_runs(["run-cancel"])
        assert f_cancel.result(timeout=5) == "cancelled"
        release_first.set()
        f_retry.result(timeout=5)
    t1.join(5)

    assert order == ["job-1", "job-retry"]


def test_coordinator_reconcile_startup_restores_pause_state(tmp_path: Path):
    coord = JobCoordinator(data_dir=tmp_path, engine=FakeEngine())
    store = coord.job_store()
    req = jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 7),), {"kind": "manual"}, None)
    admitted = store.admit(req, job_id="20260601-120000-111111")
    assert isinstance(admitted, jobs.Added)
    store.set_job_paused(admitted.job_id, True)

    fresh = JobCoordinator(data_dir=tmp_path, engine=FakeEngine())
    records = fresh.reconcile_startup(lambda _job, _child: jobs.AttemptObservation("missing"))
    assert len(records) == 1
    assert fresh.is_paused(admitted.job_id) is True
    assert admitted.job_id in fresh.queue_snapshot().paused_batches


# ---- LoopSupervisor tests ----


def test_loop_supervisor_isolates_concurrent_runs_and_cleans_up():
    supervisor = LoopSupervisor()
    started: list[str] = []
    cancelled: list[str] = []

    async def sample_loop(label: str) -> None:
        started.append(label)
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(label)
            raise

    supervisor.register("alpha", lambda: sample_loop("alpha"))
    supervisor.register("beta", lambda: sample_loop("beta"))
    assert supervisor.names() == ("alpha", "beta")

    async def exercise() -> None:
        run1 = supervisor.start_run()
        run2 = supervisor.start_run()
        await asyncio.sleep(0)
        assert run1.is_running("alpha")
        assert run2.is_running("beta")
        assert supervisor.active_count() == 4
        assert run1.tasks["alpha"].get_name() == "downstream-loop:alpha"

        await run1.stop()
        assert not run1.is_running("alpha")
        assert run2.is_running("alpha")
        assert supervisor.active_count() == 2

        await run2.stop()
        assert supervisor.active_count() == 0

    asyncio.run(exercise())
    assert len(started) == 4
    assert len(cancelled) == 4


def test_web_coordinator_registers_all_background_loops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web = _reload_web(tmp_path, monkeypatch)
    expected = {
        "watch_releases",
        "run_automatic_syncs",
        "watch_health",
        "watch_alerts",
        "watch_remote_logins",
        "watch_prechecks",
        "watch_upgrades",
        "watch_upgrade_checks",
        "watch_service_lists",
        "watch_service_checks",
        "watch_rechecks",
        "watch_updates",
        "watch_backups",
        "watch_queue",
        "watch_deferred_retries",
        "watch_sonarr_events",
    }
    assert set(web.COORDINATOR.loops.names()) == expected


# ---- Event-loop stall tests (Audit Must-fix #6) ----


def test_scrypt_and_config_writes_run_off_the_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SETUP_TOKEN", "setup-code-123")
    web = _reload_web(tmp_path, monkeypatch)
    fake = FakeEngine(services=[{"tag": "ATVP"}])
    web.sonarr_sync.set_engine(fake)

    async def no_reauth(_request, _password):
        return None

    monkeypatch.setattr(web, "reauth", no_reauth)
    monkeypatch.setattr(web, "sonarr_status", lambda url, key: "5.0")
    monkeypatch.setattr(web, "backup_data", lambda text, passphrase: {"settings": {}, "series": {}})
    monkeypatch.setattr(web, "send_offsite", lambda name, text: {"ok": True, "name": name})
    monkeypatch.setattr(web, "known_services", lambda: {})
    monkeypatch.setattr(web.sonarr_sync.PUSH, "unsubscribe_all", lambda: None)

    real_hash = web.hash_password
    real_write = web.write_config
    hash_threads: list[int] = []
    write_threads: list[tuple[int, bool]] = []

    def tracked_hash(password: str, salt: str | None = None) -> str:
        hash_threads.append(threading.get_ident())
        return real_hash(password, salt)

    def tracked_write(config: dict) -> None:
        write_threads.append((threading.get_ident(), web.CONFIG_LOCK.locked()))
        real_write(config)

    monkeypatch.setattr(web, "hash_password", tracked_hash)
    monkeypatch.setattr(web, "write_config", tracked_write)

    def make_req(body: dict, *, action: str = ""):
        async def _json():
            return body

        return SimpleNamespace(
            json=_json,
            match_info={"action": action},
            secure=False,
            headers={},
            cookies={},
            app={"_explicit_engine": fake, "_coordinator": web.COORDINATOR},
        )

    async def run_all() -> int:
        loop_tid = threading.get_ident()

        # 1. setup (scrypt + write_config)
        resp = await web.setup(
            make_req(
                {
                    "setup_code": "setup-code-123",
                    "password": "password1",
                    "sonarr_url": "http://sonarr.test",
                    "sonarr_api_key": "abc",
                    "sonarr_downloads": "/downloads",
                }
            )
        )
        assert resp.status == 200

        # 2. save_config
        public = web.public_config(web.read_config())
        resp = await web.save_config(
            make_req(
                {
                    **public,
                    "changed": ["settings"],
                    "base": public["versions"],
                    "settings": {**public["settings"], "country": "GB"},
                }
            )
        )
        assert resp.status == 200

        # 3. hide_series
        resp = await web.hide_series(make_req({"tvdbId": 42, "hidden": True}))
        assert resp.status == 200

        # 4. restore
        resp = await web.restore(make_req({"password": "password1", "text": "settings: {}"}))
        assert resp.status == 200

        # 5. backup_offsite
        resp = await web.backup_offsite(make_req({"password": "password1", "settings": {}}))
        assert resp.status == 200

        # 6. api_key_action
        resp = await web.api_key_action(make_req({"password": "password1"}, action="new"))
        assert resp.status == 200

        # 7. set_language
        resp = await web.set_language(make_req({"language": "en"}))
        assert resp.status == 200

        # 8. change_password (scrypt + write_config)
        resp = await web.change_password(make_req({"current": "password1", "new": "password2"}))
        assert resp.status == 200

        # 9. logout_others
        resp = await web.logout_others(make_req({}))
        assert resp.status == 200

        # 10. setup_restore on fresh unconfigured install (scrypt + write_config)
        real_write({"auth": {}, "settings": {}})
        resp = await web.setup_restore(
            make_req({"setup_code": "setup-code-123", "password": "password3", "text": "settings: {}"})
        )
        assert resp.status == 200

        return loop_tid

    loop_tid = asyncio.run(run_all())

    assert len(hash_threads) == 3  # setup, change_password, setup_restore
    assert all(tid != loop_tid for tid in hash_threads), "hash_password ran on the aiohttp event loop!"
    assert len(write_threads) == 10
    assert all(tid != loop_tid for tid, _ in write_threads), "write_config ran on the aiohttp event loop!"
    assert all(locked for _, locked in write_threads), "write_config ran without CONFIG_LOCK held!"


# ---- Dead code deletion & lazy web.app tests (Should-fix #12 & Nice-to-have #15) ----


def test_dead_compress_removed_and_web_app_is_lazy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web = _reload_web(tmp_path, monkeypatch)

    assert not hasattr(web, "COMPRESSED")
    assert not hasattr(web, "compress")
    assert "app" not in web.__dict__
    assert web._DEFAULT_APP is None

    # Accessing web.app lazily constructs and caches the default Application.
    first = web.app
    second = web.app
    assert first is second
    assert first["_coordinator"] is web.COORDINATOR


def test_build_app_accepts_isolated_coordinator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web = _reload_web(tmp_path, monkeypatch)
    fake = FakeEngine(services=[{"tag": "ATVP"}])
    isolated = JobCoordinator(data_dir=tmp_path / "isolated", engine=fake)

    app = web.build_app(coordinator=isolated)
    assert app["_coordinator"] is isolated
    assert app["_explicit_engine"] is fake
    assert app["engine"] is fake
    assert all(sub["engine"] is fake for sub in app._subapps if "engine" in sub)
    assert web.COORDINATOR is not isolated
    assert "watch_queue" in isolated.loops.names()
    assert "watch_deferred_retries" in isolated.loops.names()


def test_config_store_hand_edit_immediately_after_write_triggers_reload_and_freezes_nested(tmp_path: Path):
    cfg_path = tmp_path / "config.yaml"
    reloaded: list[str] = []
    store = ConfigStore(
        cfg_path,
        data_dir=tmp_path,
        on_external_reload=lambda cfg: reloaded.append(cfg["settings"]["country"]),
    )

    store.write({"settings": {"country": "AU", "sonarrs": [{"name": "4K"}]}})
    # Verify nested dict & list values in read_raw() are deeply frozen.
    raw = store.read_raw()
    with pytest.raises(TypeError):
        raw["settings"]["country"] = "XX"  # type: ignore[index]
    assert isinstance(raw["settings"]["sonarrs"], tuple)
    with pytest.raises(TypeError):
        raw["settings"]["sonarrs"][0]["name"] = "hacked"  # type: ignore[index]

    # Hand-edit immediately after write (no extra read before settings_snapshot).
    store.write({"settings": {"country": "AU", "downloads_at_once": 1}})
    cfg_path.write_text(
        "settings:\n  country: NZ\n  timezone: Pacific/Auckland\n  downloads_at_once: 3\n", encoding="utf8"
    )
    os.utime(cfg_path, ns=(time.time_ns() + 2 * 10**9,) * 2)

    # settings_snapshot() refreshes directly without requiring an intervening read_copy().
    snap_settings = store.settings_snapshot()
    assert snap_settings.values["country"] == "NZ"
    assert snap_settings.values["downloads_at_once"] == 3
    assert str(snap_settings.timezone) == "Pacific/Auckland"
    assert store.read_copy()["settings"]["country"] == "NZ"
    assert reloaded == ["NZ"]


def test_config_store_stale_reader_cannot_overwrite_newer_snapshot_or_callbacks(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "config.yaml"
    applied: list[str] = []
    store = ConfigStore(
        cfg_path,
        data_dir=tmp_path,
        on_external_reload=lambda cfg: applied.append(cfg["settings"]["country"]),
        on_write=lambda cfg: applied.append(cfg["settings"]["country"]),
    )
    store.write({"settings": {"country": "AU"}})
    applied.clear()

    # Write US to disk, pause reader 1 mid-parse, then overwrite disk with NZ and read NZ first.
    cfg_path.write_text("settings:\n  country: US\n", encoding="utf8")
    os.utime(cfg_path, ns=(time.time_ns() + 10**9,) * 2)

    entered_us = threading.Event()
    release_us = threading.Event()
    real_yaml_load = __import__("yaml").load

    def gated_load(text, *args, **kwargs):
        if "country: US" in text and not entered_us.is_set():
            entered_us.set()
            assert release_us.wait(5)
        return real_yaml_load(text, *args, **kwargs)

    import downstream.web.config_store as cs_mod

    monkeypatch.setattr(cs_mod.yaml, "load", gated_load)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        slow_reader = pool.submit(store.snapshot)
        assert entered_us.wait(5)
        cfg_path.write_text("settings:\n  country: NZ\n", encoding="utf8")
        os.utime(cfg_path, ns=(time.time_ns() + 2 * 10**9,) * 2)
        fast_snap = store.snapshot()
        assert fast_snap.raw["settings"]["country"] == "NZ"
        release_us.set()
        slow_snap = slow_reader.result(timeout=5)

    assert slow_snap.raw["settings"]["country"] == "NZ"
    assert store.snapshot().raw["settings"]["country"] == "NZ"
    assert applied[-1] == "NZ"
    assert "US" not in applied


def test_lazy_web_app_concurrent_first_access_builds_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web = _reload_web(tmp_path, monkeypatch)
    real_build = web.build_app
    calls = 0
    calls_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def slow_build(**options):
        nonlocal calls
        with calls_lock:
            calls += 1
        entered.set()
        release.wait(0.2)
        return real_build(**options)

    monkeypatch.setattr(web, "build_app", slow_build)
    barrier = threading.Barrier(4)

    def fetch_app():
        barrier.wait(timeout=5)
        return web.app

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(fetch_app) for _ in range(4)]
        assert entered.wait(5)
        release.set()
        apps = [fut.result(timeout=10) for fut in futs]

    assert calls == 1
    assert all(a is apps[0] for a in apps)


def test_build_app_isolated_coordinators_restore_distinct_stores_and_independent_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from aiohttp.test_utils import TestClient, TestServer

    from downstream.downloader.core.engine import get_default_engine, set_default_engine

    prev_default_engine = get_default_engine()
    web = _reload_web(tmp_path, monkeypatch)
    coord_a = JobCoordinator(data_dir=tmp_path / "a", engine=FakeEngine(services=[{"tag": "ATVP"}]))
    coord_b = JobCoordinator(data_dir=tmp_path / "b", engine=FakeEngine(services=[{"tag": "NF"}]))

    req_a = jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 101),), {"kind": "manual"}, None)
    admitted_a = coord_a.job_store().admit(req_a, job_id="20260601-100000-aaaaaa")
    assert isinstance(admitted_a, jobs.Added)
    coord_a.job_store().set_job_paused(admitted_a.job_id, True)
    coord_a.waiting["waiting-101"] = {"id": "waiting-101", "batch": admitted_a.job_id, "outcome": "running"}

    req_b = jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 202),), {"kind": "manual"}, None)
    admitted_b = coord_b.job_store().admit(req_b, job_id="20260601-100000-bbbbbb")
    assert isinstance(admitted_b, jobs.Added)

    launched: list[tuple[JobCoordinator | None, str | None, list[int] | None]] = []

    def fake_run_sync(ids=None, **kw):
        launched.append((kw.get("coordinator"), kw.get("batch"), ids))
        return None

    monkeypatch.setattr(web, "run_sync", fake_run_sync)

    # Register a single lightweight test loop on each coordinator to verify independent server teardown.
    async def idle_loop() -> None:
        await asyncio.sleep(60)

    coord_a.loops.register("test_loop", idle_loop)
    coord_b.loops.register("test_loop", idle_loop)

    app_a = web.build_app(coordinator=coord_a, register_loops=False)
    app_b = web.build_app(coordinator=coord_b, register_loops=False)

    async def exercise() -> None:
        server_a = TestServer(app_a)
        server_b = TestServer(app_b)
        await server_a.start_server()
        await server_b.start_server()
        try:
            assert (coord_a, admitted_a.job_id, [101]) in launched
            assert (coord_b, admitted_b.job_id, [202]) in launched
            assert admitted_a.job_id in coord_a.paused_jobs
            assert admitted_a.job_id not in coord_b.paused_jobs
            assert admitted_a.job_id not in web.COORDINATOR.paused_jobs
            assert not web.sonarr_sync.running_jobs
            assert coord_a.loops.active_count() == 1
            assert coord_b.loops.active_count() == 1

            # Verify /api/counts uses each app's coordinator waiting queue.
            counts_a = await web.counts(SimpleNamespace(app=app_a))
            counts_b = await web.counts(SimpleNamespace(app=app_b))
            assert __import__("json").loads(counts_a.text)["queued"] == 1
            assert __import__("json").loads(counts_b.text)["queued"] == 0

            # Closing server_a stops only coord_a's loop; server_b stays alive and process defaults stay untouched.
            await server_a.close()
            assert coord_a.loops.active_count() == 0
            assert coord_b.loops.active_count() == 1
            assert get_default_engine() is prev_default_engine

            async with TestClient(server_b) as client_b:
                resp = await client_b.get("/health")
                assert resp.status == 200
        finally:
            await server_a.close()
            await server_b.close()
            assert get_default_engine() is prev_default_engine
            set_default_engine(prev_default_engine)
        assert coord_b.loops.active_count() == 0

    asyncio.run(exercise())


def test_logout_others_runs_push_cleanup_in_same_worker_under_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web = _reload_web(tmp_path, monkeypatch)
    web.write_config({"auth": {"password": web.hash_password("password1"), "secret": "s1"}, "settings": {}})

    write_started = threading.Event()
    allow_finish = threading.Event()
    unsubscribed = threading.Event()
    real_write = web.write_config

    def slow_write(config: dict) -> None:
        write_started.set()
        assert allow_finish.wait(5)
        real_write(config)

    monkeypatch.setattr(web, "write_config", slow_write)
    monkeypatch.setattr(web.sonarr_sync.PUSH, "unsubscribe_all", unsubscribed.set)

    req = SimpleNamespace(secure=False, headers={}, cookies={}, app={"_coordinator": web.COORDINATOR})

    async def exercise() -> None:
        task = asyncio.create_task(web.logout_others(req))
        await asyncio.to_thread(write_started.wait, 5)
        task.cancel()
        allow_finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())
    assert unsubscribed.wait(5), "PUSH.unsubscribe_all was skipped after cancellation!"


def test_config_store_write_race_with_external_editor_does_not_mask_editor_stamp(tmp_path: Path):
    from downstream.web.files import write_atomic

    cfg_path = tmp_path / "config.yaml"
    reloaded: list[str] = []
    store = ConfigStore(
        cfg_path,
        data_dir=tmp_path,
        on_external_reload=lambda cfg: reloaded.append(cfg["settings"]["country"]),
    )

    def racing_writer(path: Path, content: str, mode: int) -> None:
        write_atomic(path, content, mode)
        # Simulate external editor replacing the file between atomic replace and post-write stat().
        path.write_text("settings:\n  country: NZ\n", encoding="utf8")
        os.utime(path, ns=(time.time_ns() + 3 * 10**9,) * 2)

    store.write({"settings": {"country": "AU"}}, writer=racing_writer)
    assert store.read_copy()["settings"]["country"] == "NZ"
    assert store.settings_snapshot().values["country"] == "NZ"
    assert reloaded == ["NZ"]


def test_service_list_handles_frozen_nested_numbering_mappings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web = _reload_web(tmp_path, monkeypatch)
    show = {
        "service": "ATVP",
        "title": "https://tv.apple.com/show/example",
        "season_pages": {"2": {"service": "NF", "title": "s2"}},
        "season_map": {"2": 1},
        "episode_map": {"S01E01": "S01E02"},
    }
    web.write_config({"settings": {}, "auth": {}, "series": {7: show}})
    hit = {
        "service": "ATVP",
        "title": "https://tv.apple.com/show/example",
        "numbering": web.listing_numbering(show),
        "titles": [],
        "available": {},
    }
    web.SERVICE_LISTS.write_text(__import__("json").dumps({"7": hit}), encoding="utf8")

    req = SimpleNamespace(match_info={"tvdb": "7"}, app={"_coordinator": web.COORDINATOR})
    resp = asyncio.run(web.service_list(req))
    assert resp.status == 200
    assert __import__("json").loads(resp.text)["service"] == "ATVP"


def test_isolated_unqueue_custom_loop_registration_and_out_of_order_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web = _reload_web(tmp_path, monkeypatch)
    isolated = JobCoordinator(data_dir=tmp_path / "iso", engine=FakeEngine())

    # Custom loop registered beforehand must preserve custom loop and register isolated watch_queue (not process-wide watchers).
    async def custom_loop() -> None:
        await asyncio.sleep(60)

    isolated.loops.register("custom_loop", custom_loop)
    app = web.build_app(coordinator=isolated)
    assert "custom_loop" in isolated.loops.names()
    assert "watch_queue" in isolated.loops.names()
    assert "watch_releases" not in isolated.loops.names()

    # /api/counts sums per-batch running download counts in slot_active (not just number of batches).
    isolated.slot_active["20260601-100000-123456"] = 2
    counts_resp = asyncio.run(web.counts(SimpleNamespace(app=app)))
    assert __import__("json").loads(counts_resp.text)["running"] == 2

    # Unqueue on isolated coordinator writes cancelled card to isolated runs_dir only.
    isolated.waiting["waiting-99"] = {
        "id": "waiting-99",
        "batch": "20260601-100000-123456",
        "tvdbId": 7,
        "sxxeyy": "S01E01",
        "episodeId": 99,
        "outcome": "running",
    }
    req = SimpleNamespace(match_info={"episode_id": "99"}, query={}, app=app)
    resp = asyncio.run(web.unqueue(req))
    assert resp.status == 200
    assert list(isolated.runs_dir().glob("*.json"))
    assert not list(web.sonarr_sync.RUNS_DIR.glob("*.json"))

    # Out-of-order configure_executor teardown keeps asyncio.to_thread working until last app exits.
    async def exercise_executors() -> None:
        loop = asyncio.get_running_loop()
        orig = getattr(loop, "_default_executor", None)
        ctx_a = web.configure_executor(None)
        ctx_b = web.configure_executor(None)
        await anext(ctx_a)
        await anext(ctx_b)
        # Close A before B: B must still execute worker threads cleanly.
        await anext(ctx_a, None)
        assert await asyncio.to_thread(lambda: "still-alive") == "still-alive"
        # Close B: original executor restored.
        await anext(ctx_b, None)
        assert getattr(loop, "_default_executor", None) is orig

    asyncio.run(exercise_executors())


def test_cyclic_yaml_rejected_on_write_and_backup_but_shared_aliases_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from aiohttp import web as aiohttp_web

    web = _reload_web(tmp_path, monkeypatch)
    cfg_path = tmp_path / "store_cfg.yaml"
    store = ConfigStore(cfg_path, data_dir=tmp_path)
    store.write({"settings": {"country": "AU"}})

    # Non-cyclic shared YAML alias must succeed.
    shared_alias_yaml = "settings:\n  meta: &shared\n    k: 1\n  meta2: *shared\n  country: AU\n"
    parsed_shared = web.backup_data(shared_alias_yaml)
    assert parsed_shared["settings"]["meta2"] == {"k": 1}

    # Cyclic YAML backup must be rejected with 400 before touching disk.
    cyclic_yaml = "settings:\n  loop: &self\n    ref: *self\n  country: AU\n"
    with pytest.raises(aiohttp_web.HTTPBadRequest) as exc_info:
        web.backup_data(cyclic_yaml)
    assert "cyclic" in (exc_info.value.text or "")

    # Direct ConfigStore.write() with cyclic structure rejects before writing disk.
    cyclic_dict: dict = {"settings": {"country": "AU"}}
    cyclic_dict["settings"]["self"] = cyclic_dict["settings"]
    with pytest.raises(ValueError, match="Cyclic"):
        store.write(cyclic_dict)
    assert store.read_copy()["settings"]["country"] == "AU"

    # A hand-edited cyclic file already on disk must not crash snapshot() or read_auth().
    cfg_path.write_text("auth:\n  password: hash\nsettings:\n  loop: &self\n    ref: *self\n", encoding="utf8")
    os.utime(cfg_path, ns=(time.time_ns() + 4 * 10**9,) * 2)
    assert store.read_auth() == {"password": "hash"}
    assert store.read_raw()["settings"]["loop"]["ref"] is None


def test_logout_others_rejects_session_revoked_before_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from aiohttp import web as aiohttp_web

    web = _reload_web(tmp_path, monkeypatch)
    old_auth = {"password": web.hash_password("password1"), "secret": "old-secret"}
    stale_cookie = web.session_value(old_auth)
    # Simulate another request rotating the secret before logout_others enters CONFIG_LOCK.
    web.write_config({"auth": {**old_auth, "secret": "rotated-secret"}, "settings": {}})

    req = SimpleNamespace(
        secure=False,
        headers={},
        cookies={web.SESSION_COOKIE: stale_cookie},
        app={"_coordinator": web.COORDINATOR},
    )
    with pytest.raises(aiohttp_web.HTTPUnauthorized):
        asyncio.run(web.logout_others(req))
    assert web.read_config()["auth"]["secret"] == "rotated-secret"


def test_settings_snapshot_is_immutable_and_new_file_after_missing_triggers_reload(tmp_path: Path):
    cfg_path = tmp_path / "fresh_config.yaml"
    reloaded: list[str] = []
    store = ConfigStore(
        cfg_path,
        data_dir=tmp_path,
        on_external_reload=lambda cfg: reloaded.append(cfg["settings"]["country"]),
    )

    # First read while config file is absent records observed-missing state.
    assert store.read_copy() == {}
    assert reloaded == []

    # File then appears externally: must trigger on_external_reload and update settings_snapshot().
    cfg_path.write_text("settings:\n  country: NZ\n  sonarrs:\n    - name: 4K\n      url: http://4k\n", encoding="utf8")
    snap = store.settings_snapshot()
    assert snap.values["country"] == "NZ"
    assert reloaded == ["NZ"]

    # Cached SettingsSnapshot mappings are deeply immutable.
    with pytest.raises(TypeError):
        snap.values["country"] = "XX"  # type: ignore[index]
    with pytest.raises(TypeError):
        snap.sonarr_headers["X-Api-Key"] = "tampered"  # type: ignore[index]
    with pytest.raises(TypeError):
        snap.sonarrs["4K"]["url"] = "http://evil"  # type: ignore[index]


def test_admit_download_honors_custom_coordinator_capacity_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web = _reload_web(tmp_path, monkeypatch)
    custom = JobCoordinator(data_dir=tmp_path / "cap", engine=FakeEngine(), capacity_limit=1)
    store = custom.job_store()
    req1 = jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 1),), {"kind": "manual"}, None)
    req2 = jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 2),), {"kind": "manual"}, None)

    assert isinstance(web.admit_download(store, req1, "20260601-100000-000001", coordinator=custom), jobs.Added)
    refused = web.admit_download(store, req2, "20260601-100000-000002", coordinator=custom)
    assert isinstance(refused, jobs.Refused)


# ---- Per-coordinator execution isolation tests (Issue #139) ----


def _make_isolated_app_env(
    web,
    root: Path,
    *,
    api_key: str,
    service_tag: str,
    tvdb_id: int,
    title_id: str,
    engine: FakeEngine,
    sonarr=None,
    password: str = "password1234",
):
    import hashlib

    auth = {
        "password": web.hash_password(password),
        "secret": f"secret-{api_key}",
        "api_key": hashlib.sha256(api_key.encode()).hexdigest(),
    }
    coord = JobCoordinator(data_dir=root, engine=engine, sonarr=sonarr)
    coord.config_store.write(
        {
            "auth": auth,
            "settings": {
                "downloads": str(root / "downloads"),
                "sonarr_url": f"http://sonarr-{service_tag.lower()}.local",
                "sonarr_api_key": f"key-{service_tag.lower()}",
                "download_only": True,
            },
            "series": {
                tvdb_id: {
                    "service": service_tag,
                    "title": title_id,
                    "download_only": True,
                }
            },
        }
    )
    app = web.build_app(coordinator=coord, register_loops=False)
    cookie = web.session_value(auth)
    return coord, app, {web.SESSION_COOKIE: cookie}


def _wait_until(predicate, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate()


def test_two_isolated_apps_admit_execute_pause_resume_stop_and_delete_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from aiohttp.test_utils import TestClient, TestServer

    web = _reload_web(tmp_path / "default", monkeypatch)
    sync = web.sonarr_sync

    gate_a_started = threading.Event()
    gate_a_release = threading.Event()
    gate_b_started = threading.Event()
    gate_b_cancelled = threading.Event()

    def make_engine(
        tag: str,
        *,
        on_start: threading.Event,
        release: threading.Event | None = None,
        on_cancel: threading.Event | None = None,
    ) -> FakeEngine:
        eng = FakeEngine(services=[{"tag": tag, "options": []}])
        jobs_state: dict[str, dict] = {}
        counter = [0]

        def start_job(service: str, title_id: str, options: dict | None = None, **_kw):
            counter[0] += 1
            jid = f"{tag.lower()}-job-{counter[0]}"
            opts = dict(options or {})
            jobs_state[jid] = {
                "job_id": jid,
                "service": service,
                "title_id": title_id,
                "status": "downloading",
                "output_dir": opts.get("output_dir", ""),
                "wanted": list(opts.get("wanted") or []),
                "output_files": [],
            }
            on_start.set()
            return SimpleNamespace(job_id=jid)

        def get_job(job_id: str, **_kw):
            rec = jobs_state[job_id]
            if rec["status"] == "cancelled":
                return dict(rec)
            if release is not None and release.is_set() and rec["status"] != "completed":
                out_dir = Path(rec["output_dir"])
                out_dir.mkdir(parents=True, exist_ok=True)
                wanted = (rec["wanted"] or ["S01E01"])[0]
                video = out_dir / f"Show.{wanted}.mkv"
                video.write_bytes(b"fake-mkv-payload")
                rec["output_files"] = [str(video)]
                rec["status"] = "completed"
            return dict(rec)

        def cancel_job(job_id: str, **_kw):
            jobs_state[job_id]["status"] = "cancelled"
            if on_cancel is not None:
                on_cancel.set()
            return {"status": "cancelled"}

        eng.on_call("jobs.start", start_job)
        eng.on_call("jobs.get", get_job)
        eng.on_call("jobs.cancel", cancel_job)
        return eng

    from downstream.web.sonarr import FakeSonarr

    engine_a = make_engine("ATVP", on_start=gate_a_started, release=gate_a_release)
    engine_b = make_engine("NF", on_start=gate_b_started, on_cancel=gate_b_cancelled)

    sonarr_a = FakeSonarr(
        episodes=[
            {
                "id": 101,
                "seriesId": 1,
                "seasonNumber": 1,
                "episodeNumber": 1,
                "title": "A1",
                "series": {"tvdbId": 1001, "title": "Alpha Show"},
            },
            {
                "id": 102,
                "seriesId": 1,
                "seasonNumber": 1,
                "episodeNumber": 2,
                "title": "A2",
                "series": {"tvdbId": 1001, "title": "Alpha Show"},
            },
            {
                "id": 103,
                "seriesId": 1,
                "seasonNumber": 1,
                "episodeNumber": 3,
                "title": "A3",
                "series": {"tvdbId": 1001, "title": "Alpha Show"},
            },
        ]
    )
    sonarr_b = FakeSonarr(
        episodes=[
            {
                "id": 201,
                "seriesId": 2,
                "seasonNumber": 1,
                "episodeNumber": 1,
                "title": "B1",
                "series": {"tvdbId": 2002, "title": "Beta Show"},
            },
            {
                "id": 202,
                "seriesId": 2,
                "seasonNumber": 1,
                "episodeNumber": 2,
                "title": "B2",
                "series": {"tvdbId": 2002, "title": "Beta Show"},
            },
        ]
    )

    coord_a, app_a, cookies_a = _make_isolated_app_env(
        web,
        tmp_path / "coord_a",
        api_key="key-a",
        service_tag="ATVP",
        tvdb_id=1001,
        title_id="show-a",
        engine=engine_a,
        sonarr=sonarr_a,
    )
    coord_b, app_b, cookies_b = _make_isolated_app_env(
        web,
        tmp_path / "coord_b",
        api_key="key-b",
        service_tag="NF",
        tvdb_id=2002,
        title_id="show-b",
        engine=engine_b,
        sonarr=sonarr_b,
    )

    monkeypatch.setattr(sync, "wrong_number", lambda *_a, **_kw: None)
    monkeypatch.setattr(sync, "by_title", lambda *_a, **_kw: None)
    monkeypatch.setattr(sync, "finalize", lambda *_a, **_kw: None)
    monkeypatch.setattr(sync, "check_audio", lambda *_a, **_kw: None)
    monkeypatch.setattr(sync, "check_subs", lambda *_a, **_kw: None)
    monkeypatch.setattr(sync, "lacks_preferred", lambda *_a, **_kw: "")
    monkeypatch.setattr(sync, "after_download", lambda *_a, **_kw: None)
    monkeypatch.setattr(sync, "notify_series", lambda *_a, **_kw: None)
    monkeypatch.setattr(sync, "no_cdm", lambda *_a, **_kw: "")

    ui_headers = {"X-DownStream": "1"}

    async def exercise() -> None:
        async with (
            TestClient(TestServer(app_a)) as client_a,
            TestClient(TestServer(app_b)) as client_b,
        ):
            # 1. Admit and launch a 2-episode download on each isolated app simultaneously.
            resp_a = await client_a.post(
                "/api/ui/download",
                json={"episodeIds": [101, 102]},
                headers=ui_headers,
                cookies=cookies_a,
            )
            assert resp_a.status == 200, await resp_a.text()
            batch_a = (await resp_a.json())["job_id"]

            resp_b = await client_b.post(
                "/api/ui/download",
                json={"episodeIds": [201, 202]},
                headers=ui_headers,
                cookies=cookies_b,
            )
            assert resp_b.status == 200, await resp_b.text()
            batch_b = (await resp_b.json())["job_id"]

            await asyncio.to_thread(_wait_until, lambda: gate_a_started.is_set() and gate_b_started.is_set())
            await asyncio.to_thread(
                _wait_until, lambda: len(coord_a.active_runs) == 1 and len(coord_b.active_runs) == 1
            )

            # Verify strict isolation while both workers are actively running.
            assert batch_a in coord_a.running_jobs and batch_a not in coord_b.running_jobs
            assert batch_b in coord_b.running_jobs and batch_b not in coord_a.running_jobs
            assert not sync.running_jobs
            assert not sync.waiting
            assert not sync.EpisodeRun.active
            assert not list(sync.RUNS_DIR.glob("*.json")) if sync.RUNS_DIR.exists() else True

            counts_a = await (await client_a.get("/api/counts", cookies=cookies_a)).json()
            counts_b = await (await client_b.get("/api/counts", cookies=cookies_b)).json()
            assert counts_a["running"] == 1 and counts_a["queued"] == 1
            assert counts_b["running"] == 1 and counts_b["queued"] == 1

            runs_a_live = await (await client_a.get("/api/runs?live=1", cookies=cookies_a)).json()
            runs_b_live = await (await client_b.get("/api/runs?live=1", cookies=cookies_b)).json()
            assert {c["batch"] for c in runs_a_live} == {batch_a}
            assert {c["batch"] for c in runs_b_live} == {batch_b}

            # 2. join_job adds episode 103 only to coord_a's running batch (never coord_b or default).
            assert await web.join_job(batch_a, 103, coordinator=coord_a) is True
            assert await web.join_job(batch_a, 103, coordinator=coord_b) is False
            assert "waiting-103" in coord_a.waiting
            assert "waiting-103" not in coord_b.waiting
            assert "waiting-103" not in sync.waiting

            # 3. Pause and resume batch_a on app_a without affecting coord_b or process globals.
            pause_resp = await client_a.post(f"/api/jobs/{batch_a}/pause", headers=ui_headers, cookies=cookies_a)
            assert pause_resp.status == 200
            assert (await pause_resp.json())["paused"] is True
            assert batch_a in coord_a.paused_jobs
            assert batch_b not in coord_b.paused_jobs
            assert not sync.paused_jobs

            resume_resp = await client_a.post(f"/api/jobs/{batch_a}/resume", headers=ui_headers, cookies=cookies_a)
            assert resume_resp.status == 200
            assert (await resume_resp.json())["paused"] is False
            assert batch_a not in coord_a.paused_jobs

            # 4. Stop batch_b on app_b; batch_a on app_a stays running unaffected.
            stop_resp = await client_b.post(f"/api/jobs/{batch_b}/stop", headers=ui_headers, cookies=cookies_b)
            assert stop_resp.status == 200, await stop_resp.text()
            await asyncio.to_thread(_wait_until, lambda: gate_b_cancelled.is_set())
            await asyncio.to_thread(
                _wait_until, lambda: batch_b not in coord_b.running_jobs and not coord_b.active_runs
            )
            assert batch_a in coord_a.running_jobs
            assert len(coord_a.active_runs) == 1

            # 5. Let batch_a finish cleanly across all 3 episodes (101, 102, 103).
            gate_a_release.set()
            await asyncio.to_thread(
                _wait_until, lambda: batch_a not in coord_a.running_jobs and not coord_a.active_runs
            )
            for t in list(coord_a.sync_threads) + list(coord_b.sync_threads):
                await asyncio.to_thread(t.join, 5)

            assert coord_a.job_store().get_job(batch_a).state == "completed"
            assert coord_b.job_store().get_job(batch_b).state in jobs.TERMINAL_JOB_STATES
            assert len(list(coord_a.runs_dir().glob("*.json"))) == 3
            assert len(list(coord_b.runs_dir().glob("*.json"))) >= 2

            # 6. Delete batch_b on app_b leaves batch_a's history intact, then delete batch_a on app_a.
            del_b = await client_b.delete(f"/api/jobs/{batch_b}", headers=ui_headers, cookies=cookies_b)
            assert del_b.status == 200, await del_b.text()
            assert not list(coord_b.runs_dir().glob("*.json"))
            assert len(list(coord_a.runs_dir().glob("*.json"))) == 3

            del_a = await client_a.delete(f"/api/jobs/{batch_a}", headers=ui_headers, cookies=cookies_a)
            assert del_a.status == 200, await del_a.text()
            assert not list(coord_a.runs_dir().glob("*.json"))

            # Default process globals stayed completely clean throughout.
            assert not sync.running_jobs
            assert not sync.waiting
            assert not sync.paused_jobs
            assert not sync.reserved_starts
            assert not sync.EpisodeRun.active
            assert not (sync.RUNS_DIR.exists() and list(sync.RUNS_DIR.glob("*.json")))

    asyncio.run(exercise())


def test_two_isolated_apps_v1_downloads_grouped_audio_and_start_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from aiohttp.test_utils import TestClient, TestServer

    web = _reload_web(tmp_path / "default", monkeypatch)
    sync = web.sonarr_sync

    coord_a, app_a, cookies_a = _make_isolated_app_env(
        web,
        tmp_path / "v1_a",
        api_key="v1-key-a",
        service_tag="ATVP",
        tvdb_id=3001,
        title_id="show-v1-a",
        engine=FakeEngine(services=[{"tag": "ATVP"}]),
    )
    from downstream.web.sonarr import FakeSonarr

    sonarr_b = FakeSonarr(
        episodes=[
            {"id": 501, "hasFile": False},
            {
                "id": 502,
                "hasFile": True,
                "episodeFile": {"mediaInfo": {"audioStreams": [{"language": "fr"}]}},
            },
        ]
    )
    coord_b, app_b, cookies_b = _make_isolated_app_env(
        web,
        tmp_path / "v1_b",
        api_key="v1-key-b",
        service_tag="NF",
        tvdb_id=3002,
        title_id="show-v1-b",
        engine=FakeEngine(services=[{"tag": "NF"}]),
        sonarr=sonarr_b,
    )

    sync_a_entered = threading.Event()
    sync_a_release = threading.Event()
    sync_b_entered = threading.Event()
    sync_b_release = threading.Event()
    main_calls: list[tuple[JobCoordinator, list[int] | None, str | None, bool, str]] = []

    def fake_main(episode_ids=None, **kw):
        coord = kw.get("coordinator") or sync.COORDINATOR
        main_calls.append((coord, episode_ids, kw.get("batch"), bool(kw.get("replace")), kw.get("audio", "")))
        if episode_ids is None:
            if coord is coord_a:
                sync_a_entered.set()
                assert sync_a_release.wait(5)
            elif coord is coord_b:
                sync_b_entered.set()
                assert sync_b_release.wait(5)
        return 0

    monkeypatch.setattr(sync, "main", fake_main)
    monkeypatch.setattr(sync, "no_cdm", lambda *_a, **_kw: "")

    async def exercise() -> None:
        async with (
            TestClient(TestServer(app_a)) as client_a,
            TestClient(TestServer(app_b)) as client_b,
        ):
            # Cross-coordinator API key must be rejected.
            bad_auth = await client_a.post(
                "/api/v1/downloads",
                json={"episodeIds": [501]},
                headers={"X-Api-Key": "v1-key-b"},
            )
            assert bad_auth.status == 401

            # 1. Single v1 download admission (admit_v1_download) on app_a only.
            v1_single = await client_a.post(
                "/api/v1/downloads",
                json={"episodeIds": [601]},
                headers={"X-Api-Key": "v1-key-a"},
            )
            assert v1_single.status == 200, await v1_single.text()
            single_body = await v1_single.json()
            assert single_body["outcome"] == "added"
            assert coord_a.job_store().get_job(single_body["job_id"]) is not None
            assert coord_b.job_store().get_job(single_body["job_id"]) is None
            assert sync.job_store().get_job(single_body["job_id"]) is None

            # 2. Grouped audio v1 download (admit_v1_grouped_downloads) on app_b only.
            v1_grouped = await client_b.post(
                "/api/v1/downloads",
                json={"episodeIds": [501, 502], "audio": "fr"},
                headers={"X-Api-Key": "v1-key-b"},
            )
            assert v1_grouped.status == 200, await v1_grouped.text()
            grouped_body = await v1_grouped.json()
            assert grouped_body["outcome"] == "added"
            assert len(grouped_body["job_ids"]) == 2
            for jid in grouped_body["job_ids"]:
                assert coord_b.job_store().get_job(jid) is not None
                assert coord_a.job_store().get_job(jid) is None
                assert sync.job_store().get_job(jid) is None

            # 3. Concurrent /api/sync (start_sync) on both isolated apps independently.
            sync_a = await client_a.post("/api/sync", headers={"X-DownStream": "1"}, cookies=cookies_a)
            assert sync_a.status == 200
            await asyncio.to_thread(_wait_until, sync_a_entered.is_set)

            # Second /api/sync on app_a conflicts (409), while app_b starts independently (200) and default stays idle.
            sync_a_dup = await client_a.post("/api/sync", headers={"X-DownStream": "1"}, cookies=cookies_a)
            assert sync_a_dup.status == 409
            assert web.running() is False
            assert web.running(coord_a) is True
            assert web.running(coord_b) is False

            sync_b = await client_b.post("/api/sync", headers={"X-DownStream": "1"}, cookies=cookies_b)
            assert sync_b.status == 200
            await asyncio.to_thread(_wait_until, sync_b_entered.is_set)
            assert web.running(coord_b) is True
            assert web.running() is False

            sync_a_release.set()
            sync_b_release.set()
            for t in list(coord_a.sync_threads) + list(coord_b.sync_threads):
                await asyncio.to_thread(t.join, 5)

            assert any(c is coord_a and ids == [601] for c, ids, *_ in main_calls)
            assert any(c is coord_b and ids == [501] and audio == "fr" for c, ids, _b, _r, audio in main_calls)
            assert any(c is coord_b and ids == [502] and rep and audio == "fr" for c, ids, _b, rep, audio in main_calls)
            assert all(c is not sync.COORDINATOR for c, *_ in main_calls)
            assert not sync.running_jobs

    asyncio.run(exercise())


def test_isolated_resume_queue_and_pause_resume_launch_durable_records_per_coordinator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from aiohttp.test_utils import TestClient, TestServer

    web = _reload_web(tmp_path / "default", monkeypatch)
    sync = web.sonarr_sync

    def make_direct_engine(tag: str) -> FakeEngine:
        eng = FakeEngine(services=[{"tag": tag, "options": []}])
        jobs_state: dict[str, dict] = {}

        def start_job(service: str, title_id: str, options: dict | None = None, **_kw):
            jid = f"direct-{tag.lower()}-1"
            out_dir = Path((options or {})["output_dir"])
            out_dir.mkdir(parents=True, exist_ok=True)
            video = out_dir / "movie.mkv"
            video.write_bytes(b"video")
            jobs_state[jid] = {
                "job_id": jid,
                "status": "completed",
                "output_files": [str(video)],
            }
            return SimpleNamespace(job_id=jid)

        eng.on_call("jobs.start", start_job)
        eng.on_call("jobs.get", lambda jid, **_kw: dict(jobs_state[jid]))
        return eng

    coord_a, app_a, cookies_a = _make_isolated_app_env(
        web,
        tmp_path / "resume_a",
        api_key="res-a",
        service_tag="ATVP",
        tvdb_id=4001,
        title_id="show-res-a",
        engine=FakeEngine(services=[{"tag": "ATVP"}]),
    )
    coord_b, _app_b, _cookies_b = _make_isolated_app_env(
        web,
        tmp_path / "resume_b",
        api_key="res-b",
        service_tag="NF",
        tvdb_id=4002,
        title_id="show-res-b",
        engine=make_direct_engine("NF"),
    )

    # Pre-seed coord_a with a paused Sonarr job, and coord_b with an active direct download job.
    req_a = jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 701),), {"kind": "manual"}, None)
    admitted_a = coord_a.job_store().admit(req_a, job_id="20260601-120000-111111")
    assert isinstance(admitted_a, jobs.Added)
    coord_a.job_store().set_job_paused(admitted_a.job_id, True)

    direct_req = jobs.DirectDownloadRequest(
        "NF",
        "title-99",
        (jobs.DirectItemRequest("item-1", None, "Movie"),),
        output_dir=str(coord_b.settings_snapshot().downloads / "direct-out"),
    ).to_normalized_request(coord_b.settings_snapshot().downloads)
    direct_req = __import__("dataclasses").replace(
        direct_req,
        effective_options={**direct_req.effective_options, "options": {}, "service_options": {}},
    )
    admitted_b = coord_b.job_store().admit(direct_req, job_id="20260601-120000-222222")
    assert isinstance(admitted_b, jobs.Added)

    monkeypatch.setattr(sync, "no_cdm", lambda *_a, **_kw: "")

    # 1. resume_queue(coord_b) launches the direct worker strictly on coord_b and completes into coord_b's runs_dir.
    assert web.resume_queue(coord_b) == 1
    for t in list(coord_b.sync_threads):
        t.join(timeout=5)
    assert coord_b.job_store().get_job(admitted_b.job_id).state == "completed"
    assert len(list(coord_b.runs_dir().glob("*.json"))) == 1
    assert not list(coord_a.runs_dir().glob("*.json")) if coord_a.runs_dir().exists() else True
    assert not (sync.RUNS_DIR.exists() and list(sync.RUNS_DIR.glob("*.json")))
    assert not sync.running_jobs
    assert not sync.EpisodeRun.active

    # 2. Resuming coord_a's paused job via HTTP launches its durable worker on coord_a (not default).
    resumed_calls: list[tuple[JobCoordinator, list[int] | None, str | None]] = []
    resumed_done = threading.Event()

    def fake_main(episode_ids=None, **kw):
        coord = kw.get("coordinator") or sync.COORDINATOR
        resumed_calls.append((coord, episode_ids, kw.get("batch")))
        resumed_done.set()
        return 0

    monkeypatch.setattr(sync, "main", fake_main)
    coord_a.paused_jobs.add(admitted_a.job_id)

    async def exercise_resume() -> None:
        async with TestClient(TestServer(app_a)) as client_a:
            # First pause_all then resume_all shouldn't touch default coordinator.
            r_pause_all = await client_a.post("/api/jobs/pause-all", headers={"X-DownStream": "1"}, cookies=cookies_a)
            assert r_pause_all.status == 200
            assert coord_a.pause_all_active is True
            assert sync.pause_all_active is False

            r_resume_all = await client_a.post("/api/jobs/resume-all", headers={"X-DownStream": "1"}, cookies=cookies_a)
            assert r_resume_all.status == 200
            assert coord_a.pause_all_active is False
            await asyncio.to_thread(_wait_until, resumed_done.is_set)
            for t in list(coord_a.sync_threads):
                await asyncio.to_thread(t.join, 5)

    asyncio.run(exercise_resume())
    assert (coord_a, [701], admitted_a.job_id) in resumed_calls
    assert all(c is coord_a for c, *_ in resumed_calls)
    assert not sync.running_jobs


def test_isolated_audio_add_adopts_retained_attempt_without_resubmitting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web = _reload_web(tmp_path / "default", monkeypatch)
    sync = web.sonarr_sync

    submitted_default: list[tuple[str, str]] = []
    submitted_a: list[tuple[str, str]] = []
    fetched_a: list[str] = []

    default_engine = FakeEngine(services=[{"tag": "ATVP"}])
    default_engine.on_call(
        "jobs.start",
        lambda service, title_id, **_kw: submitted_default.append((service, title_id)),
    )
    monkeypatch.setattr(sync, "ENGINE", default_engine)

    engine_a = FakeEngine(services=[{"tag": "ATVP"}])
    engine_a.on_call(
        "jobs.start",
        lambda service, title_id, **_kw: submitted_a.append((service, title_id)),
    )

    coord_a, _app_a, _cookies_a = _make_isolated_app_env(
        web,
        tmp_path / "audio_a",
        api_key="aud-a",
        service_tag="ATVP",
        tvdb_id=5001,
        title_id="show-audio-a",
        engine=engine_a,
    )
    coord_b, _app_b, _cookies_b = _make_isolated_app_env(
        web,
        tmp_path / "audio_b",
        api_key="aud-b",
        service_tag="NF",
        tvdb_id=5002,
        title_id="show-audio-b",
        engine=FakeEngine(services=[{"tag": "NF"}]),
    )

    # Set up library path mapping on coord_a's config so library_file resolves inside tmp_path.
    lib_root = tmp_path / "audio_a" / "library"
    lib_root.mkdir(parents=True, exist_ok=True)
    existing_video = lib_root / "Show.S01E01.ATVP.mkv"
    existing_video.write_bytes(b"original-video")
    cfg_a = coord_a.config_store.read_copy()
    cfg_a["settings"]["library_sonarr_root"] = "/tv"
    cfg_a["settings"]["library_local_root"] = str(lib_root)
    coord_a.config_store.write(cfg_a)

    ep = {
        "id": 801,
        "seriesId": 51,
        "seasonNumber": 1,
        "episodeNumber": 1,
        "episodeFileId": 9001,
        "series": {"id": 51, "tvdbId": 5001, "title": "Audio Show"},
    }
    ep_file = {
        "id": 9001,
        "path": "/tv/Show.S01E01.ATVP.mkv",
        "sceneName": "Show.S01E01.ATVP.WEB-DL.mkv",
    }

    # Pre-seed durable audio_add job on coord_a with a retained attempt_job_id.
    item = jobs.episode_item(None, 801)
    req = jobs.NormalizedJobRequest(
        None,
        None,
        (item,),
        {"kind": "audio_add", "audio": "fr"},
        None,
    )
    batch = "20260602-120000-111111"
    admitted = coord_a.job_store().admit(req, job_id=batch)
    assert isinstance(admitted, jobs.Added)
    coord_a.job_store().start_child_attempt(batch, item.id, "retained-audio-1", backend="")

    with sync.on_coordinator(coord_a):
        out_dir = sync.episode_folder(ep)
    out_dir.mkdir(parents=True, exist_ok=True)
    audio_file = out_dir / "track.mka"
    audio_file.write_bytes(b"french-audio")
    (out_dir / sync.AUDIO_ADD).touch()

    def get_job_a(jid: str, **_kw):
        fetched_a.append(jid)
        assert jid == "retained-audio-1"
        return {
            "job_id": jid,
            "status": "completed",
            "output_files": [str(audio_file)],
        }

    engine_a.on_call("jobs.get", get_job_a)

    from downstream.web.sonarr import FakeSonarr

    coord_a.set_sonarr(FakeSonarr(episodes=[ep], episode_files=[ep_file]))

    def fake_mkv_run(cmd, *_a, **_kw):
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_bytes(b"muxed-video-with-fr")
        return SimpleNamespace(returncode=0, stdout="")

    imported: list[tuple[int, Path, bool]] = []
    monkeypatch.setattr(sync, "duration_of", lambda _p: 1200.0)
    monkeypatch.setattr(sync, "mkv_tracks", lambda _p: [])
    monkeypatch.setattr(sync, "default_flags", lambda _m, _t, _w: ([], []))
    monkeypatch.setattr(sync, "mkv_run", fake_mkv_run)
    monkeypatch.setattr(
        sync,
        "import_episode",
        lambda episode, folder, *, replace=False: imported.append((episode["id"], folder, replace)),
    )
    monkeypatch.setattr(sync, "note_upgrade", lambda *_a, **_kw: None)

    thread = web.add_audio_soon([801], "fr", batch=batch, coordinator=coord_a)
    thread.join(timeout=5)
    assert not thread.is_alive()

    # Adopted retained attempt on coord_a without submitting a replacement on either engine.
    assert "retained-audio-1" in fetched_a
    assert submitted_a == []
    assert submitted_default == []
    assert imported == [(801, out_dir, True)]
    assert coord_a.job_store().get_job(batch).state == "completed"
    assert len(list(coord_a.runs_dir().glob("*.json"))) == 1
    assert not (coord_b.runs_dir().exists() and list(coord_b.runs_dir().glob("*.json")))
    assert not (sync.RUNS_DIR.exists() and list(sync.RUNS_DIR.glob("*.json")))
    assert not sync.running_jobs


def test_isolated_inbox_webhook_terminal_and_null_card_resilience(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from aiohttp.test_utils import TestClient, TestServer

    web = _reload_web(tmp_path / "default", monkeypatch)
    sync = web.sonarr_sync

    engine_a = FakeEngine(services=[{"tag": "ATVP", "name": "Apple TV+"}])
    coord_a, app_a, cookies_a = _make_isolated_app_env(
        web,
        tmp_path / "iso_a",
        api_key="iso-a",
        service_tag="ATVP",
        tvdb_id=6001,
        title_id="show-iso-a",
        engine=engine_a,
    )
    coord_b, app_b, cookies_b = _make_isolated_app_env(
        web,
        tmp_path / "iso_b",
        api_key="iso-b",
        service_tag="NF",
        tvdb_id=6002,
        title_id="show-iso-b",
        engine=FakeEngine(services=[{"tag": "NF", "name": "Netflix"}]),
    )

    # 1. after_download webhook reads URL from run's coordinator, not default settings.
    default_cfg = sync.COORDINATOR.config_store.read_copy()
    default_cfg.setdefault("settings", {})["after_download_url"] = "http://default.example/hook"
    sync.COORDINATOR.config_store.write(default_cfg)
    sync.SETTINGS["after_download_url"] = "http://default.example/hook"

    cfg_a = coord_a.config_store.read_copy()
    cfg_a.setdefault("settings", {})["after_download_url"] = "http://coord-a.example/hook"
    coord_a.config_store.write(cfg_a)

    posted_hooks: list[tuple[str, dict]] = []
    hook_done = threading.Event()

    def fake_post(url: str, *, json=None, **_kw):
        posted_hooks.append((url, json))
        hook_done.set()
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None)

    from downstream.web.sonarr import FakeSonarr

    coord_a.set_sonarr(
        FakeSonarr(
            series=[{"id": 11, "tvdbId": 7777}],
            episode_files=[{"id": 1, "path": "/tv/Show/S01E01.mkv"}],
        )
    )
    coord_b.set_sonarr(FakeSonarr(series=[{"id": 22, "tvdbId": 7777}]))
    monkeypatch.setattr(sync.requests, "post", fake_post)

    ep_a = {
        "id": 601,
        "seriesId": 61,
        "seasonNumber": 1,
        "episodeNumber": 1,
        "title": "Pilot",
        "series": {"id": 61, "tvdbId": 6001, "title": "Iso Show A"},
    }
    run_a = sync.EpisodeRun(ep_a, {"service": "ATVP"}, "manual", "S01E01", None, coordinator=coord_a)
    run_a.finish("downloaded")
    sync.after_download(ep_a, {"service": "ATVP"}, run_a, ["/tv/Show/S01E01.mkv"], True)
    assert hook_done.wait(timeout=5)
    assert len(posted_hooks) == 1
    assert posted_hooks[0][0] == "http://coord-a.example/hook"

    # 2. Isolated inbox / audio-question visibility and mutation across /api/inbox, /api/v1/notifications, /api/counts.
    with sync.on_coordinator(coord_a):
        sync.ask_audio(ep_a, {"service": "ATVP"}, "fr", {"sceneName": "Other.Release.mkv"})

    # 3. Terminal log isolation: write distinct logs for the same run_id in default vs coord_a.
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    now_iso = datetime.now(timezone.utc).isoformat()
    shared_run_id = f"{today}-120000-000001-6001-S01E01"
    sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    (sync.RUNS_DIR / f"{shared_run_id}.log").write_bytes(b"DEFAULT-LOG-SECRET")
    (sync.RUNS_DIR / f"{shared_run_id}.json").write_text(
        json.dumps({"id": shared_run_id, "outcome": "downloaded", "ended": now_iso})
    )
    coord_a.runs_dir().mkdir(parents=True, exist_ok=True)
    (coord_a.runs_dir() / f"{shared_run_id}.log").write_bytes(b"COORD-A-LOG")
    (coord_a.runs_dir() / f"{shared_run_id}.json").write_text(
        json.dumps({"id": shared_run_id, "outcome": "downloaded", "ended": now_iso})
    )

    # 4. Null JSON run-card file must not abort startup reconciliation probe OR EpisodeRun fold_attempts/fold_checks.
    (coord_a.runs_dir() / f"{today}-120001-000002-6001-S01E01.json").write_text("null")
    null_item = jobs.episode_item(None, 601)
    null_req = jobs.NormalizedJobRequest(None, None, (null_item,), {"kind": "manual"}, None)
    null_batch = "20260602-120500-111111"
    admitted_null = coord_a.job_store().admit(null_req, job_id=null_batch)
    assert isinstance(admitted_null, jobs.Added)
    coord_a.job_store().start_child_attempt(null_batch, null_item.id, "retained-null-1", backend="")
    coord_a.job_store().set_job_paused(null_batch, True)
    engine_a.on_call(
        "jobs.get",
        lambda jid, **_kw: {"job_id": jid, "status": "downloading"} if jid == "retained-null-1" else {},
    )
    monkeypatch.setattr(web, "launch_durable_records", lambda records, **_kw: len(records))
    assert web.resume_queue(coord_a) == 1
    # EpisodeRun construction (take_over_failures via retry) and finish (fold_checks) also tolerate the null card cleanly.
    run_null = sync.EpisodeRun(ep_a, {"service": "ATVP"}, "retry", "S01E01", null_batch, coordinator=coord_a)
    run_null.finish("downloaded")
    assert run_null.card["outcome"] == "downloaded"

    # Episode locks are isolated per coordinator even when the folder basename matches.
    same_folder = tmp_path / "downloader-6001-S01E01"
    with sync.on_coordinator(coord_a), sync.episode_lock(same_folder) as mine_a:
        assert mine_a is True
        with sync.on_coordinator(coord_b), sync.episode_lock(same_folder) as mine_b:
            assert mine_b is True

    # Broadcast episode cache invalidation on EpisodeRun.finish clears only the owning coordinator's cache.
    sync._broadcast_episodes[("", 1)] = (time.monotonic(), [{"id": 1}])
    coord_a.broadcast_episodes_cache[("", 1)] = (time.monotonic(), [{"id": 2}])
    run_cache = sync.EpisodeRun(ep_a, {"service": "ATVP"}, "manual", "S01E01", None, coordinator=coord_a)
    run_cache.finish("downloaded")
    assert coord_a.broadcast_episodes_cache == {}
    assert ("", 1) in sync._broadcast_episodes
    sync._broadcast_episodes.clear()

    # 5. Sonarr series cache, release_slot timezone, and service listing / sent notifications stay coordinator-scoped.
    cfg_a_tz = coord_a.config_store.read_copy()
    cfg_a_tz["settings"]["timezone"] = "Australia/Melbourne"
    coord_a.config_store.write(cfg_a_tz)
    monkeypatch.setattr(sync, "LOCAL", ZoneInfo("UTC"))
    with sync.on_coordinator(coord_a):
        slot_a = sync.release_slot(
            {"release_time": "22:00"},
            {"airDateUtc": "2026-06-02T10:00:00Z"},
        )
    assert slot_a is not None
    assert str(slot_a.tzinfo) == "Australia/Melbourne"
    assert (slot_a.hour, slot_a.minute) == (22, 0)

    cfg_a_url = coord_a.config_store.read_copy()
    cfg_a_url["settings"]["sonarr_url"] = "http://coord-a.sonarr"
    coord_a.config_store.write(cfg_a_url)
    cfg_b_url = coord_b.config_store.read_copy()
    cfg_b_url["settings"]["sonarr_url"] = "http://coord-b.sonarr"
    coord_b.config_store.write(cfg_b_url)
    with sync.on_coordinator(coord_a):
        series_a = sync.sonarr_series({7777})
    with sync.on_coordinator(coord_b):
        series_b = sync.sonarr_series({7777})
    assert series_a[7777]["id"] == 11
    assert series_b[7777]["id"] == 22

    # Service list written on coord_a is served by /api/probe/6001 on app_a and NOT on app_b.
    with sync.on_coordinator(coord_a):
        web.keep_service_list(
            6001,
            {"service": "ATVP", "title": "show-iso-a"},
            {"available": {}, "titles": [{"key": "S01E01", "name": "Pilot"}]},
        )

    async def exercise_http() -> None:
        async with (
            TestClient(TestServer(app_a)) as client_a,
            TestClient(TestServer(app_b)) as client_b,
        ):
            inbox_a = await (await client_a.get("/api/inbox", cookies=cookies_a)).json()
            inbox_b = await (await client_b.get("/api/inbox", cookies=cookies_b)).json()
            assert len(inbox_a["items"]) == 1
            assert inbox_a["unread"] == 1
            assert inbox_b["items"] == []
            assert sync.read_inbox()["items"] == []

            counts_a = await (await client_a.get("/api/counts", cookies=cookies_a)).json()
            counts_b = await (await client_b.get("/api/counts", cookies=cookies_b)).json()
            assert counts_a["audio_questions"] == 1
            assert counts_b["audio_questions"] == 0
            assert (counts_a["unread"], counts_b["unread"]) == (1, 0)  # the navigation's Inbox badge, per coordinator

            v1_notif_a = await (await client_a.get("/api/v1/notifications", headers={"X-Api-Key": "iso-a"})).json()
            v1_notif_b = await (await client_b.get("/api/v1/notifications", headers={"X-Api-Key": "iso-b"})).json()
            assert v1_notif_a["unread"] == 1
            assert len(v1_notif_a["items"]) == 1
            assert v1_notif_b["items"] == []

            # Marking read on app_a updates only app_a.
            marked_a = await (
                await client_a.post("/api/inbox/read", headers={"X-DownStream": "1"}, cookies=cookies_a)
            ).json()
            assert marked_a["unread"] == 0

            # /api/probe/{tvdb} and /api/notifications/sent are isolated per coordinator.
            probe_a = await (await client_a.get("/api/probe/6001", cookies=cookies_a)).json()
            probe_b = await (await client_b.get("/api/probe/6001", cookies=cookies_b)).json()
            assert probe_a is not None and probe_a["title"] == "show-iso-a"
            assert probe_b is None

            # Quiet-hours notification written via sync.notify() is seen by /api/notifications/sent and flushed by send_held().
            local_now = datetime.now(ZoneInfo("Australia/Melbourne"))
            quiet_from = (local_now - timedelta(hours=1)).strftime("%H:%M")
            quiet_to = (local_now + timedelta(hours=1)).strftime("%H:%M")
            with sync.on_coordinator(coord_a):
                sync.notify(
                    {"success": True, "quiet": {"from": quiet_from, "to": quiet_to}},
                    "success",
                    "Queued A",
                    "Body A",
                )
            sent_a = await (await client_a.get("/api/notifications/sent", cookies=cookies_a)).json()
            sent_b = await (await client_b.get("/api/notifications/sent", cookies=cookies_b)).json()
            assert sent_a["held"] == 1
            assert sent_b["held"] == 0
            with sync.on_coordinator(coord_a):
                sync.send_held({"success": True})
            sent_a_after = await (await client_a.get("/api/notifications/sent", cookies=cookies_a)).json()
            assert sent_a_after["held"] == 0

            # Terminal streams coord_a's log, never default's log.
            origin = f"http://{client_a.host}:{client_a.port}"
            cookie_hdr = "; ".join(f"{k}={v}" for k, v in cookies_a.items())
            async with client_a.ws_connect(
                f"/api/terminal?run={shared_run_id}",
                headers={"Origin": origin, "Cookie": cookie_hdr},
            ) as ws:
                chunks = [msg.data async for msg in ws if msg.type == web.web.WSMsgType.BINARY]
            assert b"".join(chunks) == b"COORD-A-LOG"

    asyncio.run(exercise_http())


def test_isolated_push_approvals_leftovers_audio_fallback_and_proxy_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from aiohttp.test_utils import TestClient, TestServer

    web = _reload_web(tmp_path / "default", monkeypatch)
    sync = web.sonarr_sync

    coord_a, app_a, cookies_a = _make_isolated_app_env(
        web,
        tmp_path / "ext_a",
        api_key="ext-a",
        service_tag="ATVP",
        tvdb_id=7001,
        title_id="show-ext-a",
        engine=FakeEngine(services=[{"tag": "ATVP"}]),
    )
    coord_b, app_b, cookies_b = _make_isolated_app_env(
        web,
        tmp_path / "ext_b",
        api_key="ext-b",
        service_tag="NF",
        tvdb_id=7002,
        title_id="show-ext-b",
        engine=FakeEngine(services=[{"tag": "NF"}]),
    )

    # 1. Per-coordinator push() isolation and memoization.
    assert coord_a.push() is coord_a.push()
    assert coord_a.push() is not coord_b.push()
    assert coord_a.push() is not sync.PUSH

    # 2. Populated non-default run_approvals() and run_authentications() return scoped copies.
    coord_a._approvals["run-a"] = {"run": "run-a", "service": "ATVP", "message": "Approve A"}
    coord_a._authentications["run-a"] = {"service": "ATVP", "observation": {"state": "waiting"}}
    coord_b._approvals["run-b"] = {"run": "run-b", "service": "NF", "message": "Approve B"}
    coord_b._authentications["run-b"] = {"service": "NF", "observation": {"state": "error"}}

    # Returned copies must not alias internal coordinator state.
    a_approvals = coord_a.run_approvals()
    a_auths = coord_a.run_authentications()
    a_approvals[0]["message"] = "mutated"
    a_auths[0]["observation"]["state"] = "mutated"
    assert coord_a._approvals["run-a"]["message"] == "Approve A"
    assert coord_a._authentications["run-a"]["observation"]["state"] == "waiting"

    # 3. Leftover recovery reads and deletes within coord_a's downloads directory only.
    folder_name = "downloader-7001-S01E01"
    leftover_dir_a = coord_a.settings_snapshot().downloads / folder_name
    leftover_dir_a.mkdir(parents=True, exist_ok=True)
    (leftover_dir_a / "Show.S01E01.mkv").write_bytes(b"video-a")

    # 4. add_or_download fallback preserves explicit coordinator when audio merge falls back.
    fallback_calls: list[tuple[list[int], JobCoordinator | None]] = []
    monkeypatch.setattr(web, "try_add_audio", lambda *_a, **_kw: "fallback")
    monkeypatch.setattr(
        web,
        "run_sync",
        lambda ids, **kw: fallback_calls.append((list(ids), kw.get("coordinator"))),
    )
    web.add_or_download(901, "fr", True, coordinator=coord_a)
    assert fallback_calls == [([901], coord_a)]

    # 5. Default proxy trust must not bypass isolated app sign-in.
    sync.SETTINGS["proxy_auth_from"] = "127.0.0.1/32"
    sync.SETTINGS["proxy_auth_header"] = "Remote-User"

    async def exercise() -> None:
        async with (
            TestClient(TestServer(app_a)) as client_a,
            TestClient(TestServer(app_b)) as client_b,
        ):
            # Default proxy header must be rejected on isolated app_a (proxy auth disabled there).
            unauth = await client_a.get("/api/counts", headers={"Remote-User": "admin"})
            assert unauth.status == 401

            # Push subscribe via HTTP on app_a stays isolated from app_b and default sync.PUSH.
            sub_resp = await client_a.post(
                "/api/push/subscribe",
                json={
                    "subscription": {
                        "endpoint": "https://push.example/sub-a",
                        "keys": {"p256dh": "a" * 32, "auth": "b" * 16},
                    },
                    "label": "Device A",
                },
                headers={"X-DownStream": "1"},
                cookies=cookies_a,
            )
            assert sub_resp.status == 200, await sub_resp.text()
            assert (await sub_resp.json())["devices"] == 1
            assert len(coord_a.push().subscriptions()) == 1
            assert coord_b.push().subscriptions() == []
            assert sync.PUSH.subscriptions() == []

            # /api/counts and /api/busy report only each coordinator's approvals and authentications.
            counts_a = await (await client_a.get("/api/counts", cookies=cookies_a)).json()
            counts_b = await (await client_b.get("/api/counts", cookies=cookies_b)).json()
            assert counts_a["approvals"] == [{"run": "run-a", "service": "ATVP", "message": "Approve A"}]
            assert counts_b["approvals"] == [{"run": "run-b", "service": "NF", "message": "Approve B"}]

            busy_a = await (await client_a.get("/api/busy", cookies=cookies_a)).json()
            busy_b = await (await client_b.get("/api/busy", cookies=cookies_b)).json()
            assert busy_a["approvals"] == [{"run": "run-a", "service": "ATVP", "message": "Approve A"}]
            assert busy_a["authentication"] == [{"service": "ATVP", "observation": {"state": "waiting"}}]
            assert busy_b["approvals"] == [{"run": "run-b", "service": "NF", "message": "Approve B"}]
            assert busy_b["authentication"] == [{"service": "NF", "observation": {"state": "error"}}]
            assert sync.EpisodeRun.approvals() == []
            assert sync.EpisodeRun.authentications() == []

            # /api/leftovers and /api/leftovers/delete operate on coord_a's downloads only.
            left_a = await (await client_a.get("/api/leftovers", cookies=cookies_a)).json()
            left_b = await (await client_b.get("/api/leftovers", cookies=cookies_b)).json()
            assert [item["folder"] for item in left_a["items"]] == [folder_name]
            assert left_b["items"] == []

            del_left = await client_a.post(
                "/api/leftovers/delete",
                json={"folder": folder_name},
                headers={"X-DownStream": "1"},
                cookies=cookies_a,
            )
            assert del_left.status == 200, await del_left.text()
            assert not leftover_dir_a.exists()

    asyncio.run(exercise())


# ---- Per-coordinator auth, session revocation and account settings (Issue #160) ----


def test_two_isolated_apps_sign_in_revoke_and_change_account_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import hashlib
    import hmac

    from aiohttp.test_utils import TestClient, TestServer

    web = _reload_web(tmp_path / "default", monkeypatch)
    sync = web.sonarr_sync
    web.write_config({"auth": {"password": web.hash_password("default-pass"), "secret": "default-secret"}})
    default_before = web.read_config()["auth"]

    coord_a, app_a, cookies_a = _make_isolated_app_env(
        web,
        tmp_path / "auth_a",
        api_key="auth-a",
        service_tag="ATVP",
        tvdb_id=8001,
        title_id="show-auth-a",
        engine=FakeEngine(services=[{"tag": "ATVP"}]),
        password="pass-a-1234",
    )
    coord_b, app_b, cookies_b = _make_isolated_app_env(
        web,
        tmp_path / "auth_b",
        api_key="auth-b",
        service_tag="NF",
        tvdb_id=8002,
        title_id="show-auth-b",
        engine=FakeEngine(services=[{"tag": "NF"}]),
        password="pass-b-1234",
    )
    write = {"X-DownStream": "1"}

    def secret(coord) -> str:
        return coord.config_store.read_auth()["secret"]

    def signed_with(cookie: str, key: str) -> bool:
        _, signed, signature = web.read_session(cookie)
        return hmac.compare_digest(signature, hmac.new(key.encode(), signed.encode(), "sha256").hexdigest())

    async def subscribe(client, cookies, endpoint: str) -> None:
        resp = await client.post(
            "/api/push/subscribe",
            json={"subscription": {"endpoint": endpoint, "keys": {"p256dh": "a" * 32, "auth": "b" * 16}}},
            headers=write,
            cookies=cookies,
        )
        assert resp.status == 200, await resp.text()

    async def login(client, password: str):
        resp = await client.post("/api/login", json={"password": password}, headers=write)
        client.session.cookie_jar.clear()  # every request names its own cookie
        return resp

    async def logged_in(client, cookies) -> bool:
        return (await (await client.get("/api/session", cookies=cookies)).json())["logged_in"]

    async def exercise() -> None:
        async with TestClient(TestServer(app_a)) as client_a, TestClient(TestServer(app_b)) as client_b:
            # 1. Browser login checks and signs with each app's own password and secret.
            assert (await login(client_a, "pass-b-1234")).status == 401
            assert (await login(client_a, "default-pass")).status == 401
            resp = await login(client_a, "pass-a-1234")
            assert resp.status == 200, await resp.text()
            session_a = resp.cookies[web.SESSION_COOKIE].value
            assert signed_with(session_a, "secret-auth-a")
            assert not signed_with(session_a, "secret-auth-b")
            resp = await login(client_b, "pass-b-1234")
            assert resp.status == 200, await resp.text()
            session_b = resp.cookies[web.SESSION_COOKIE].value
            assert signed_with(session_b, "secret-auth-b")
            assert web.failed_logins == {}  # the default app's tries are untouched

            # 2. GET /api/session reads each app's own auth.
            assert await logged_in(client_a, {web.SESSION_COOKIE: session_a})
            assert not await logged_in(client_a, {web.SESSION_COOKIE: session_b})
            assert await logged_in(client_b, {web.SESSION_COOKIE: session_b})

            # 3. POST /api/logout revokes into A's own logged_out.json and drops A's push device only.
            await subscribe(client_a, cookies_a, "https://push.example/a")
            await subscribe(client_b, cookies_b, "https://push.example/b")
            resp = await client_a.post(
                "/api/logout",
                json={"endpoint": "https://push.example/a"},
                headers=write,
                cookies={web.SESSION_COOKIE: session_a},
            )
            assert resp.status == 200, await resp.text()
            signature_a = web.read_session(session_a)[2]
            assert signature_a in json.loads(coord_a.logged_out_file().read_text())
            assert not coord_b.logged_out_file().exists()
            assert not web.LOGGED_OUT_FILE.exists()
            assert not await logged_in(client_a, {web.SESSION_COOKIE: session_a})
            assert await logged_in(client_b, {web.SESSION_COOKIE: session_b})
            assert coord_a.push().subscriptions() == []
            assert len(coord_b.push().subscriptions()) == 1

            # 4. POST /api/logout-others rotates B's secret and clears B's push devices only.
            await subscribe(client_a, cookies_a, "https://push.example/a2")
            resp = await client_b.post("/api/logout-others", headers=write, cookies={web.SESSION_COOKIE: session_b})
            assert resp.status == 200, await resp.text()
            assert secret(coord_b) != "secret-auth-b"
            assert secret(coord_a) == "secret-auth-a"
            assert coord_b.push().subscriptions() == []
            assert len(coord_a.push().subscriptions()) == 1
            assert sync.PUSH.subscriptions() == []
            assert not await logged_in(client_b, {web.SESSION_COOKIE: session_b})
            session_b2 = resp.cookies[web.SESSION_COOKIE].value
            assert signed_with(session_b2, secret(coord_b))

            # 5. POST /api/password checks and changes A's password only.
            resp = await client_a.post(
                "/api/password", json={"current": "pass-b-1234", "new": "new-pass-a"}, headers=write, cookies=cookies_a
            )
            assert resp.status == 403
            resp = await client_a.post(
                "/api/password", json={"current": "pass-a-1234", "new": "new-pass-a"}, headers=write, cookies=cookies_a
            )
            assert resp.status == 200, await resp.text()
            assert web.password_ok("new-pass-a", coord_a.config_store.read_auth()["password"])
            assert web.password_ok("pass-b-1234", coord_b.config_store.read_auth()["password"])
            cookies_a2 = {web.SESSION_COOKIE: resp.cookies[web.SESSION_COOKIE].value}

            # 6. POST /api/api-key/* writes A's key only.
            resp = await client_a.post(
                "/api/api-key/new", json={"password": "new-pass-a"}, headers=write, cookies=cookies_a2
            )
            assert resp.status == 200, await resp.text()
            key = (await resp.json())["key"]
            assert coord_a.config_store.read_auth()["api_key"] == hashlib.sha256(key.encode()).hexdigest()
            assert coord_b.config_store.read_auth()["api_key"] == hashlib.sha256(b"auth-b").hexdigest()
            resp = await client_b.post("/api/api-key/delete", headers=write, cookies={web.SESSION_COOKIE: session_b2})
            assert resp.status == 200, await resp.text()
            assert "api_key" not in coord_b.config_store.read_auth()
            assert coord_a.config_store.read_auth()["api_key"] == hashlib.sha256(key.encode()).hexdigest()

            # 7. POST /api/language saves into B's config only.
            resp = await client_b.post(
                "/api/language", json={"language": "en"}, headers=write, cookies={web.SESSION_COOKIE: session_b2}
            )
            assert resp.status == 200, await resp.text()
            assert coord_b.config_store.read_copy()["settings"]["language"] == "en"
            assert "language" not in coord_a.config_store.read_copy()["settings"]

            # 8. A lost revocation list on A restarts A's sessions only.
            coord_a.logged_out_file().write_text("{")
            secret_b = secret(coord_b)
            resp = await login(client_a, "new-pass-a")
            assert resp.status == 200, await resp.text()
            assert secret(coord_a) not in ("secret-auth-a", "")
            assert json.loads(coord_a.logged_out_file().read_text()) == {}
            assert secret(coord_b) == secret_b
            assert signed_with(resp.cookies[web.SESSION_COOKIE].value, secret(coord_a))

            # 9. Wrong passwords lock out only the app they were tried on.
            for _ in range(web.LOGIN_TRIES):
                assert (await login(client_a, "wrong-password")).status == 401
            assert (await login(client_a, "new-pass-a")).status == 429
            assert (await login(client_b, "pass-b-1234")).status == 200
            assert web.failed_logins == {}

    asyncio.run(exercise())

    # The process-default app saw none of it.
    assert web.read_config()["auth"] == default_before
    assert not web.LOGGED_OUT_FILE.exists()
    assert "language" not in (web.read_config().get("settings") or {})


def test_session_setup_takes_environment_defaults_from_the_request_coordinator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from aiohttp.test_utils import TestClient, TestServer

    web = _reload_web(tmp_path / "default", monkeypatch)
    monkeypatch.setenv("TZ", "Australia/Melbourne")  # what the process-wide store reads
    root = tmp_path / "iso"
    store = ConfigStore(
        root / "config.yaml",
        data_dir=root,
        env_getter=lambda name: "Pacific/Auckland" if name == "TZ" else None,
    )
    coord = JobCoordinator(data_dir=root, config_store=store, engine=FakeEngine())
    app = web.build_app(coordinator=coord, register_loops=False)
    assert web.sonarr_sync.load_settings({})["timezone"] == "Australia/Melbourne"

    async def exercise() -> dict:
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/api/session")
            assert resp.status == 200
            return await resp.json()

    body = asyncio.run(exercise())
    assert body["configured"] is False
    assert body["setup"]["timezone"] == "Pacific/Auckland"


def test_an_isolated_coordinator_guards_its_config_and_logouts_with_its_own_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    web = _reload_web(tmp_path / "default", monkeypatch)
    coord = JobCoordinator(data_dir=tmp_path / "iso", engine=FakeEngine())

    assert coord.config_store.lock is not web.CONFIG_LOCK
    assert coord.logged_out_file() != web.LOGGED_OUT_FILE
    assert coord.logged_out_lock is not web.LOGGED_OUT_LOCK

    # Two logouts at once on the one app: each reads the list then writes it back, and must not drop the other's.
    auth = {"secret": "iso-secret"}
    first, second = web.session_value(auth), web.session_value(auth)
    both_read = threading.Barrier(2, timeout=0.5)
    real_read = web.read_json

    def read_then_wait(path, empty, strict=False, **kwargs):
        value = real_read(path, empty, strict=strict, **kwargs)
        if path == coord.logged_out_file():
            try:
                both_read.wait()  # the two reads before either write, if nothing keeps them apart
            except threading.BrokenBarrierError:
                pass
        return value

    monkeypatch.setattr(web, "read_json", read_then_wait)
    threads = [threading.Thread(target=web.forget_session, args=(v, coord)) for v in (first, second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    closed = real_read(coord.logged_out_file(), {})
    assert {first.rpartition(".")[2], second.rpartition(".")[2]} <= set(closed)
    assert not web.LOGGED_OUT_FILE.exists()


def test_coordinator_slot_reservations_and_worker_start_ownership(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    coord = JobCoordinator(data_dir=tmp_path, engine=FakeEngine(), capacity_limit=1)

    # claim_resume_slot releases on scope exit if not adopted, and reports capacity when full.
    status, slot = coord.claim_resume_slot("batch-a")
    assert status == "reserved" and slot is not None
    assert "batch-a" in coord.reserved_starts
    assert coord.claim_resume_slot("batch-a") == ("already_active", None)
    assert coord.claim_resume_slot("batch-b") == ("capacity", None)
    slot.release()
    assert "batch-a" not in coord.reserved_starts

    # start_sync_worker adopts the reservation and releases it when the thread fails to start or finishes.
    status, slot = coord.claim_resume_slot("batch-a")
    assert status == "reserved" and slot is not None
    real_thread = threading.Thread

    class FailingThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr("downstream.web.coordinator.threading.Thread", FailingThread)
    with slot, pytest.raises(RuntimeError, match="can't start"):
        coord.start_sync_worker("batch-a", lambda: None, reservation=slot)
    assert "batch-a" not in coord.reserved_starts

    monkeypatch.setattr("downstream.web.coordinator.threading.Thread", real_thread)
    launch_slot = coord.claim_launch_slot("batch-b")
    assert launch_slot is not None
    entered = threading.Event()
    release_run = threading.Event()

    def target() -> None:
        entered.set()
        assert release_run.wait(5)

    with launch_slot:
        thread = coord.start_sync_worker("batch-b", target, reservation=launch_slot)
        assert entered.wait(5)
        assert "batch-b" in coord.reserved_starts
    # Leaving launch_slot context after adoption does not clear reserved_starts while worker is starting.
    assert "batch-b" in coord.reserved_starts
    release_run.set()
    thread.join(5)
    assert "batch-b" not in coord.reserved_starts

    # start_direct_worker rolls back worker/slot state when thread creation fails and deduplicates active workers.
    req = jobs.DirectDownloadRequest("NF", "title-1", (jobs.DirectItemRequest("item-1", None, "Film"),))
    batch = coord.job_store().admit(req.to_normalized_request(tmp_path)).job_id
    worker = {"kind": "direct", "episodes": [], "stubs": {}, "closed": False}

    monkeypatch.setattr("downstream.web.coordinator.threading.Thread", FailingThread)
    with pytest.raises(RuntimeError, match="can't start"):
        coord.start_direct_worker(batch, worker, lambda: None)
    assert batch not in coord.running_jobs
    assert batch not in coord.batch_jobs
    assert batch not in coord.reserved_starts

    monkeypatch.setattr("downstream.web.coordinator.threading.Thread", real_thread)
    direct_entered = threading.Event()
    direct_release = threading.Event()

    def direct_target() -> None:
        direct_entered.set()
        assert direct_release.wait(5)
        with coord.jobs_lock:
            coord.unregister_direct_worker(batch)

    direct_thread = coord.start_direct_worker(batch, worker, direct_target)
    assert direct_thread is not None
    assert direct_entered.wait(5)
    assert coord.start_direct_worker(batch, worker, direct_target) is None
    direct_release.set()
    direct_thread.join(5)
    assert batch not in coord.running_jobs
    assert batch not in coord.batch_jobs
    status, slot = coord.claim_resume_slot(batch)
    assert status == "reserved" and slot is not None
    slot.release()


def test_start_sync_worker_cleanup_does_not_clear_newer_reservation(tmp_path: Path):
    coord = JobCoordinator(data_dir=tmp_path, engine=FakeEngine(), capacity_limit=2)
    batch = "batch-race"
    first_slot = coord.claim_launch_slot(batch)
    assert first_slot is not None

    worker_unregistered = threading.Event()
    allow_exit = threading.Event()

    def target() -> None:
        worker = {"kind": "manual", "episodes": [], "stubs": {}, "closed": False}
        coord.register_batch_worker(batch, worker)
        coord.unregister_batch_worker(batch, worker)
        worker_unregistered.set()
        assert allow_exit.wait(5)

    with first_slot:
        thread = coord.start_sync_worker(batch, target, reservation=first_slot)

    assert worker_unregistered.wait(5)
    second_slot = coord.claim_launch_slot(batch)
    assert second_slot is not None
    assert batch in coord.reserved_starts

    allow_exit.set()
    thread.join(5)
    assert batch in coord.reserved_starts
    second_slot.release()
    assert batch not in coord.reserved_starts


def test_thread_constructor_failure_and_audio_handoff_handle_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from downstream.web.coordinator import AudioPass

    coord = JobCoordinator(data_dir=tmp_path, engine=FakeEngine(), capacity_limit=2)

    class BrokenThreadInit:
        def __init__(self, *args, **kwargs):
            raise ValueError("thread init failed")

    # Sync and direct worker launchers roll back when Thread() construction itself raises.
    status, slot = coord.claim_resume_slot("batch-init")
    assert status == "reserved" and slot is not None
    with monkeypatch.context() as patch:
        patch.setattr("downstream.web.coordinator.threading.Thread", BrokenThreadInit)
        with slot, pytest.raises(ValueError, match="thread init failed"):
            coord.start_sync_worker("batch-init", lambda: None, reservation=slot)
        assert "batch-init" not in coord.reserved_starts

        req = jobs.DirectDownloadRequest("NF", "title-init", (jobs.DirectItemRequest("item-1", None, "Film"),))
        direct_batch = coord.job_store().admit(req.to_normalized_request(tmp_path)).job_id
        worker = {"kind": "direct", "episodes": [], "stubs": {}, "closed": False}
        with pytest.raises(ValueError, match="thread init failed"):
            coord.start_direct_worker(direct_batch, worker, lambda: None)
        assert direct_batch not in coord.running_jobs
        assert direct_batch not in coord.batch_jobs
        assert direct_batch not in coord.reserved_starts

    # Audio handoff returns a scoped reservation handle whose late release preserves a newer reservation.
    audio = AudioPass(lambda: None)
    with coord.jobs_lock:
        coord.register_audio_pass("batch-audio", audio)
        handoff_slot = coord.release_audio_pass("batch-audio", audio, handoff=True)
    assert handoff_slot is not None and "batch-audio" in coord.reserved_starts
    with handoff_slot:
        handoff_slot.release()
        newer_slot = coord.claim_launch_slot("batch-audio")
        assert newer_slot is not None
        coord.release_reserved_start("batch-audio")
    assert "batch-audio" in coord.reserved_starts
    newer_slot.release()
    assert "batch-audio" not in coord.reserved_starts

    # Stale reservation handle is rejected before launching sync, direct, or audio workers, preserving slot2.
    slot1 = coord.claim_launch_slot("batch-stale")
    assert slot1 is not None
    slot1.release()
    slot2 = coord.claim_launch_slot("batch-stale")
    assert slot2 is not None and "batch-stale" in coord.reserved_starts

    assert coord.has_worker_or_reservation("batch-stale", allow_reserved=slot1) is True
    assert coord.has_worker_or_reservation("batch-stale", allow_reserved=slot2) is False
    ran = []
    assert coord.start_sync_worker("batch-stale", lambda: ran.append(1), reservation=slot1) is None
    assert ran == []
    assert (
        coord.start_direct_worker(
            "batch-stale",
            {"kind": "direct", "episodes": [], "stubs": {}, "closed": False},
            lambda: None,
            reservation=slot1,
        )
        is None
    )
    stale_audio = AudioPass(lambda: None)
    with coord.jobs_lock:
        assert coord.register_audio_pass("batch-stale", stale_audio, reservation=slot1) is False
    # Handleless launchers and legacy release_reserved_start also preserve an active handle-owned reservation.
    assert coord.start_sync_worker("batch-stale", lambda: ran.append(1)) is None
    assert ran == []
    assert (
        coord.start_direct_worker(
            "batch-stale",
            {"kind": "direct", "episodes": [], "stubs": {}, "closed": False},
            lambda: None,
        )
        is None
    )
    with coord.jobs_lock:
        assert coord.register_audio_pass("batch-stale", stale_audio) is False
    coord.release_reserved_start("batch-stale")
    assert "batch-stale" not in coord.running_jobs
    assert "batch-stale" not in coord.audio_passes
    assert "batch-stale" in coord.reserved_starts
    chained_entered = threading.Event()
    chained = coord.start_sync_worker("batch-stale", lambda: chained_entered.set(), adopt_reservation=False)
    assert chained is not None
    chained.join(5)
    assert chained_entered.is_set()
    assert "batch-stale" in coord.reserved_starts
    slot2.release()
    assert "batch-stale" not in coord.reserved_starts
    assert coord.reserve_start("batch-legacy") is True
    coord.release_reserved_start("batch-legacy")
    assert "batch-legacy" not in coord.reserved_starts


def test_clean_leftovers_acquires_episode_lock_and_uses_coordinator_sonarrs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import os
    import yaml

    from downstream.web import sync

    dl = tmp_path / "downloads"
    dl.mkdir()
    locked_dir = dl / "downloader-111-S01E01"
    unlocked_dir = dl / "downloader-111-S01E02"
    hand_dir = dl / "downloader-4k-111-S01E03"
    now = 2_000_000_000.0
    stale_mtime = now - 20 * 86400
    for d in (locked_dir, unlocked_dir, hand_dir):
        d.mkdir()
        video = d / "Show.mkv"
        video.write_bytes(b"video")
        os.utime(video, (stale_mtime, stale_mtime))

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "settings": {
                    "downloads": str(dl),
                    "leftovers_days": 14,
                    "sonarrs": [{"name": "4k", "url": "http://4k:8989", "api_key": "k", "download_only": True}],
                },
                "series": {111: {"service": "NF"}},
            }
        ),
        encoding="utf8",
    )
    coord = JobCoordinator(
        data_dir=tmp_path, config_store=ConfigStore(cfg_path, data_dir=tmp_path), engine=FakeEngine()
    )

    # Simulate a download/import acquiring episode_lock after leftovers() already scanned the directory.
    real_leftovers = sync.leftovers

    def leftovers_then_lock():
        items = real_leftovers()
        coord.busy_episodes.add(locked_dir.name)
        return items

    monkeypatch.setattr(sync, "leftovers", leftovers_then_lock)

    with sync.on_coordinator(coord):
        assert sync.waits_for_hand(111, coord.config_store.read_copy(), "4k") is True
        gone = sync.clean_leftovers(now=now)

    assert gone == ["downloader-111-S01E02"]
    assert locked_dir.exists(), "clean_leftovers deleted an episode folder held by episode_lock"
    assert hand_dir.exists(), "clean_leftovers deleted a folder owned by a coordinator download_only Sonarr"
    assert not unlocked_dir.exists()

    # A folder whose video was replaced with a fresh download after leftovers() scanned it must NOT be deleted.
    refreshed_dir = dl / "downloader-111-S01E04"
    refreshed_dir.mkdir()
    refreshed_video = refreshed_dir / "Show.mkv"
    refreshed_video.write_bytes(b"old")
    os.utime(refreshed_video, (stale_mtime, stale_mtime))

    def leftovers_then_refresh():
        items = real_leftovers()
        refreshed_video.write_bytes(b"fresh")
        os.utime(refreshed_video, (now, now))
        return items

    monkeypatch.setattr(sync, "leftovers", leftovers_then_refresh)
    with sync.on_coordinator(coord):
        assert sync.clean_leftovers(now=now) == []
    assert refreshed_dir.exists(), "clean_leftovers deleted a freshly rewritten episode folder"

    # Malformed settings.sonarrs (mapping instead of list) or corrupt settings section must skip cleanup, never delete.
    monkeypatch.setattr(sync, "leftovers", real_leftovers)
    stale_dir = dl / "downloader-anime-111-S01E05"
    stale_dir.mkdir()
    stale_video = stale_dir / "Show.mkv"
    stale_video.write_bytes(b"kept")
    os.utime(stale_video, (stale_mtime, stale_mtime))
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "settings": {
                    "downloads": str(dl),
                    "leftovers_days": 14,
                    "sonarrs": {"anime": {"url": "http://anime:8989", "api_key": "k", "download_only": True}},
                },
                "series": {111: {"service": "NF"}},
            }
        ),
        encoding="utf8",
    )
    os.utime(cfg_path, (time.time() + 10, time.time() + 10))
    with sync.on_coordinator(coord):
        assert sync.clean_leftovers(now=now) == []
    assert stale_dir.exists(), "clean_leftovers deleted videos when settings.sonarrs had wrong shape"

    cfg_path.write_text("settings: oops\n", encoding="utf8")
    os.utime(cfg_path, (time.time() + 12, time.time() + 12))
    with sync.on_coordinator(coord):
        assert sync.clean_leftovers(now=now) == []
    assert stale_dir.exists(), "clean_leftovers deleted videos when config.yaml had load_error"


def test_test_sonarr_rejects_embedded_credentials_in_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from aiohttp.test_utils import TestClient, TestServer

    web = _reload_web(tmp_path / "default", monkeypatch)
    coord = JobCoordinator(data_dir=tmp_path / "iso", engine=FakeEngine())
    app = web.build_app(coordinator=coord, register_loops=False)

    async def exercise():
        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/api/sonarr/test",
                json={
                    "setup_code": web.SETUP_CODE,
                    "sonarr_url": "http://user:secret@sonarr.local:8989",
                    "sonarr_api_key": "k",
                },
                headers={"X-DownStream": "1"},
            )
            return resp.status, await resp.text()

    status, body = asyncio.run(exercise())
    assert status == 400
    assert "user name or password" in body
    assert "secret" not in body

    app_ipv6 = web.build_app(coordinator=coord, register_loops=False)

    async def exercise_bad_ipv6():
        async with TestClient(TestServer(app_ipv6)) as client:
            resp = await client.post(
                "/api/sonarr/test",
                json={
                    "setup_code": web.SETUP_CODE,
                    "sonarr_url": "http://[::1/",
                    "sonarr_api_key": "k",
                },
                headers={"X-DownStream": "1"},
            )
            return resp.status

    assert asyncio.run(exercise_bad_ipv6()) == 400


def test_config_store_recovers_from_malformed_yaml_and_invalid_field_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from aiohttp.test_utils import TestClient, TestServer

    from downstream.web.config_store import ConfigCorruptError

    web = _reload_web(tmp_path / "default", monkeypatch)
    root = tmp_path / "iso"
    root.mkdir()
    cfg_path = root / "config.yaml"
    cfg_path.write_text(
        "auth:\n  password: " + web.hash_password("correct-horse") + "\n  secret: s1\nsettings:\n  auto_days: 7\n",
        encoding="utf8",
    )
    store = ConfigStore(cfg_path, data_dir=root)
    coord = JobCoordinator(data_dir=root, config_store=store, engine=FakeEngine())
    app = web.build_app(coordinator=coord, register_loops=False)

    # Prime the store with valid auth.
    assert store.read_auth()["secret"] == "s1"

    # Break config.yaml with a YAML syntax error: middleware must NOT 500, auth stays enforced, and write refuses to wipe it.
    cfg_path.write_text("auth: [unclosed\n  bad: : yaml", encoding="utf8")
    os.utime(cfg_path, (time.time() + 2, time.time() + 2))

    async def exercise():
        async with TestClient(TestServer(app)) as client:
            sess = await client.get("/api/session")
            prot = await client.get("/api/config")
            assert sess.status == 200
            assert (await sess.json())["configured"] is True
            assert prot.status == 401
            with pytest.raises(ConfigCorruptError):
                store.write({"auth": {}, "settings": {}})

            # PyYAML ValueError (e.g. invalid date or !!int tag) is also caught non-fatally.
            cfg_path.write_text("settings:\n  timezone: 2026-02-30\n  auto_days: !!int abc\n", encoding="utf8")
            os.utime(cfg_path, (time.time() + 3, time.time() + 3))
            assert (await client.get("/api/session")).status == 200
            assert (await client.get("/api/config")).status == 401

            # Invalid field types (including proxy_auth_header list, non-str auth.secret, non-list sonarrs) stay non-fatal.
            cfg_path.write_text(
                "auth:\n  password: "
                + web.hash_password("correct-horse")
                + "\n  secret: 12345\n"
                + "settings:\n"
                + "  proxy_auth_from: 127.0.0.1/32\n"
                + "  proxy_auth_header: [Remote-User]\n"
                + "  late_warning_hours: bogus\n"
                + "  auto_days: inf\n"
                + "  history_keep: nope\n"
                + "  history_days: true\n"
                + "  timezone: Not/A_Zone\n"
                + "  sonarrs: 5\n",
                encoding="utf8",
            )
            os.utime(cfg_path, (time.time() + 4, time.time() + 4))

            sess2 = await client.get("/api/session", cookies={web.SESSION_COOKIE: "9999999999.nonce.sig"})
            prot2 = await client.get("/api/config", cookies={web.SESSION_COOKIE: "9999999999.nonce.sig"})
            assert sess2.status == 200
            assert (await sess2.json())["configured"] is True
            assert prot2.status == 401

            # External reload hook also survives non-list sonarrs.
            web.sonarr_sync._on_config_changed(store.read_copy())

            # Non-ASCII auth.api_key in config must never raise TypeError in /api/v1/ auth.
            cfg_path.write_text(
                "auth:\n  password: " + web.hash_password("correct-horse") + "\n  secret: 12345\n  api_key: café-key\n",
                encoding="utf8",
            )
            os.utime(cfg_path, (time.time() + 5, time.time() + 5))
            assert (await client.get("/api/v1/status", headers={"X-Api-Key": "anything"})).status == 401

            # Valid login with non-string auth.secret regenerates a valid secret instead of 500.
            login_ok = await client.post(
                "/api/login",
                json={"password": "correct-horse"},
                headers={"X-DownStream": "1"},
            )
            assert login_ok.status == 200
            assert isinstance(store.read_auth()["secret"], str)

            # While config.yaml on disk is malformed, write endpoints return 503 instead of 500 or overwriting.
            cfg_path.write_text("auth: [broken", encoding="utf8")
            os.utime(cfg_path, (time.time() + 6, time.time() + 6))
            save_resp = await client.post("/api/logout-others", json={}, headers={"X-DownStream": "1"})
            assert save_resp.status == 503
            assert "Refusing to overwrite" in await save_resp.text()

    asyncio.run(exercise())
    assert isinstance(store.read_auth()["secret"], str)
    snap = store.settings_snapshot()
    assert snap.auto_days == 14.0
    assert snap.runs_keep == 300
    assert snap.runs_max_days == 60
    assert snap.sonarrs == {}

    # Cold-start malformed YAML reports config_error on /api/session and refuses setup & login (503) instead of overwriting.
    cold_root = tmp_path / "cold_iso"
    cold_root.mkdir()
    cold_path = cold_root / "config.yaml"
    cold_path.write_text("settings: [\nunclosed", encoding="utf8")
    cold_reloads: list[dict] = []
    cold_store = ConfigStore(cold_path, data_dir=cold_root, on_external_reload=cold_reloads.append)
    cold_coord = JobCoordinator(data_dir=cold_root, config_store=cold_store, engine=FakeEngine())
    cold_app = web.build_app(coordinator=cold_coord, register_loops=False)

    async def exercise_cold():
        async with TestClient(TestServer(cold_app)) as client:
            sess = await client.get("/api/session")
            assert sess.status == 200
            body = await sess.json()
            assert body["config_error"] is True
            assert body["configured"] is True
            setup_resp = await client.post(
                "/api/setup/found",
                json={"setup_code": web.SETUP_CODE},
                headers={"X-DownStream": "1"},
            )
            assert setup_resp.status == 503
            login_resp = await client.post(
                "/api/login",
                json={"password": "anything"},
                headers={"X-DownStream": "1"},
            )
            assert login_resp.status == 503

    asyncio.run(exercise_cold())
    with pytest.raises(ConfigCorruptError):
        cold_store.write({"auth": {}, "settings": {}})
    # Repairing the cold-start malformed file must dispatch on_external_reload so runtime settings update.
    cold_path.write_text("settings:\n  auto_days: 9\n", encoding="utf8")
    os.utime(cold_path, (time.time() + 14, time.time() + 14))
    assert cold_store.read_copy()["settings"]["auto_days"] == 9
    assert len(cold_reloads) == 1
    assert cold_reloads[0]["settings"]["auto_days"] == 9

    # Wrong-typed top-level sections normalize safely on read, surface load_error, refuse setup (503), and refuse write.
    bad_shape_root = tmp_path / "bad_shape_iso"
    bad_shape_root.mkdir()
    bad_shape_path = bad_shape_root / "config.yaml"
    bad_shape_path.write_text("auth: oops\nsettings: 123\nhidden_series: nope\n", encoding="utf8")
    bad_shape_store = ConfigStore(bad_shape_path, data_dir=bad_shape_root)
    assert bad_shape_store.read_auth() == {}
    assert bad_shape_store.load_error is not None
    norm = bad_shape_store.read_normalized()
    assert norm["auth"] == {}
    assert norm["settings"] == {}
    assert norm["hidden_series"] == []
    with pytest.raises(ConfigCorruptError):
        bad_shape_store.write({"auth": {}, "settings": {}})

    # Transient OSError refuses destructive writes while unreadable, then recovers immediately once chmod restores read.
    if os.name != "nt" and os.geteuid() != 0:
        perm_path = tmp_path / "perm.yaml"
        perm_path.write_text("auth:\n  secret: ok\n", encoding="utf8")
        perm_store = ConfigStore(perm_path, data_dir=tmp_path)
        perm_path.chmod(0o000)
        try:
            assert perm_store.read_auth() == {}
            assert perm_store.load_error is not None
            with pytest.raises(ConfigCorruptError):
                perm_store.write({"auth": {}, "settings": {}})
            perm_path.chmod(0o600)
            assert perm_store.read_auth()["secret"] == "ok"
            assert perm_store.load_error is None
            perm_store.write({"auth": {"secret": "ok2"}, "settings": {}})
            assert perm_store.read_auth()["secret"] == "ok2"
        finally:
            perm_path.chmod(0o600)


def test_config_store_resolves_legacy_env_aliases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from downstream.migration import LEGACY_ENV_ALIASES

    dl_alias = LEGACY_ENV_ALIASES["DOWNSTREAM_DOWNLOADS"][0]
    cfg_alias = LEGACY_ENV_ALIASES["DOWNSTREAM_CONFIG_DIR"][-1]
    tmp_alias = LEGACY_ENV_ALIASES["DOWNSTREAM_TEMP_DIR"][0]
    for canonical in ("DOWNSTREAM_DOWNLOADS", "DOWNSTREAM_CONFIG_DIR", "DOWNSTREAM_TEMP_DIR"):
        monkeypatch.delenv(canonical, raising=False)
        for alias in LEGACY_ENV_ALIASES[canonical]:
            monkeypatch.delenv(alias, raising=False)

    monkeypatch.setenv(dl_alias, "/legacy/dl")
    monkeypatch.setenv(cfg_alias, "/legacy/cfg")
    monkeypatch.setenv(tmp_alias, "/legacy/tmp")

    store = ConfigStore(tmp_path / "config.yaml", data_dir=tmp_path)
    loaded = store.load_settings({})
    assert loaded["downloader_downloads"] == "/legacy/dl"
    assert loaded["downloader_config_dir"] == "/legacy/cfg"
    assert loaded["downloader_temp_dir"] == "/legacy/tmp"

    # Canonical DOWNSTREAM_* takes precedence over legacy aliases.
    monkeypatch.setenv("DOWNSTREAM_DOWNLOADS", "/canonical/dl")
    loaded2 = store.load_settings({})
    assert loaded2["downloader_downloads"] == "/canonical/dl"


def test_setup_paths_rate_limit_wrong_setup_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from aiohttp.test_utils import TestClient, TestServer

    web = _reload_web(tmp_path / "default", monkeypatch)
    coord = JobCoordinator(data_dir=tmp_path / "iso", engine=FakeEngine())
    app = web.build_app(coordinator=coord, register_loops=False)
    headers = {"X-DownStream": "1"}

    async def exercise():
        async with TestClient(TestServer(app)) as client:
            paths = [
                "/api/setup/found",
                "/api/setup/backups",
                "/api/setup",
                "/api/sonarr/test",
                "/api/downloader/test",
            ]
            for i in range(web.LOGIN_TRIES):
                resp = await client.post(paths[i % len(paths)], json={"setup_code": f"wrong-{i}"}, headers=headers)
                assert resp.status == 403
            # Next attempt hits 429 even with the valid setup code.
            blocked = await client.post("/api/setup/found", json={"setup_code": web.SETUP_CODE}, headers=headers)
            assert blocked.status == 429
            assert web.failed_logins == {}  # isolated to coord, not global

    asyncio.run(exercise())


def test_clear_cache_and_answer_remote_login_redact_engine_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web = _reload_web(tmp_path / "default", monkeypatch)
    secret_msg = "failed https://alice:topsecret@api.example/x?token=tok123"

    class FailingCatalogue:
        async def list_services(self):
            raise web.EngineError("INTERNAL_ERROR", secret_msg)

    class FailingAuth:
        async def submit_relay_login_input(self, login: str, answer: str):
            raise web.EngineError("INTERNAL_ERROR", secret_msg)

    fake_engine = SimpleNamespace(catalogue=FailingCatalogue(), auth=FailingAuth())
    monkeypatch.setattr(web, "_engine", lambda request: fake_engine)

    async def make_req(match_info: dict, body: dict | None = None):
        async def _json():
            return body or {}

        return SimpleNamespace(match_info=match_info, json=_json, app={})

    async def exercise():
        req1 = await make_req({"tag": "EXAMPLE"})
        with pytest.raises(web.web.HTTPBadGateway) as exc1:
            await web.clear_cache_of(req1)
        assert "topsecret" not in exc1.value.text
        assert "tok123" not in exc1.value.text

        req2 = await make_req({"login": "l1"}, {"response": "123456"})
        with pytest.raises(web.web.HTTPBadGateway) as exc2:
            await web.answer_remote_login(req2)
        assert "topsecret" not in exc2.value.text
        assert "tok123" not in exc2.value.text

    asyncio.run(exercise())


def test_coordinator_resolve_engine_and_resolve_async_engine_unified(tmp_path: Path):
    """Single JobCoordinator engine-resolution API covers built-in, serve fallback, overrides, bindings, and errors."""
    from downstream.downloader.core.api.errors import EngineError
    from downstream.downloader.core.remote_protocol import APIErrorCode

    builtin = FakeEngine(services=[{"tag": "RTLP", "cli_params": []}])
    worker_eu = FakeEngine(services=[{"tag": "RTLP", "cli_params": []}])
    fallback_eng = FakeEngine(services=[{"tag": "ALT", "cli_params": []}])
    coord = JobCoordinator(data_dir=tmp_path, engine=builtin)
    coord.config_store.write(
        {
            "settings": {
                "workers": [
                    {"name": "EU-Worker", "url": "http://eu.example:8788", "api_key": "k-eu"},
                    {"name": "Disabled-Worker", "url": "http://off.example:8788", "api_key": "k-off", "enabled": False},
                ]
            }
        }
    )

    # Built-in names and unconfigured "serve" fallback resolve to coordinator's own engine.
    for name in ("", "   ", "serve"):
        assert coord.is_builtin_backend(name) is True
        assert coord.resolve_engine(name) is coord.engine
        assert coord.resolve_async_engine(name) is builtin
        assert coord.resolve_async_engine(name, fallback_engine=fallback_eng) is fallback_eng

    # Worker lookup is case-insensitive and uses worker overrides cleanly without external _worker_overrides access.
    assert coord.is_builtin_backend("eu-worker") is False
    coord.set_worker_engine("EU-Worker", worker_eu)
    assert coord.resolve_engine("eu-worker").async_engine is worker_eu
    assert coord.resolve_async_engine("eu-worker") is worker_eu

    # Attempt bindings take precedence when job_id is supplied.
    bound_eng = FakeEngine()
    coord.bind_attempt("job-bound-1", "eu-worker", bound_eng.sync())
    assert coord.resolve_engine("eu-worker", job_id="job-bound-1").async_engine is bound_eng
    assert coord.resolve_async_engine("eu-worker", job_id="job-bound-1") is bound_eng

    # Unconfigured worker error codes: NOT_FOUND by default, SERVICE_UNAVAILABLE when allow_cached=True.
    with pytest.raises(EngineError) as exc_not_found:
        coord.resolve_engine("missing-worker")
    assert exc_not_found.value.code == APIErrorCode.NOT_FOUND

    with pytest.raises(EngineError) as exc_cached:
        coord.resolve_engine("missing-worker", allow_cached=True)
    assert exc_cached.value.code == APIErrorCode.SERVICE_UNAVAILABLE


def test_async_ui_downloader_routes_await_engine_directly_without_bridge_hop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """High-frequency UI downloader routes await async Engine directly with zero LoopBridge/_run_ui_sync bounces."""
    from aiohttp.test_utils import TestClient, TestServer

    from downstream.downloader.core.engine import EngineConfig, EnginePaths, FakeEngine, HealthInfo, LoopBridge
    from downstream.web import web

    cookies_dir = tmp_path / "cookies"
    cdm_dir = tmp_path / "cdm"
    cookies_dir.mkdir()
    cdm_dir.mkdir()
    fake = FakeEngine(
        health=HealthInfo(status="ok", version="1.2.3"),
        services=[{"tag": "RTLP", "name": "RTL+", "cli_params": [], "domains": ["rtlplus.de"]}],
        paths=EnginePaths(
            config=tmp_path / "downstream.yaml",
            cookies=cookies_dir,
            cache=tmp_path / "cache",
            temp=tmp_path / "temp",
            downloads=tmp_path / "dl",
            wvds=cdm_dir,
            prds=cdm_dir,
        ),
        config=EngineConfig(dl={}, cdm={"default": "local_wvd"}, remote_services=[]),
    )
    coord = JobCoordinator(data_dir=tmp_path / "iso", engine=fake)
    coord.config_store.write(
        {
            "auth": {"password": web.hash_password("secret-pass"), "secret": "direct-await-secret"},
            "settings": {"country": "AU"},
            "series": {},
        }
    )
    app = web.build_app(coordinator=coord, register_loops=False)
    cookie_val = web.session_value({"secret": "direct-await-secret"})
    cookies = {web.SESSION_COOKIE: cookie_val}
    headers = {"X-DownStream": "1"}

    def forbid_bridge(*_args, **_kwargs):
        raise AssertionError("UI route must await async Engine directly instead of bouncing through SyncEngine")

    async def exercise() -> None:
        async with TestClient(TestServer(app)) as client:
            monkeypatch.setattr(LoopBridge, "run", forbid_bridge)
            monkeypatch.setattr(web, "_run_ui_sync", forbid_bridge)
            r_status = await client.get("/api/status?full=1", cookies=cookies)
            assert r_status.status == 200
            status_body = await r_status.json()
            assert status_body["downloader"]["ok"] is True
            assert status_body["downloader"]["version"] == "1.2.3"
            assert status_body["downloader"]["services"] == 1
            assert "RTLP" in status_body["authentication_methods"]

            r_opts = await client.get("/api/services/RTLP", cookies=cookies)
            assert r_opts.status == 200
            opts_body = await r_opts.json()
            assert isinstance(opts_body, list)

            r_cache = await client.post("/api/downloader/cache/RTLP/clear", headers=headers, cookies=cookies)
            assert r_cache.status == 200
            assert (await r_cache.json())["freed_bytes"] == 0

            r_cookies = await client.get("/api/cookies", cookies=cookies)
            assert r_cookies.status == 200
            assert "files" in await r_cookies.json()

            r_cdm = await client.get("/api/cdm", cookies=cookies)
            assert r_cdm.status == 200
            cdm_body = await r_cdm.json()
            assert "local" in cdm_body or "devices" in cdm_body or "wvds" in cdm_body

            r_routes = await client.get("/api/cdm/routes", cookies=cookies)
            assert r_routes.status == 200
            assert isinstance(await r_routes.json(), dict)

            r_busy = await client.get("/api/busy", cookies=cookies)
            assert r_busy.status == 200
            assert (await r_busy.json())["running"] == 0

            r_restart = await client.post("/api/downloader/restart", headers=headers, cookies=cookies)
            assert r_restart.status == 200
            assert (await r_restart.json())["ok"] is True

    asyncio.run(exercise())


def test_build_app_isolated_coordinators_without_reload_or_global_engine_mutation(tmp_path: Path):
    """Isolated JobCoordinators mount via build_app/create_app without importlib.reload or mutating default engine."""
    from aiohttp.test_utils import TestClient, TestServer

    from downstream.downloader.core.engine import HealthInfo, get_default_engine
    from downstream.web import web

    before_default = get_default_engine()
    eng_a = FakeEngine(
        health=HealthInfo(status="ok", version="a-1.0"),
        services=[{"tag": "SVCA", "cli_params": []}],
    )
    eng_b = FakeEngine(
        health=HealthInfo(status="ok", version="b-2.0"),
        services=[{"tag": "SVCB", "cli_params": []}],
    )
    coord_a = JobCoordinator(data_dir=tmp_path / "a", engine=eng_a)
    coord_b = JobCoordinator(data_dir=tmp_path / "b", engine=eng_b)
    for coord, secret in ((coord_a, "sec-a"), (coord_b, "sec-b")):
        coord.config_store.write(
            {
                "auth": {"password": web.hash_password("pass-1234"), "secret": secret},
                "settings": {"country": "AU"},
                "series": {},
            }
        )

    app_a = web.build_app(coordinator=coord_a, register_loops=False)
    app_b = web.build_app(coordinator=coord_b, register_loops=False)

    # Process-default engine was not overwritten by building isolated apps.
    assert get_default_engine() is before_default
    assert app_a["_coordinator"] is coord_a and app_a["engine"] is eng_a
    assert app_b["_coordinator"] is coord_b and app_b["engine"] is eng_b

    async def exercise() -> None:
        async with (
            TestClient(TestServer(app_a)) as client_a,
            TestClient(TestServer(app_b)) as client_b,
        ):
            ra = await client_a.get(
                "/api/status?full=1", cookies={web.SESSION_COOKIE: web.session_value({"secret": "sec-a"})}
            )
            rb = await client_b.get(
                "/api/status?full=1", cookies={web.SESSION_COOKIE: web.session_value({"secret": "sec-b"})}
            )
            assert ra.status == 200 and rb.status == 200
            ba, bb = await ra.json(), await rb.json()
            assert ba["downloader"]["version"] == "a-1.0" and "SVCA" in ba["authentication_methods"]
            assert bb["downloader"]["version"] == "b-2.0" and "SVCB" in bb["authentication_methods"]
            assert "SVCB" not in ba["authentication_methods"] and "SVCA" not in bb["authentication_methods"]

    asyncio.run(exercise())


def test_default_coordinator_settings_snapshot_never_tears_under_concurrent_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Default COORDINATOR.settings_snapshot() stays atomic while apply_settings() rebinds globals."""
    web = _reload_web(tmp_path, monkeypatch)
    sync = web.sonarr_sync
    stop = threading.Event()
    torn: list[tuple[str, str]] = []
    cfg_a = sync.load_settings({"settings": {"sonarr_url": "http://sonarr-a.test", "sonarr_api_key": "key-a"}})
    cfg_b = sync.load_settings({"settings": {"sonarr_url": "http://sonarr-b.test", "sonarr_api_key": "key-b"}})
    sync.apply_settings(cfg_a)

    def writer() -> None:
        for i in range(400):
            sync.apply_settings(cfg_a if i % 2 == 0 else cfg_b)
        stop.set()

    def reader() -> None:
        while not stop.is_set():
            snap = sync.COORDINATOR.settings_snapshot()
            pair = (snap.sonarr_url, snap.sonarr_headers.get("X-Api-Key", ""))
            if pair not in (("http://sonarr-a.test", "key-a"), ("http://sonarr-b.test", "key-b")):
                torn.append(pair)

    threads = [threading.Thread(target=writer), threading.Thread(target=reader), threading.Thread(target=reader)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert torn == []


def test_isolated_app_config_writes_and_series_search_stay_isolated(tmp_path: Path):
    """Config writes (/api/hidden, /api/config) and /api/series/search on an isolated app never touch default state."""
    from aiohttp.test_utils import TestClient, TestServer

    from downstream.downloader.core.engine import EngineConfig, FakeEngine, HealthInfo
    from downstream.web import sync, web

    seen_search_options: list[dict] = []
    iso_eng = FakeEngine(
        health=HealthInfo(status="ok", version="iso-1.0"),
        services=[{"tag": "RTLP", "cli_params": []}],
        config=EngineConfig(dl={"RTLP": {"profile": "iso-profile"}}, cdm={}),
        search_results={("RTLP", "Show"): [{"id": "iso-show-1", "title": "Show"}]},
    )
    orig_search = iso_eng.catalogue.search

    async def record_search(service: str, query: str, *, options=None):
        seen_search_options.append(dict(options or {}))
        return await orig_search(service, query, options=options)

    iso_eng.catalogue.search = record_search  # type: ignore[method-assign]

    coord = JobCoordinator(data_dir=tmp_path / "iso", engine=iso_eng)
    coord.config_store.write(
        {
            "auth": {"password": web.hash_password("pass-1234"), "secret": "iso-write-secret"},
            "settings": {"country": "AU"},
            "series": {},
            "hidden_series": [],
        }
    )
    default_before = sync.COORDINATOR.config_store.read_copy()

    app = web.build_app(coordinator=coord, register_loops=False)
    cookies = {web.SESSION_COOKIE: web.session_value({"secret": "iso-write-secret"})}
    headers = {"X-DownStream": "1"}

    async def exercise() -> None:
        async with TestClient(TestServer(app)) as client:
            r_hide = await client.post(
                "/api/hidden",
                json={"tvdbId": 4242, "hidden": True},
                headers=headers,
                cookies=cookies,
            )
            assert r_hide.status == 200
            assert await r_hide.json() == [4242]
            assert coord.config_store.read_copy().get("hidden_series") == [4242]
            assert sync.COORDINATOR.config_store.read_copy() == default_before

            r_cfg = await client.get("/api/ui/config", cookies=cookies)
            assert r_cfg.status == 200
            assert (await r_cfg.json())["config"]["hidden_series"] == [4242]

            r_search = await client.post(
                "/api/series/search",
                json={"show": {"service": "RTLP"}, "query": "Show"},
                headers=headers,
                cookies=cookies,
            )
            assert r_search.status == 200
            assert (await r_search.json())["results"][0]["id"] == "iso-show-1"
            assert seen_search_options == [{"profile": "iso-profile"}]

    asyncio.run(exercise())


def test_isolated_backup_offsite_setup_found_and_event_lock_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolated backup, backup_offsite, setup_found, and process_sonarr_events stay isolated from default state."""
    from aiohttp.test_utils import TestClient, TestServer

    from downstream.web import offsite

    web = _reload_web(tmp_path / "default", monkeypatch)
    sync = web.sonarr_sync
    default_coord = sync.COORDINATOR
    fixture_pw = "iso-fixture-pass"
    default_coord.config_store.write(
        {
            "auth": {"password": web.hash_password(fixture_pw), "secret": "default-backup-secret"},
            "settings": {"country": "AU", "sonarr_url": "http://default-sonarr.test"},
            "series": {111: {"service": "RTLP", "title": "default-show"}},
        }
    )
    default_offsite_before = default_coord.data_path("backup_offsite.json").exists()

    iso_coord = JobCoordinator(data_dir=tmp_path / "iso", engine=FakeEngine())
    iso_coord.config_store.write(
        {
            "auth": {"password": web.hash_password(fixture_pw), "secret": "iso-backup-secret"},
            "settings": {"country": "AU", "sonarr_url": "http://iso-sonarr.test"},
            "series": {777: {"service": "RTLP", "title": "iso-show"}},
        }
    )

    fresh_coord = JobCoordinator(data_dir=tmp_path / "fresh", engine=FakeEngine())

    sent_calls: list[tuple[str, str, str]] = []

    def fake_send(settings, name: str, text: str) -> str:
        sent_calls.append(
            (str(settings.get("backup_remote_url") or ""), str(settings.get("backup_passphrase") or ""), text)
        )
        return name

    monkeypatch.setattr(offsite, "send", fake_send)

    app_default = web.build_app(register_loops=False)
    app_iso = web.build_app(coordinator=iso_coord, register_loops=False)
    app_fresh = web.build_app(coordinator=fresh_coord, register_loops=False)
    default_cookies = {web.SESSION_COOKIE: web.session_value({"secret": "default-backup-secret"})}
    cookies = {web.SESSION_COOKIE: web.session_value({"secret": "iso-backup-secret"})}
    headers = {"X-DownStream": "1"}

    async def exercise() -> None:
        async with (
            TestClient(TestServer(app_default)) as client_default,
            TestClient(TestServer(app_iso)) as client_iso,
            TestClient(TestServer(app_fresh)) as client_fresh,
        ):
            # 1. /api/backup returns the isolated app's config, not default's.
            r_backup = await client_iso.post(
                "/api/backup",
                json={"password": fixture_pw},
                headers=headers,
                cookies=cookies,
            )
            assert r_backup.status == 200
            backup_body = await r_backup.json()
            assert "iso-show" in backup_body["text"]

            # 2. /api/backup/offsite sends to the isolated remote and writes isolated backup_offsite.json.
            r_offsite = await client_iso.post(
                "/api/backup/offsite",
                json={
                    "password": fixture_pw,
                    "settings": {
                        "backup_remote": "webdav",
                        "backup_remote_url": "https://iso-backup.example/dav",
                        "backup_passphrase": "iso-passphrase-value",
                    },
                },
                headers=headers,
                cookies=cookies,
            )
            assert r_offsite.status == 200
            assert len(sent_calls) == 1
            assert sent_calls[0][0] == "https://iso-backup.example/dav"
            assert sent_calls[0][1] == "iso-passphrase-value"
            assert "iso-show" in sent_calls[0][2]
            assert iso_coord.data_path("backup_offsite.json").exists()
            assert default_coord.data_path("backup_offsite.json").exists() == default_offsite_before

            # 3. /api/setup/found rejects configured default/isolated apps (401 unauth, 403 authed) while succeeding on a fresh app (200).
            r_default_unauth = await client_default.post(
                "/api/setup/found",
                json={"setup_code": web.SETUP_CODE},
                headers=headers,
            )
            assert r_default_unauth.status == 401
            r_default_refused = await client_default.post(
                "/api/setup/found",
                json={"setup_code": web.SETUP_CODE},
                headers=headers,
                cookies=default_cookies,
            )
            assert r_default_refused.status == 403
            r_iso_refused = await client_iso.post(
                "/api/setup/found",
                json={"setup_code": web.SETUP_CODE},
                headers=headers,
                cookies=cookies,
            )
            assert r_iso_refused.status == 403
            r_found = await client_fresh.post(
                "/api/setup/found",
                json={"setup_code": web.SETUP_CODE},
                headers=headers,
            )
            assert r_found.status == 200

    asyncio.run(exercise())

    # 4. process_sonarr_events uses coord.config_store.lock, so holding it blocks event completion mid-save.
    queue = web.event_queue(iso_coord)
    queue.configure("", "http://stale-sonarr.test", "tok")
    assert queue.accept("", "http://stale-sonarr.test", "tok", {"eventType": "Grab"}) is True
    assert "" in queue.pending()
    finished = threading.Event()
    with iso_coord.config_store.lock:
        worker = threading.Thread(target=lambda: (web.process_sonarr_events(iso_coord), finished.set()))
        worker.start()
        assert not finished.wait(0.15)
    assert finished.wait(5)
    worker.join(5)
    assert queue.pending() == {}


def test_provider_backed_setters_context_rebind_and_create_app_subapp_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Provider-backed setters reject split writes, set_engine/set_sonarr scope to current_coordinator, and create_app propagates to sub-apps."""
    import hashlib

    from aiohttp.test_utils import TestClient, TestServer

    from downstream.server import create_app
    from downstream.web.sonarr import FakeSonarr

    web = _reload_web(tmp_path / "default", monkeypatch)
    sync = web.sonarr_sync

    # 1. Provider-backed active_runs/waiting refuse reassignment instead of splitting state.
    backed_runs: set[str] = {"r1"}
    backed_waiting: dict[str, dict] = {"w1": {"id": "w1"}}
    provider_coord = JobCoordinator(
        data_dir=tmp_path / "provider",
        active_runs_provider=lambda: backed_runs,
        waiting_provider=lambda: backed_waiting,
        engine=FakeEngine(),
    )
    with pytest.raises(AttributeError):
        provider_coord.active_runs = set()
    with pytest.raises(AttributeError):
        provider_coord.waiting = {}
    assert provider_coord.active_runs is backed_runs
    assert provider_coord.waiting is backed_waiting

    # Default coordinator routes waiting/active_runs setters back into sync globals with no split state.
    orig_waiting = sync.waiting
    orig_active = sync.EpisodeRun.active
    try:
        replacement_waiting = {"k": {"id": "k"}}
        replacement_active = {"run-x"}
        sync.COORDINATOR.waiting = replacement_waiting
        sync.COORDINATOR.active_runs = replacement_active
        assert sync.waiting is replacement_waiting
        assert sync.COORDINATOR.waiting is replacement_waiting
        assert sync.EpisodeRun.active is replacement_active
        assert sync.COORDINATOR.active_runs is replacement_active
    finally:
        sync.COORDINATOR.waiting = orig_waiting
        sync.COORDINATOR.active_runs = orig_active

    # 2. set_engine and set_sonarr rebind the active ContextVar coordinator without touching COORDINATOR.
    default_engine_before = sync.COORDINATOR.engine
    default_sonarr_before = sync.COORDINATOR.sonarr
    iso_eng_initial = FakeEngine(services=[{"tag": "INIT", "cli_params": []}])
    iso_eng_swapped = FakeEngine(
        services=[{"tag": "ISOONLY", "cli_params": []}],
        jobs={"iso-job-1": {"job_id": "iso-job-1", "service": "ISOONLY", "status": "completed"}},
    )
    iso_sonarr_swapped = FakeSonarr(series=[{"tvdbId": 999, "title": "Iso Only"}])
    iso_coord = JobCoordinator(data_dir=tmp_path / "iso_ctx", engine=iso_eng_initial)

    with sync.on_coordinator(iso_coord):
        sync.set_engine(iso_eng_swapped)
        sync.set_sonarr(iso_sonarr_swapped)
        assert sync.async_engine() is iso_eng_swapped
        assert sync.current_coordinator().sonarr is iso_sonarr_swapped

    assert sync.COORDINATOR.engine is default_engine_before
    assert sync.COORDINATOR.sonarr is default_sonarr_before
    assert sync.SONARR_CLIENT is default_sonarr_before

    # 3. create_app propagates coordinator and app_engine to every mounted sub-app and serves sub-app routes from them.
    v1_key = "iso-v1-key-value"
    dl_key = "iso-dl-key-value"
    iso_coord.config_store.write(
        {
            "auth": {
                "password": web.hash_password("iso-fixture-pass"),
                "secret": "iso-create-app-secret",
                "api_key": hashlib.sha256(v1_key.encode()).hexdigest(),
            },
            "settings": {"country": "AU"},
        }
    )
    app = create_app(
        ui_routes=web.UI_ROUTES,
        v1_routes=web.V1_ROUTES,
        ui_middlewares=(web.same_origin_only, web.password_required),
        v1_middlewares=(web.same_origin_only, web.password_required),
        ui_security_headers=web.security_headers,
        coordinator=iso_coord,
        app_engine=iso_eng_swapped,
        serve_cfg={"api_secret": dl_key},
    )
    assert app["_coordinator"] is iso_coord
    assert app._subapps
    for sub in app._subapps:
        assert sub.get("_coordinator") is iso_coord
        assert sub.get("_explicit_engine") is iso_eng_swapped
        assert sub.get("engine") is iso_eng_swapped

    async def exercise() -> None:
        async with TestClient(TestServer(app)) as client:
            r_v1 = await client.get("/api/v1/status", headers={"X-Api-Key": v1_key})
            assert r_v1.status == 200
            r_jobs = await client.get("/api/download/jobs", headers={"X-Secret-Key": dl_key})
            assert r_jobs.status == 200
            jobs_body = await r_jobs.json()
            assert [j["job_id"] for j in jobs_body["jobs"]] == ["iso-job-1"]

    asyncio.run(exercise())


def test_coordinator_reuses_persistent_job_store_and_hits_snapshot_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path_box = [tmp_path / "jobs-a.json"]
    coord = JobCoordinator(data_dir=tmp_path, jobs_file=lambda: path_box[0])
    store1 = coord.job_store()
    store2 = coord.job_store()
    assert store1 is store2

    item = jobs.episode_item(None, 7)
    req = jobs.NormalizedJobRequest(None, None, (item,), {"kind": "manual"})
    assert store1.admit(req, job_id="batch-cache").outcome == "added"

    parses = 0
    orig_parse = jobs._parse_store_document

    def counting_parse(raw: bytes):
        nonlocal parses
        parses += 1
        return orig_parse(raw)

    monkeypatch.setattr(jobs, "_parse_store_document", counting_parse)
    for _ in range(10):
        child = coord.durable_child("batch-cache", 7)
        assert child is not None and child.request.sonarr_episode_id == 7
    assert parses == 0

    # Switching the jobs_file path creates and caches a new JobStore for the new path.
    path_box[0] = tmp_path / "jobs-b.json"
    store3 = coord.job_store()
    assert store3 is not store1
    assert store3 is coord.job_store()


def test_idle_save_queue_avoids_lock_reparse_and_double_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import time

    coord = JobCoordinator(data_dir=tmp_path)
    store = coord.job_store()
    item = jobs.episode_item(None, 12)
    req = jobs.NormalizedJobRequest(None, None, (item,), {"kind": "manual"})
    store.admit(req, job_id="batch-idle")
    coord.ensure_migrated(store)
    expected_text = coord.jobs_file().read_text(encoding="utf-8")

    # Age jobs.json past the 2s coarse-mtime grace window and refresh the snapshot stat key once.
    old = time.time() - 10
    os.utime(coord.jobs_file(), (old, old))
    coord.ensure_migrated(store)

    locks = 0
    parses = 0
    read_bytes_calls = 0
    orig_lock = jobs._acquire_lock
    orig_parse = jobs._parse_store_document
    orig_read_bytes = jobs._read_bytes

    def counting_lock(target: Path):
        nonlocal locks
        locks += 1
        return orig_lock(target)

    def counting_parse(raw: bytes):
        nonlocal parses
        parses += 1
        return orig_parse(raw)

    def counting_read_bytes(path: Path):
        nonlocal read_bytes_calls
        if path == coord.jobs_file().resolve():
            read_bytes_calls += 1
        return orig_read_bytes(path)

    monkeypatch.setattr(jobs, "_acquire_lock", counting_lock)
    monkeypatch.setattr(jobs, "_parse_store_document", counting_parse)
    monkeypatch.setattr(jobs, "_read_bytes", counting_read_bytes)

    read_text_calls = 0
    orig_read_text = Path.read_text

    def counting_read_text(self: Path, *args, **kwargs):
        nonlocal read_text_calls
        if self == coord.jobs_file():
            read_text_calls += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)

    first = coord.save_queue()
    second = coord.save_queue(first)
    assert first == expected_text
    assert second == expected_text
    assert locks == 0
    assert parses == 0
    assert read_bytes_calls == 0
    assert read_text_calls == 0

    # When an in-memory pause needs persisting, store.set_job_paused runs under jobs_lock so a concurrent resume cannot be clobbered.
    lock_held_during_pause: list[bool] = []
    orig_set_paused = store.set_job_paused

    def spy_set_paused(job_id: str, paused: bool):
        lock_held_during_pause.append(coord.jobs_lock.locked())
        return orig_set_paused(job_id, paused)

    monkeypatch.setattr(store, "set_job_paused", spy_set_paused)
    coord.paused_jobs.add("batch-idle")
    coord.save_queue()
    assert lock_held_during_pause == [True]
    assert store.get_job("batch-idle").state == "paused"


def test_iter_job_episodes_checks_durable_child_outside_jobs_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    coord = JobCoordinator(data_dir=tmp_path)
    store = coord.job_store()
    item = jobs.episode_item(None, 42)
    req = jobs.NormalizedJobRequest(None, None, (item,), {"kind": "manual"})
    store.admit(req, job_id="batch-paused")

    episodes = [{"id": 42}]
    coord.batch_jobs["batch-paused"] = [{"episodes": episodes, "closed": False, "at": 0}]
    coord.paused_jobs.add("batch-paused")

    lock_states: list[bool] = []
    parses = 0
    orig_durable_child = coord.durable_child
    orig_parse = jobs._parse_store_document

    def spy_durable_child(batch, episode_id, sonarr=None):
        lock_states.append(coord.jobs_lock.locked())
        return orig_durable_child(batch, episode_id, sonarr)

    def counting_parse(raw: bytes):
        nonlocal parses
        parses += 1
        return orig_parse(raw)

    monkeypatch.setattr(coord, "durable_child", spy_durable_child)
    monkeypatch.setattr(jobs, "_parse_store_document", counting_parse)

    sleeps = 0

    def fake_sleep(_seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps >= 3:
            coord.paused_jobs.discard("batch-paused")

    yielded = list(coord.iter_job_episodes(episodes, "batch-paused", sonarr_name=lambda: None, sleep=fake_sleep))
    assert yielded == [{"id": 42}]
    assert sleeps == 3
    assert lock_states == [False, False, False]
    assert parses == 0


def test_download_slot_releases_slots_lock_during_limit_provider_and_on_wait(tmp_path: Path) -> None:
    coord = JobCoordinator(data_dir=tmp_path)
    holder_entered = threading.Event()
    release_holder = threading.Event()
    wait_observed = threading.Event()
    lock_free_in_limit: list[bool] = []
    lock_free_in_on_wait: list[bool] = []

    def check_slots_uncontested() -> bool:
        acquired = threading.Event()

        def probe() -> None:
            if coord.slots.acquire(timeout=0.5):
                try:
                    acquired.set()
                finally:
                    coord.slots.release()

        t = threading.Thread(target=probe)
        t.start()
        t.join(1.0)
        return acquired.is_set()

    def holder() -> None:
        with coord.download_slot("srv", job="job-1", limit_provider=lambda: 1):
            holder_entered.set()
            assert release_holder.wait(5)

    def limit_provider() -> int:
        lock_free_in_limit.append(check_slots_uncontested())
        return 1

    def on_wait(_limit: int) -> None:
        lock_free_in_on_wait.append(check_slots_uncontested())
        wait_observed.set()
        release_holder.set()

    t_holder = threading.Thread(target=holder)
    t_holder.start()
    assert holder_entered.wait(5)
    try:
        with coord.download_slot("srv", job="job-2", limit_provider=limit_provider, on_wait=on_wait):
            pass
    finally:
        release_holder.set()
        t_holder.join(5)

    assert wait_observed.is_set()
    assert len(lock_free_in_limit) >= 2 and all(lock_free_in_limit)
    assert lock_free_in_on_wait == [True]


def test_reconcile_startup_still_prunes_when_reconciliation_makes_no_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(jobs, "DEFAULT_MAX_TERMINAL_JOBS", 2)
    (tmp_path / "config.yaml").write_text("settings:\n  history_keep: 2\n", encoding="utf-8")
    coord = JobCoordinator(data_dir=tmp_path)
    store = coord.job_store()
    base = datetime(2026, 12, 1, tzinfo=timezone.utc)
    records = []
    for idx in range(4):
        ts = base + timedelta(minutes=idx)
        item = jobs.episode_item(None, idx + 1)
        req = jobs.NormalizedJobRequest(None, None, (item,), {"kind": "manual"})
        records.append(
            jobs.DownstreamJob(
                1,
                f"done-{idx}",
                req,
                (jobs.JobChild(f"done-{idx}:{item.id}", item, state="completed"),),
                "completed",
                ts,
                ts,
            )
        )
    active_item = jobs.episode_item(None, 99)
    active_req = jobs.NormalizedJobRequest(None, None, (active_item,), {"kind": "manual"})
    records.append(
        jobs.DownstreamJob(
            1,
            "active-running",
            active_req,
            (
                jobs.JobChild(
                    f"active-running:{active_item.id}",
                    active_item,
                    state="downloading",
                    attempt_job_id="dl-1",
                ),
            ),
            "running",
            base,
            base,
        )
    )
    store.save(records)

    reconciled = coord.reconcile_startup(lambda _job, _child: jobs.AttemptObservation("downloading"))
    assert [j.id for j in reconciled if j.state in jobs.TERMINAL_JOB_STATES] == ["done-2", "done-3"]
    assert [j.id for j in reconciled if j.state in jobs.ACTIVE_JOB_STATES] == ["active-running"]


def test_coordinator_job_store_retention_honors_history_keep(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text("settings:\n  history_keep: 450\n", encoding="utf-8")
    coord = JobCoordinator(data_dir=tmp_path)
    assert coord._terminal_job_limit() == 450

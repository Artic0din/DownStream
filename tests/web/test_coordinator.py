"""Interface-level tests for ConfigStore, JobCoordinator, LoopSupervisor, event-loop offloading, and lazy web.app."""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import os
import threading
import time
from datetime import datetime, timezone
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
        "watch_updates",
        "watch_backups",
        "watch_queue",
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
            assert admitted_a.job_id in coord_a.paused_jobs
            assert admitted_a.job_id not in coord_b.paused_jobs
            assert admitted_a.job_id not in web.COORDINATOR.paused_jobs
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

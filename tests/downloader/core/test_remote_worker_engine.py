"""Tests for RemoteWorkerEngine HTTP protocol adapter and probe_worker readiness checks (#169)."""

from __future__ import annotations

import asyncio
import re
import threading
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from downstream.downloader.core.engine import RemoteWorkerEngine, probe_worker
from downstream.downloader.core.remote_protocol import APIErrorCode


def _make_worker_app(state: dict[str, Any]) -> web.Application:
    app = web.Application()

    async def check_key(request: web.Request) -> web.Response | None:
        expected = state.get("api_key")
        if expected and request.headers.get("X-Secret-Key") != expected:
            return web.json_response({"error_code": "AUTH_FAILED", "message": "Invalid key"}, status=401)
        return None

    async def health(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        if request.path == "/api/redirect-me" or state.get("redirect_health"):
            raise web.HTTPFound(location="https://attacker.invalid/steal")
        return web.json_response(
            {
                "status": state.get("health_status", "ok"),
                "version": "6.1.0",
                "code_hash": "abc1234",
                "draining": bool(state.get("draining", False)),
                "update_check": {},
            }
        )

    async def services(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        return web.json_response({"services": state.get("services", [{"tag": "NF", "name": "Netflix"}])})

    async def search(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        body = await request.json()
        return web.json_response({"results": [{"id": "1", "service": body["service"]}], "count": 1})

    async def download_start(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        if state.get("rate_limit"):
            return web.json_response(
                {"error_code": "RATE_LIMITED", "message": "Too fast", "retryable": True},
                status=429,
                headers={"Retry-After": "12"},
            )
        body = await request.json()
        state["last_started"] = body
        return web.json_response(
            {"job_id": "worker-job-1", "status": "queued", "created_time": "2026-12-14T00:00:00Z"}, status=202
        )

    async def job_detail(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        job_id = request.match_info["job_id"]
        if job_id == "missing":
            return web.json_response({"error_code": "JOB_NOT_FOUND", "message": "No such job"}, status=404)
        return web.json_response({"job_id": job_id, "status": "downloading", "progress": 50.0})

    async def job_cancel(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        if request.match_info["job_id"] == "gone":
            return web.Response(status=204)
        return web.json_response({"status": "success", "message": "Job cancelled"})

    async def job_retry(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        job_id = request.match_info["job_id"]
        if job_id == "missing":
            return web.json_response({"error_code": "JOB_NOT_FOUND", "message": "No such job"}, status=404)
        state["last_retried"] = job_id
        return web.json_response(
            {"job_id": f"{job_id}-retry", "status": "queued", "created_time": "2026-12-14T00:01:00Z"},
            status=202,
        )

    async def job_input(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        state["last_input"] = await request.json()
        return web.json_response({"status": "accepted"})

    async def cdm_devices(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        return web.json_response({"devices": state.get("devices", [{"kind": "widevine", "name": "l3"}])})

    async def server_config(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        return web.json_response(
            {
                "config": {
                    "dl": {},
                    "serve": {},
                    "services": [s["tag"] for s in state.get("services", [{"tag": "NF"}])],
                    "remote_services": [],
                    "directories": {"downloads": state.get("worker_downloads", "/worker/downloads")},
                    **state.get("track_lists", {}),
                }
            }
        )

    app.router.add_get("/api/health", health)
    app.router.add_get("/api/services", services)
    app.router.add_post("/api/search", search)
    app.router.add_post("/api/download", download_start)
    app.router.add_get("/api/download/jobs/{job_id}", job_detail)
    app.router.add_delete("/api/download/jobs/{job_id}", job_cancel)
    app.router.add_post("/api/download/jobs/{job_id}/retry", job_retry)
    app.router.add_post("/api/download/jobs/{job_id}/input", job_input)
    app.router.add_get("/api/cdm/devices", cdm_devices)

    async def storage_marker(request: web.Request) -> web.Response:
        if denied := await check_key(request):
            return denied
        if state.get("old_worker"):
            raise web.HTTPNotFound()
        if state.get("marker_refused"):
            return web.json_response({"error_code": "INVALID_PARAMETERS", "message": "bad marker"}, status=400)
        body = await request.json()
        state["last_marker"] = body
        shared = state.get("shared_local")
        marker_file = shared / ".downstream-staging" / body["marker"] if shared else None
        seen = marker_file.read_text(encoding="ascii") if marker_file and marker_file.is_file() else None
        return web.json_response({"verified": seen == body["nonce"]})

    app.router.add_get("/api/config", server_config)
    app.router.add_post("/api/storage/marker", storage_marker)
    return app


@pytest.mark.parametrize(
    "lists",
    [
        {"video": {"codec_priority": ["AVC"]}, "audio": {"codec_priority": ["AAC"]}},
        {},
        {"video": "no", "audio": 123},
    ],
)
async def test_the_worker_config_carries_its_track_priorities(lists: dict[str, Any]) -> None:
    """A worker older than the two keys answers without them, which reads as no priorities, like a malformed answer."""
    async with TestServer(_make_worker_app({"track_lists": lists})) as server:
        engine = RemoteWorkerEngine(str(server.make_url("")).rstrip("/"), name="eu-worker")
        try:
            cfg = await engine.system.config()
        finally:
            await engine.close()
    expected = [lists[key] if isinstance(lists.get(key), dict) else {} for key in ("video", "audio")]
    assert [cfg.video, cfg.audio] == expected


async def test_remote_worker_engine_roundtrip_errors_and_no_redirect() -> None:
    state: dict[str, Any] = {"api_key": "worker-secret"}
    async with TestServer(_make_worker_app(state)) as server:
        url = str(server.make_url("")).rstrip("/")
        engine = RemoteWorkerEngine(url, api_key="worker-secret", name="eu-worker")
        try:
            health = await engine.system.health()
            assert health.status == "ok" and health.version == "6.1.0" and not health.draining

            cat = await engine.catalogue.list_services()
            assert [s["tag"] for s in cat.services] == ["NF"]

            started = await engine.jobs.start("NF", "12345", options={"output_dir": "/worker/downloads/show"})
            assert started.job_id == "worker-job-1"
            assert state["last_started"]["service"] == "NF"

            detail = await engine.jobs.get("worker-job-1")
            assert detail["progress"] == 50.0

            await engine.jobs.submit_input("worker-job-1", "1234")
            assert state["last_input"] == {"response": "1234"}

            assert (await engine.jobs.cancel("worker-job-1")).action == "cancelled"
            assert (await engine.jobs.cancel("gone")).action == "removed"

            retried = await engine.jobs.retry("worker-job-1")
            assert (retried.job_id, retried.status) == ("worker-job-1-retry", "queued")
            assert state["last_retried"] == "worker-job-1"

            with pytest.raises(Exception) as retry_404:
                await engine.jobs.retry("missing")
            assert getattr(retry_404.value, "code", None) == APIErrorCode.JOB_NOT_FOUND

            with pytest.raises(Exception) as exc_404:
                await engine.jobs.get("missing")
            assert getattr(exc_404.value, "code", None) == APIErrorCode.JOB_NOT_FOUND
            assert getattr(exc_404.value, "http_status", None) == 404

            state["rate_limit"] = True
            with pytest.raises(Exception) as exc_429:
                await engine.jobs.start("NF", "12345")
            assert getattr(exc_429.value, "code", None) == APIErrorCode.RATE_LIMITED
            assert getattr(exc_429.value, "retry_after", None) == 12
            assert getattr(exc_429.value, "retryable", None) is True

            state["redirect_health"] = True
            with pytest.raises(Exception) as exc_redir:
                await engine.system.health()
            assert getattr(exc_redir.value, "code", None) == APIErrorCode.NETWORK_ERROR
            assert getattr(exc_redir.value, "http_status", None) == 302
        finally:
            await engine.close()

        bad_auth = RemoteWorkerEngine(url, api_key="wrong-key")
        try:
            with pytest.raises(Exception) as exc_401:
                await bad_auth.system.health()
            assert getattr(exc_401.value, "code", None) == APIErrorCode.AUTH_FAILED
        finally:
            await bad_auth.close()


async def test_probe_worker_validates_health_capability_cdm_and_mapping(tmp_path: Path) -> None:
    state: dict[str, Any] = {
        "api_key": "probe-key",
        "services": [{"tag": "NF", "name": "Netflix"}],
        "devices": [{"kind": "widevine", "name": "l3"}],
        "worker_downloads": "/worker/downloads",
    }
    local_dl = tmp_path / "downloads"
    local_dl.mkdir()
    state["shared_local"] = local_dl
    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("x", encoding="utf-8")

    async with TestServer(_make_worker_app(state)) as server:
        url = str(server.make_url("")).rstrip("/")
        engine = RemoteWorkerEngine(url, api_key="probe-key")
        try:
            ok_res = await probe_worker(engine, service="nf", require_cdm=True, local_downloads=local_dl)
            assert ok_res.ok is True
            assert ok_res.worker_downloads == "/worker/downloads"
            assert ok_res.services == ("NF",)

            missing_svc = await probe_worker(engine, service="ATVP", local_downloads=local_dl)
            assert missing_svc.ok is False and missing_svc.capabilities_ok is False

            bad_map = await probe_worker(engine, worker_downloads="/worker/../escape", local_downloads=local_dl)
            assert bad_map.ok is False and bad_map.mapping_ok is False

            bad_local = await probe_worker(engine, local_downloads=not_a_dir)
            assert bad_local.ok is False and bad_local.mapping_ok is False

            state["devices"] = []
            no_cdm = await probe_worker(engine, service="NF", require_cdm=True, local_downloads=local_dl)
            assert no_cdm.ok is False and no_cdm.cdm_ok is False

            state["draining"] = True
            draining = await probe_worker(engine, service="NF", local_downloads=local_dl)
            assert draining.ok is False and draining.health_ok is False and draining.draining is True
        finally:
            await engine.close()


async def test_probe_worker_verifies_shared_storage_identity(tmp_path: Path) -> None:
    local_dl = tmp_path / "downloads"
    local_dl.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    state: dict[str, Any] = {"api_key": "secret-key", "shared_local": local_dl}

    async with TestServer(_make_worker_app(state)) as server:
        url = str(server.make_url("")).rstrip("/")
        engine = RemoteWorkerEngine(url, api_key="secret-key")
        try:
            shared = await probe_worker(engine, local_downloads=local_dl, worker_downloads="/mnt/downloads")
            assert shared.ok is True and shared.mapping_ok is True
            assert shared.storage_identity == "verified"
            assert shared.to_dict()["storage_identity"] == "verified"
            sent = state["last_marker"]
            assert sent["downloads"] == "/mnt/downloads"
            assert re.fullmatch(r"\.storage-probe-[0-9a-f]{32}", sent["marker"])
            assert re.fullmatch(r"[0-9a-f]{64}", sent["nonce"])
            assert list((local_dl / ".downstream-staging").iterdir()) == []

            # Without a configured worker path, jobs send DownStream's own path, so that is the path checked,
            # never the worker's reported downloads directory (which may even be relative).
            state["worker_downloads"] = "downloads"
            unmapped = await probe_worker(engine, local_downloads=local_dl)
            assert state["last_marker"]["downloads"] == str(local_dl)
            assert unmapped.storage_identity == "verified" and unmapped.worker_downloads == "downloads"

            state["shared_local"] = elsewhere
            split = await probe_worker(engine, local_downloads=local_dl, worker_downloads="/mnt/downloads")
            assert split.ok is False and split.mapping_ok is False
            assert split.storage_identity == "mismatch"
            assert any("not the same shared storage" in e and "/mnt/downloads" in e for e in split.errors)
            assert list((local_dl / ".downstream-staging").iterdir()) == []

            state["old_worker"] = True
            old = await probe_worker(engine, local_downloads=local_dl, worker_downloads="/mnt/downloads")
            assert old.ok is True and old.mapping_ok is True
            assert old.storage_identity == "unsupported" and old.errors == ()
            assert list((local_dl / ".downstream-staging").iterdir()) == []

            state["old_worker"] = False
            state["marker_refused"] = True
            refused = await probe_worker(engine, local_downloads=local_dl, worker_downloads="/mnt/downloads")
            assert refused.ok is False and refused.mapping_ok is False
            assert refused.storage_identity == "failed"
            assert any(e == "Shared storage check failed: bad marker" for e in refused.errors)

            no_local = await probe_worker(engine)
            assert no_local.storage_identity == "skipped"
            bad_map = await probe_worker(engine, local_downloads=local_dl, worker_downloads="/x/../y")
            assert bad_map.storage_identity == "skipped" and bad_map.mapping_ok is False
        finally:
            await engine.close()


async def test_probe_worker_reports_unwritable_local_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local_dl = tmp_path / "downloads"
    local_dl.mkdir()
    state: dict[str, Any] = {"shared_local": local_dl}

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "write_text", refuse)
    async with TestServer(_make_worker_app(state)) as server:
        engine = RemoteWorkerEngine(str(server.make_url("")).rstrip("/"))
        try:
            res = await probe_worker(engine, local_downloads=local_dl)
        finally:
            await engine.close()
    assert res.ok is False and res.mapping_ok is False and res.storage_identity == "failed"
    assert "last_marker" not in state
    assert any(e.startswith("Could not write storage marker") and "Permission denied" in e for e in res.errors)


async def test_probe_worker_removes_partly_written_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local_dl = tmp_path / "downloads"
    local_dl.mkdir()
    state: dict[str, Any] = {"shared_local": local_dl}
    real_write_text = Path.write_text

    def disk_full(self: Path, data: str, *args: Any, **kwargs: Any) -> int:
        real_write_text(self, data[:5], *args, **kwargs)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_text", disk_full)
    async with TestServer(_make_worker_app(state)) as server:
        engine = RemoteWorkerEngine(str(server.make_url("")).rstrip("/"))
        try:
            res = await probe_worker(engine, local_downloads=local_dl)
        finally:
            await engine.close()
    assert res.storage_identity == "failed" and "last_marker" not in state
    assert any("No space left on device" in e for e in res.errors)
    assert list((local_dl / ".downstream-staging").iterdir()) == []


def test_remote_worker_engine_sessions_across_loops_url_encoding_and_redaction() -> None:
    seen_raw_paths: list[str] = []

    async def ok_json(request: web.Request) -> web.Response:
        seen_raw_paths.append(request.raw_path)
        return web.json_response({"status": "ok", "version": "6.1.0", "draining": False, "update_check": {}})

    async def session_prompt(request: web.Request) -> web.Response:
        seen_raw_paths.append(request.raw_path)
        return web.json_response({"status": "authenticating", "prompt": "OTP"})

    async def relay_input(request: web.Request) -> web.Response:
        seen_raw_paths.append(request.raw_path)
        return web.json_response({"status": "accepted"})

    async def secret_error(_: web.Request) -> web.Response:
        sample_pw = "demo-redaction-pw"
        sample_tok = "demo-redaction-tok"
        return web.Response(
            text="upstream http://" + "alice:" + sample_pw + "@worker.invalid/err?token=" + sample_tok,
            status=500,
        )

    app = web.Application()
    app.router.add_get("/api/health", ok_json)
    app.router.add_get("/api/download/jobs/{job_id:.*}", ok_json)
    app.router.add_delete("/api/session/{session_id:.*}", ok_json)
    app.router.add_get("/api/session/{session_id:.*}/prompt", session_prompt)
    app.router.add_post("/api/remote/logins/{login_id:.*}/input", relay_input)
    app.router.add_get("/api/cdm/devices", secret_error)

    server_loop = asyncio.new_event_loop()
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    ready = threading.Event()
    port_box: list[int] = []

    def serve() -> None:
        asyncio.set_event_loop(server_loop)

        async def up() -> None:
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port_box.append(site._server.sockets[0].getsockname()[1])  # type: ignore[union-attr]
            ready.set()

        server_loop.run_until_complete(up())
        server_loop.run_forever()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert ready.wait(5)

    engine = RemoteWorkerEngine(f"http://127.0.0.1:{port_box[0]}", api_key="worker-secret")
    loop1 = asyncio.new_event_loop()
    loop2 = asyncio.new_event_loop()
    try:
        # Distinct event loops keep independent sessions, and close() closes all of them cleanly.
        loop1.run_until_complete(engine.system.health())
        s1 = engine._session
        assert s1 is not None and not s1.closed

        loop2.run_until_complete(engine.system.health())
        s2 = engine._session
        assert s2 is not None and s2 is not s1 and not s2.closed
        assert len(engine._sessions) == 2

        loop2.run_until_complete(engine.jobs.get("job/1?a b"))
        loop2.run_until_complete(engine.auth.get_prompt("sess/1?a b"))
        loop2.run_until_complete(engine.auth.submit_relay_login_input("login/1?a b", "code"))
        assert "/api/download/jobs/job%2F1%3Fa%20b" in seen_raw_paths
        assert "/api/session/sess%2F1%3Fa%20b/prompt" in seen_raw_paths
        assert "/api/remote/logins/login%2F1%3Fa%20b/input" in seen_raw_paths

        with pytest.raises(Exception) as exc_500:
            loop2.run_until_complete(engine.cdm.list_devices())
        assert "demo-redaction-pw" not in str(exc_500.value)
        assert "demo-redaction-tok" not in str(exc_500.value)
        assert "***" in str(exc_500.value)

        loop2.run_until_complete(engine.close())
        assert s1.closed and s2.closed and engine._sessions == {}
    finally:
        loop1.close()
        loop2.close()
        if server_loop.is_running():
            asyncio.run_coroutine_threadsafe(runner.cleanup(), server_loop).result(timeout=5)
            server_loop.call_soon_threadsafe(server_loop.stop)
        thread.join(2)
        server_loop.close()


async def test_job_control_and_history_methods_across_engine_adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    from downstream.downloader.core.api import download_manager as dm_mod
    from downstream.downloader.core.api.errors import APIError, APIErrorCode
    from downstream.downloader.core.api.routes import setup_routes
    from downstream.downloader.core.config import config as dl_config
    from downstream.downloader.core.engine import FakeEngine
    from downstream.downloader.core.engine.sync_adapter import LoopBridge, SyncEngine

    # 1. FakeEngine contract (speed parsing, persistence, terminal-job conflict, history, prioritize).
    fake = FakeEngine(
        jobs={
            "q1": {"job_id": "q1", "service": "EXAMPLE", "status": "queued"},
            "done1": {"job_id": "done1", "service": "EXAMPLE", "status": "completed"},
        }
    )
    assert await fake.jobs.prioritize("q1") == {"job_id": "q1", "position": "front"}
    assert await fake.jobs.set_speed_limit({"speed_limit": "5M"}) == {
        "global_speed_limit": 5_000_000.0,
        "job_speed_limit": 5_000_000.0,
    }
    assert await fake.jobs.get_speed_limits() == {
        "global_speed_limit": 5_000_000.0,
        "job_speed_limit": 5_000_000.0,
    }
    assert await fake.jobs.set_job_speed_limit("q1", {"speed_limit": "2M"}) == {
        "job_id": "q1",
        "speed_limit": 2_000_000.0,
    }
    with pytest.raises(APIError) as exc_conflict:
        await fake.jobs.set_job_speed_limit("done1", {"speed_limit": "2M"})
    assert exc_conflict.value.error_code == APIErrorCode.CONFLICT
    assert await fake.jobs.list_history(limit=10) == {"history": [], "count": 0}
    with pytest.raises(APIError) as exc_missing:
        await fake.jobs.delete_history("h1")
    assert exc_missing.value.error_code == APIErrorCode.NOT_FOUND

    # 2. SyncEngine forwards all six methods to the underlying Engine.
    bridge = LoopBridge()
    try:
        sync = SyncEngine(fake, bridge=bridge)
        assert sync.jobs.prioritize("q1") == {"job_id": "q1", "position": "front"}
        assert sync.jobs.get_speed_limits()["global_speed_limit"] == 5_000_000.0
        assert sync.jobs.set_speed_limit({"speed_limit": None}) == {
            "global_speed_limit": None,
            "job_speed_limit": None,
        }
        assert sync.jobs.set_job_speed_limit("q1", {"speed_limit": None}) == {"job_id": "q1", "speed_limit": None}
        assert sync.jobs.list_history(limit=5, service="EXAMPLE") == {"history": [], "count": 0}
        with pytest.raises(APIError) as exc_sync_missing:
            sync.jobs.delete_history("h1")
        assert exc_sync_missing.value.error_code == APIErrorCode.NOT_FOUND
    finally:
        bridge.close_fallback()

    # 3. RemoteWorkerEngine <-> HTTP routes <-> EmbeddedEngine round-trip.
    monkeypatch.setattr(dl_config, "serve", {})
    manager = dm_mod.DownloadQueueManager(max_concurrent_downloads=1)
    queued_job = manager.create_job("EXAMPLE", "t1", owner_key="anonymous")
    monkeypatch.setattr(dm_mod, "get_download_manager", lambda: manager)

    history_rows = [{"job_id": "hist-1", "service": "EXAMPLE"}]
    monkeypatch.setattr(
        dm_mod,
        "read_job_history",
        lambda *, limit=100, service=None, owner=None: list(history_rows),
    )

    def _delete_history(job_id: str, *, allowed: Any = None, owner: Any = None) -> bool:
        for idx, row in enumerate(history_rows):
            if row["job_id"] == job_id:
                history_rows.pop(idx)
                return True
        return False

    monkeypatch.setattr(dm_mod, "delete_job_history", _delete_history)

    app = web.Application()
    setup_routes(app)
    async with TestServer(app) as server:
        remote = RemoteWorkerEngine(str(server.make_url("")).rstrip("/"))
        try:
            assert await remote.jobs.prioritize(queued_job.job_id) == {
                "job_id": queued_job.job_id,
                "position": "front",
            }
            assert await remote.jobs.set_speed_limit({"speed_limit": "5M"}) == {
                "global_speed_limit": 5_000_000.0,
                "job_speed_limit": 5_000_000.0,
            }
            assert await remote.jobs.get_speed_limits() == {
                "global_speed_limit": 5_000_000.0,
                "job_speed_limit": 5_000_000.0,
            }
            assert await remote.jobs.set_job_speed_limit(queued_job.job_id, {"speed_limit": "2M"}) == {
                "job_id": queued_job.job_id,
                "speed_limit": 2_000_000.0,
            }
            assert await remote.jobs.list_history(limit=10, service="EXAMPLE") == {
                "history": [{"job_id": "hist-1", "service": "EXAMPLE"}],
                "count": 1,
            }
            await remote.jobs.delete_history("hist-1")
            assert await remote.jobs.list_history(limit=10) == {"history": [], "count": 0}
        finally:
            await remote.close()

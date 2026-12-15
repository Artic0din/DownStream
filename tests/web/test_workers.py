"""Optional independent Downloader worker routing, staging, ownership, and recovery tests (#169)."""

from __future__ import annotations

import asyncio
import errno
import importlib
import json
import os
import threading
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

import pytest
import responses
import yaml
from aiohttp import web as aioweb
from aiohttp.test_utils import TestClient, TestServer

from downstream.downloader.core.engine import EngineConfig, FakeEngine, JobStarted
from downstream.web import jobs

SONARR = "http://sonarr:8989"
SINCE = "2026-01-01T00:00:00+00:00"
WORKER_KEY = "worker-secret-001"
SERVICES = [
    {"tag": "RTLP", "cli_params": []},
    {"tag": "ATVP", "cli_params": []},
    {"tag": "MLT", "cli_params": []},
]


class MockWorkerHTTP:
    """Real local HTTP server speaking the independent Downloader REST contract."""

    def __init__(
        self,
        local_downloads: Path,
        worker_downloads: str = "/worker-dl",
        *,
        api_key: str = WORKER_KEY,
        services: list[str] | None = None,
    ) -> None:
        self.local_downloads = local_downloads.resolve()
        self.worker_downloads = worker_downloads.rstrip("/")
        self.api_key = api_key
        self.services = list(services or ["RTLP", "ATVP"])
        self.status = "ok"
        self.draining = False
        self.cdm_devices: list[dict] = [{"name": "worker_l3", "type": "Widevine", "security_level": 3}]
        self.cdm_config: dict | None = None
        self.logs: list[dict] = [{"line": "worker: ready"}]
        self.jobs_data: dict[str, dict] = {}
        self.requests: list[tuple[str, str, dict | None]] = []
        self.cancelled: list[str] = []
        self.inputs: list[tuple[str, str | None]] = []
        self.on_start: Callable[[dict], dict | None] | None = None
        self.on_get: Callable[[str, dict], dict | None] | None = None
        self._lock = threading.Lock()
        self._counter = 0

        @aioweb.middleware
        async def auth_middleware(request: aioweb.Request, handler):
            if request.headers.get("X-Secret-Key") != self.api_key:
                return aioweb.json_response({"error_code": "AUTH_FAILED", "error": "Unauthorized"}, status=401)
            return await handler(request)

        async def handle_health(request: aioweb.Request) -> aioweb.Response:
            self.requests.append(("GET", request.path, None))
            return aioweb.json_response({"status": self.status, "version": "6.2.0", "draining": self.draining})

        async def handle_services(request: aioweb.Request) -> aioweb.Response:
            self.requests.append(("GET", request.path, None))
            return aioweb.json_response(
                {"services": [{"tag": t, "url": f"https://{t.lower()}.example"} for t in self.services]}
            )

        async def handle_devices(request: aioweb.Request) -> aioweb.Response:
            self.requests.append(("GET", request.path, None))
            return aioweb.json_response({"devices": self.cdm_devices})

        async def handle_config(request: aioweb.Request) -> aioweb.Response:
            self.requests.append(("GET", request.path, None))
            return aioweb.json_response(
                {
                    "config": {
                        "dl": {},
                        "cdm": (
                            self.cdm_config
                            if self.cdm_config is not None
                            else ({"default": self.cdm_devices[0]["name"]} if self.cdm_devices else {})
                        ),
                        "serve": {},
                        "services": self.services,
                        "remote_services": [],
                        "directories": {"downloads": self.worker_downloads},
                    }
                }
            )

        async def handle_logs(request: aioweb.Request) -> aioweb.Response:
            self.requests.append(("GET", request.path, None))
            return aioweb.json_response({"seq": len(self.logs), "records": list(self.logs)})

        async def handle_jobs_list(request: aioweb.Request) -> aioweb.Response:
            self.requests.append(("GET", request.path, None))
            with self._lock:
                listed = [dict(rec) for rec in self.jobs_data.values()]
            return aioweb.json_response({"jobs": listed})

        async def handle_job_get(request: aioweb.Request) -> aioweb.Response:
            job_id = request.match_info["job_id"]
            self.requests.append(("GET", request.path, None))
            with self._lock:
                rec = self.jobs_data.get(job_id)
                payload = dict(rec) if rec is not None else None
            if payload is None:
                return aioweb.json_response({"error_code": "JOB_NOT_FOUND", "error": "Job not found"}, status=404)
            if self.on_get is not None:
                override = self.on_get(job_id, payload)
                if override is not None:
                    payload = override
            return aioweb.json_response(payload)

        async def handle_start(request: aioweb.Request) -> aioweb.Response:
            body = await request.json()
            self.requests.append(("POST", request.path, body))
            if self.on_start is not None:
                custom = self.on_start(body)
                if custom is not None:
                    status = int(custom.pop("_http_status", 200))
                    job_id = str(custom.get("job_id") or "")
                    if status < 400 and job_id and job_id not in self.jobs_data:
                        with self._lock:
                            self.jobs_data[job_id] = {
                                "job_id": job_id,
                                "service": body.get("service"),
                                "title_id": body.get("title_id"),
                                "created_time": str(
                                    custom.get("created_time") or datetime.now(timezone.utc).isoformat()
                                ),
                                "status": "queued",
                                "parameters": dict(body),
                                "output_files": [],
                            }
                    return aioweb.json_response(custom, status=status)
            with self._lock:
                self._counter += 1
                job_id = body.get("job_id") or f"{self._counter:08d}-0000-4000-8000-000000000001"
                created = datetime.now(timezone.utc).isoformat()
                record = {
                    "job_id": job_id,
                    "service": body.get("service"),
                    "title_id": body.get("title_id"),
                    "created_time": created,
                    "status": "completed",
                    "parameters": dict(body),
                    "output_files": self._write_default_outputs(body),
                }
                self.jobs_data[job_id] = record
            return aioweb.json_response({"job_id": job_id, "status": "queued", "created_time": created})

        async def handle_input(request: aioweb.Request) -> aioweb.Response:
            job_id = request.match_info["job_id"]
            body = await request.json()
            self.requests.append(("POST", request.path, body))
            self.inputs.append((job_id, body.get("response")))
            return aioweb.json_response({"accepted": True})

        async def handle_cancel(request: aioweb.Request) -> aioweb.Response:
            job_id = request.match_info["job_id"]
            self.requests.append(("DELETE", request.path, None))
            self.cancelled.append(job_id)
            with self._lock:
                rec = self.jobs_data.get(job_id)
                if rec is not None:
                    rec["status"] = "cancelled"
                    rec["completed_time"] = datetime.now(timezone.utc).isoformat()
            return aioweb.json_response({"job_id": job_id, "status": "cancelled"})

        app = aioweb.Application(middlewares=[auth_middleware])
        app.router.add_get("/api/health", handle_health)
        app.router.add_get("/api/services", handle_services)
        app.router.add_get("/api/cdm/devices", handle_devices)
        app.router.add_get("/api/config", handle_config)
        app.router.add_get("/api/dashboard/logs", handle_logs)
        app.router.add_get("/api/download/jobs", handle_jobs_list)
        app.router.add_get("/api/download/jobs/{job_id}", handle_job_get)
        app.router.add_post("/api/download", handle_start)
        app.router.add_post("/api/download/jobs/{job_id}/input", handle_input)
        app.router.add_delete("/api/download/jobs/{job_id}", handle_cancel)

        self._loop = asyncio.new_event_loop()
        self._runner = aioweb.AppRunner(app, shutdown_timeout=0.1)
        ready = threading.Event()
        port_box: list[int] = []

        def run_server() -> None:
            asyncio.set_event_loop(self._loop)

            async def start() -> None:
                await self._runner.setup()
                site = aioweb.TCPSite(self._runner, "127.0.0.1", 0)
                await site.start()
                port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
                port_box.append(port)
                ready.set()

            self._loop.run_until_complete(start())
            self._loop.run_forever()

        self._thread = threading.Thread(target=run_server, daemon=True)
        self._thread.start()
        assert ready.wait(5)
        self.url = f"http://127.0.0.1:{port_box[0]}"
        self._closed = False

    def to_local(self, remote_path: str) -> Path:
        raw = remote_path.replace("\\", "/")
        prefix = self.worker_downloads + "/"
        if raw == self.worker_downloads:
            return self.local_downloads
        assert raw.startswith(prefix), f"{raw!r} outside {prefix!r}"
        return self.local_downloads / raw.removeprefix(prefix)

    def _write_default_outputs(self, body: dict) -> list[str]:
        out_dir = str(body.get("output_dir") or self.worker_downloads)
        local_dir = self.to_local(out_dir)
        local_dir.mkdir(parents=True, exist_ok=True)
        wanted = body.get("wanted") or ["movie"]
        name = f"{body.get('title_id', 'item')}-{wanted[0]}.H.265.mkv".replace("/", "_")
        target = local_dir / name
        target.write_bytes(b"worker-video-bytes")
        return [f"{out_dir.rstrip('/')}/{name}"]

    def start_count(self) -> int:
        return sum(1 for method, path, _ in self.requests if method == "POST" and path == "/api/download")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._runner.cleanup(), self._loop)
            fut.result(timeout=5)
            self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(2)
        self._loop.close()


def _reload_modules(tmp_path: Path, monkeypatch):
    downloads = tmp_path / "dl"
    downloads.mkdir(exist_ok=True)
    (tmp_path / "config.yaml").write_text(
        f"defaults: {{}}\nseries:\n  111: {{service: RTLP, title: https://rtl/show, since: '{SINCE}'}}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TZ", "Australia/Melbourne")
    monkeypatch.setenv("SONARR_URL", SONARR)
    monkeypatch.setenv("SONARR_API_KEY", "k")
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    monkeypatch.setenv("DOWNLOADS", str(downloads))
    import downstream.web.sync as sync
    import downstream.web.web as web

    sync = importlib.reload(sync)
    web = importlib.reload(web)
    return sync, web, downloads


def _episode(tvdb: int = 111, season: int = 2, num: int = 5, ep_id: int = 101) -> dict:
    return {
        "id": ep_id,
        "seriesId": 1,
        "seasonNumber": season,
        "episodeNumber": num,
        "airDateUtc": "2026-06-01T00:00:00Z",
        "title": "Episode",
        "series": {"title": "Show", "tvdbId": tvdb, "id": 1, "path": "/tv/Show"},
    }


def _configure_worker(sync, worker: MockWorkerHTTP, *, service: str = "RTLP", name: str = "eu-worker", **extra):
    cfg = sync.read_file()
    entry = {
        "name": name,
        "url": worker.url,
        "api_key": worker.api_key,
        "downloads": worker.worker_downloads,
        "enabled": True,
        "max_concurrent": 0,
        **extra,
    }
    cfg.setdefault("settings", {})["workers"] = [entry]
    if service:
        sd = cfg.setdefault("service_defaults", {})
        sd.setdefault(service, {})["worker"] = name
    sync.SETTINGS["workers"] = cfg["settings"]["workers"]
    sync.CONFIG_FILE.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return cfg


def test_default_builtin_engine_path_unchanged(tmp_path, monkeypatch):
    sync, _, downloads = _reload_modules(tmp_path, monkeypatch)
    seen_starts: list[str] = []
    out = downloads / "direct-default"
    out.mkdir()

    def start(service, title_id, *, options=None, **kw):
        seen_starts.append(options["output_dir"])
        staging = Path(options["output_dir"])
        (staging / "film.mkv").write_bytes(b"builtin-bytes")
        return JobStarted(job_id="builtin-1", status="queued", created_time="")

    fake = FakeEngine(services=SERVICES, config=EngineConfig(dl={}, cdm={"default": "local_wvd"}))
    fake.on_call("jobs.start", start)
    fake.on_call("jobs.get", lambda *a, **kw: {"status": "completed", "output_files": ["film.mkv"]})
    sync.set_engine(fake.sync())
    monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")

    req = jobs.DirectDownloadRequest(
        "RTLP", "movie", (jobs.DirectItemRequest("film", None, "Film"),), output_dir=str(out)
    ).to_normalized_request(downloads)
    store = sync.job_store()
    batch = store.admit(req).job_id
    job = store.get_job(batch)
    sync.run_direct_child(job, job.children[0])

    assert sync.setup_of({"service": "RTLP", "title_id": "m"})["via"] == "this computer"
    assert store.get_job(batch).state == "completed"
    assert (out / "film.mkv").read_bytes() == b"builtin-bytes"
    assert seen_starts and ".downstream-staging" in seen_starts[0]
    card = next(iter((tmp_path / "runs").glob("*.json")))
    assert json.loads(card.read_text())["backend"] == ""


@responses.activate
def test_per_service_worker_routing_direct_sonarr_and_concurrency_cap(tmp_path, monkeypatch):
    sync, web, downloads = _reload_modules(tmp_path, monkeypatch)
    worker = MockWorkerHTTP(downloads)
    try:
        cfg = _configure_worker(sync, worker, service="RTLP", max_concurrent=1)
        # Keep MLT on built-in engine to verify cap isolation between worker and built-in engine.
        worker_in_flight = threading.Event()
        release_worker = threading.Event()
        active_worker_count = [0]
        max_worker_seen = [0]

        def on_start(body: dict) -> dict | None:
            if body.get("title_id") == "slow-1" or body.get("wanted") == ["S02E05"]:
                active_worker_count[0] += 1
                max_worker_seen[0] = max(max_worker_seen[0], active_worker_count[0])
                worker_in_flight.set()
            return None

        def on_get(job_id: str, payload: dict) -> dict | None:
            if payload.get("title_id") == "slow-1":
                if not release_worker.is_set():
                    return {"status": "downloading", "progress": 10}
                active_worker_count[0] = max(0, active_worker_count[0] - 1)
                return {**payload, "status": "completed"}
            return None

        worker.on_start = on_start
        worker.on_get = on_get

        builtin_ran = threading.Event()

        def builtin_start(service, title_id, *, options=None, **kw):
            Path(options["output_dir"]).mkdir(parents=True, exist_ok=True)
            (Path(options["output_dir"]) / "builtin.mkv").write_bytes(b"builtin")
            return JobStarted(job_id="builtin-concurrent", status="queued", created_time="")

        fake = FakeEngine(services=SERVICES, config=EngineConfig(dl={}, cdm={"default": "local_wvd"}))
        fake.on_call("jobs.start", builtin_start)
        fake.on_call(
            "jobs.get",
            lambda *a, **kw: {"status": "completed", "output_files": ["builtin.mkv"]},
        )
        sync.set_engine(fake.sync())
        monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")

        store = sync.job_store()
        # 1. Direct download on worker ("RTLP") holds the single eu-worker slot,
        # while a second worker job queues and a built-in ("MLT") job completes unblocked.
        out_w1 = downloads / "w1"
        out_w2 = downloads / "w2"
        out_builtin = downloads / "mlt-builtin"
        r1 = jobs.DirectDownloadRequest(
            "RTLP", "slow-1", (jobs.DirectItemRequest("a", None, "A"),), output_dir=str(out_w1)
        )
        r2 = jobs.DirectDownloadRequest(
            "RTLP", "fast-2", (jobs.DirectItemRequest("b", None, "B"),), output_dir=str(out_w2)
        )
        r3 = jobs.DirectDownloadRequest(
            "MLT", "local-3", (jobs.DirectItemRequest("c", None, "C"),), output_dir=str(out_builtin)
        )
        j1 = store.get_job(store.admit(r1.to_normalized_request(downloads)).job_id)
        j2 = store.get_job(store.admit(r2.to_normalized_request(downloads)).job_id)
        j3 = store.get_job(store.admit(r3.to_normalized_request(downloads)).job_id)

        def run_j1() -> None:
            try:
                sync.run_direct_child(j1, j1.children[0])
            finally:
                sync.COORDINATOR.release_slot(j1.id)

        t1 = threading.Thread(target=run_j1, daemon=True)
        t2 = threading.Thread(target=lambda: sync.run_direct_child(j2, j2.children[0]), daemon=True)
        t3 = threading.Thread(
            target=lambda: (sync.run_direct_child(j3, j3.children[0]), builtin_ran.set()),
            daemon=True,
        )
        second_waiting = threading.Event()
        real_waiting = sync.COORDINATOR.waiting_for_slot

        def spy_waiting(job, *args, **kwargs):
            wait, lim = real_waiting(job, *args, **kwargs)
            if job == j2.id and wait:
                second_waiting.set()
            return wait, lim

        monkeypatch.setattr(sync.COORDINATOR, "waiting_for_slot", spy_waiting)
        t1.start()
        assert worker_in_flight.wait(5)
        t2.start()
        assert second_waiting.wait(5), "Second worker job should enter slot acquisition before release"
        t3.start()
        assert builtin_ran.wait(5), "Built-in engine download should not be blocked by eu-worker max_concurrent=1"
        assert (out_builtin / "builtin.mkv").is_file()
        assert worker.start_count() == 1, "Second worker job should wait for eu-worker slot"
        release_worker.set()
        t1.join(5)
        t2.join(5)
        t3.join(5)
        assert not (t1.is_alive() or t2.is_alive() or t3.is_alive())
        sync.COORDINATOR.release_slot(j2.id)
        sync.COORDINATOR.release_slot(j3.id)
        assert max_worker_seen[0] == 1
        assert store.get_job(j1.id).state == "completed"
        assert store.get_job(j2.id).state == "completed"
        assert list(out_w1.glob("*.mkv")) and list(out_w2.glob("*.mkv"))

        # 2. Sonarr download routed to eu-worker over HTTP + setup_of + attempt_backend + shared mapping.
        ep = _episode(111, 2, 5, ep_id=101)
        ep["series"]["path"] = "/tv/Show"
        responses.post(f"{SONARR}/api/v5/command", json={"id": 1})
        responses.get(f"{SONARR}/api/v5/command/1", json={"status": "completed"})
        responses.get(f"{SONARR}/api/v5/episode/101", json={"hasFile": True, "episodeFileId": 900})

        def manual_import(req):
            folder = req.params["folder"]
            local_files = sorted(downloads.rglob("*.mkv"))
            p = next(f for f in local_files if str(f).startswith(folder))
            return (
                200,
                {},
                json.dumps(
                    [
                        {
                            "path": str(p),
                            "quality": {"quality": {"name": "WEBDL-1080p", "id": 1080}},
                            "languages": [{"name": "English"}],
                            "rejections": [],
                        }
                    ]
                ),
            )

        responses.add_callback(responses.GET, f"{SONARR}/api/v5/manualimport", callback=manual_import)
        monkeypatch.setattr(sync, "IMPORT_RETRY_WAIT", 0)
        monkeypatch.setattr(sync, "wrong_number", lambda *a, **kw: None)
        monkeypatch.setattr(sync, "library_space_problem", lambda *a, **kw: "")
        monkeypatch.setattr(sync, "finalize", lambda *a, **kw: None)

        (tmp_path / "config.yaml").write_text(
            f"settings: {{workers: {json.dumps(cfg['settings']['workers'])}}}\n"
            "service_defaults:\n  RTLP: {worker: eu-worker}\n"
            "series:\n"
            f"  111: {{service: RTLP, title: https://rtl/show, since: '{SINCE}'}}\n",
            encoding="utf-8",
        )
        assert sync.sync(sync.read_file(), {}, [ep], manual=True, kind="manual") == 0
        cards = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json") if p.stat().st_size]
        sonarr_card = next(c for c in cards if c.get("episodeId") == 101)
        assert sonarr_card["backend"] == "eu-worker"
        assert sonarr_card["setup"]["via"] == "worker eu-worker"
        assert any(
            m == "POST" and p == "/api/download" and str(b.get("output_dir", "")).startswith("/worker-dl/")
            for m, p, b in worker.requests
        )
    finally:
        sync.COORDINATOR.close_workers()
        worker.close()


@pytest.mark.parametrize(
    ("scenario", "expected_code"),
    [
        ("unhealthy", "WORKER_UNHEALTHY"),
        ("draining", "WORKER_UNHEALTHY"),
        ("disabled", "WORKER_DISABLED"),
        ("missing_name", "WORKER_UNAVAILABLE"),
        ("missing_service", "WORKER_CAPABILITY"),
    ],
)
def test_worker_preflight_rejections_before_submission(tmp_path, monkeypatch, scenario, expected_code):
    sync, _, downloads = _reload_modules(tmp_path, monkeypatch)
    worker = MockWorkerHTTP(downloads)
    try:
        cfg = _configure_worker(sync, worker, service="RTLP")
        if scenario == "unhealthy":
            worker.status = "degraded"
        elif scenario == "draining":
            worker.draining = True
        elif scenario == "disabled":
            cfg["settings"]["workers"][0]["enabled"] = False
            sync.SETTINGS["workers"] = cfg["settings"]["workers"]
        elif scenario == "missing_name":
            cfg["service_defaults"]["RTLP"]["worker"] = "ghost-worker"
        elif scenario == "missing_service":
            worker.services = ["ATVP"]

        with pytest.raises(sync.JobFailed) as exc_info:
            sync.resolve_worker("RTLP", cfg)
        assert exc_info.value.error_code == expected_code
        assert worker.start_count() == 0
    finally:
        sync.COORDINATOR.close_workers()
        worker.close()


def test_worker_rollback_preserves_in_flight_attempt_and_routes_new_to_builtin(tmp_path, monkeypatch):
    sync, _, downloads = _reload_modules(tmp_path, monkeypatch)
    worker = MockWorkerHTTP(downloads)
    try:
        cfg = _configure_worker(sync, worker, service="RTLP")
        in_flight_job_id = "11111111-1111-4111-8111-111111111111"
        staged_local = downloads / ".downstream-staging" / "run-inflight"
        staged_local.mkdir(parents=True)
        (staged_local / "in-flight.mkv").write_bytes(b"in-flight-data")
        worker.jobs_data[in_flight_job_id] = {
            "job_id": in_flight_job_id,
            "service": "RTLP",
            "title_id": "movie",
            "status": "completed",
            "parameters": {"output_dir": f"{worker.worker_downloads}/.downstream-staging/run-inflight"},
            "output_files": ["in-flight.mkv"],
        }

        store = sync.job_store()
        out_old = downloads / "old-out"
        req_old = jobs.DirectDownloadRequest(
            "RTLP", "movie", (jobs.DirectItemRequest("f1", None, "Film 1"),), output_dir=str(out_old)
        ).to_normalized_request(downloads)
        old_batch = store.admit(req_old).job_id
        store.start_child_attempt(old_batch, "direct:RTLP:movie:f1", in_flight_job_id, backend="eu-worker")

        # Roll back RTLP routing to Built-in AND disable eu-worker.
        cfg["settings"]["workers"][0]["enabled"] = False
        cfg["service_defaults"]["RTLP"].pop("worker", None)
        sync.SETTINGS["workers"] = cfg["settings"]["workers"]
        (tmp_path / "config.yaml").write_text(
            f"settings: {{workers: {json.dumps(cfg['settings']['workers'])}}}\n", encoding="utf-8"
        )

        fake = FakeEngine(services=SERVICES, config=EngineConfig(dl={}, cdm={"default": "local_wvd"}))

        def builtin_start(service, title_id, *, options=None, **kw):
            Path(options["output_dir"]).mkdir(parents=True, exist_ok=True)
            (Path(options["output_dir"]) / "rolled-back.mkv").write_bytes(b"local-builtin")
            return JobStarted(job_id="builtin-2", status="queued", created_time="")

        fake.on_call("jobs.start", builtin_start)
        fake.on_call("jobs.get", lambda *a, **kw: {"status": "completed", "output_files": ["rolled-back.mkv"]})
        sync.set_engine(fake.sync())
        monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")

        # 1. Existing in-flight attempt recorded on eu-worker still finishes cleanly via eu-worker.
        old_job = store.get_job(old_batch)
        sync.run_direct_child(old_job, old_job.children[0])
        assert store.get_job(old_batch).state == "completed"
        assert (out_old / "in-flight.mkv").read_bytes() == b"in-flight-data"

        # 2. New download after rollback immediately routes to built-in engine without hitting eu-worker.
        starts_before = worker.start_count()
        out_new = downloads / "new-out"
        req_new = jobs.DirectDownloadRequest(
            "RTLP", "movie-2", (jobs.DirectItemRequest("f2", None, "Film 2"),), output_dir=str(out_new)
        ).to_normalized_request(downloads)
        new_batch = store.admit(req_new).job_id
        new_job = store.get_job(new_batch)
        sync.run_direct_child(new_job, new_job.children[0])
        assert worker.start_count() == starts_before
        assert (out_new / "rolled-back.mkv").read_bytes() == b"local-builtin"
    finally:
        sync.COORDINATOR.close_workers()
        worker.close()


def test_atomic_direct_staging_publish_and_rollback(tmp_path, monkeypatch):
    sync, _, downloads = _reload_modules(tmp_path, monkeypatch)
    worker = MockWorkerHTTP(downloads)
    try:
        _configure_worker(sync, worker, service="RTLP")
        (tmp_path / "config.yaml").write_text(
            f"settings: {{workers: {json.dumps(sync.SETTINGS['workers'])}}}\n"
            "service_defaults:\n  RTLP: {worker: eu-worker}\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
        store = sync.job_store()

        # 1. Partial/failed download leaves zero files in destination and cleans up staging.
        def fail_midway(body: dict) -> dict:
            staging = worker.to_local(body["output_dir"])
            staging.mkdir(parents=True, exist_ok=True)
            (staging / "partial.part").write_bytes(b"half")
            return {
                "job_id": "22222222-2222-4222-8222-222222222222",
                "status": "queued",
                "created_time": datetime.now(timezone.utc).isoformat(),
            }

        worker.on_start = fail_midway
        worker.on_get = lambda jid, p: (
            {"status": "failed", "error_message": "manifest broke"} if jid.startswith("2222") else None
        )
        out_fail = downloads / "out-fail"
        req_fail = jobs.DirectDownloadRequest(
            "RTLP", "m-fail", (jobs.DirectItemRequest("x", None, "Fail"),), output_dir=str(out_fail)
        ).to_normalized_request(downloads)
        b_fail = store.admit(req_fail).job_id
        sync.run_direct_child(store.get_job(b_fail), store.get_job(b_fail).children[0])
        assert store.get_job(b_fail).state == "failed"
        assert not out_fail.exists() or list(out_fail.iterdir()) == []
        staging_root = downloads / ".downstream-staging"
        # The child's unpublished marker stays so a retry bypasses any completion receipt the failure left.
        assert [p.name[:13] for p in staging_root.iterdir()] == [".unpublished-"]

        # 2. Existing destination file refuses overwrite cleanly without altering existing bytes.
        out_conflict = downloads / "out-conflict"
        out_conflict.mkdir()
        existing_file = out_conflict / "keep.mkv"
        existing_file.write_bytes(b"original-bytes")

        def write_two_and_succeed(body: dict) -> dict:
            staging = worker.to_local(body["output_dir"])
            staging.mkdir(parents=True, exist_ok=True)
            (staging / "keep.mkv").write_bytes(b"new-bytes")
            return {
                "job_id": f"33333333-{uuid.uuid4().hex[:4]}-4333-8333-333333333333",
                "status": "queued",
                "created_time": datetime.now(timezone.utc).isoformat(),
            }

        worker.on_start = write_two_and_succeed
        worker.on_get = lambda jid, p: (
            {"status": "completed", "output_files": ["keep.mkv"]} if jid.startswith("33333333-") else None
        )
        req_conflict = jobs.DirectDownloadRequest(
            "RTLP", "m-conflict", (jobs.DirectItemRequest("k", None, "Keep"),), output_dir=str(out_conflict)
        ).to_normalized_request(downloads)
        b_conf = store.admit(req_conflict).job_id
        sync.run_direct_child(store.get_job(b_conf), store.get_job(b_conf).children[0])
        assert store.get_job(b_conf).state == "failed"
        assert existing_file.read_bytes() == b"original-bytes"
        conf_cards = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json") if p.stat().st_size]
        assert any("Destination file already exists" in c.get("cause", "") for c in conf_cards)

        # With --existing-file-policy replace, replacement succeeds atomically (plus auxiliary outputs!).
        def write_with_sidecars(body: dict) -> dict:
            staging = worker.to_local(body["output_dir"])
            staging.mkdir(parents=True, exist_ok=True)
            (staging / "keep.mkv").write_bytes(b"new-bytes")
            (staging / "keep.en.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")
            (staging / "SAMPLE").mkdir(exist_ok=True)
            (staging / "SAMPLE" / "keep.SAMPLE.mkv").write_bytes(b"sample-bytes")
            return {
                "job_id": f"33333333-{uuid.uuid4().hex[:4]}-4333-8333-333333333333",
                "status": "queued",
                "created_time": datetime.now(timezone.utc).isoformat(),
            }

        worker.on_start = write_with_sidecars
        req_replace = jobs.DirectDownloadRequest(
            "RTLP",
            "m-replace",
            (jobs.DirectItemRequest("o", None, "Replace"),),
            options={"--existing-file-policy": "replace"},
            output_dir=str(out_conflict),
        ).to_normalized_request(downloads)
        b_rep = store.admit(req_replace).job_id
        sync.run_direct_child(store.get_job(b_rep), store.get_job(b_rep).children[0])
        assert store.get_job(b_rep).state == "completed"
        assert existing_file.read_bytes() == b"new-bytes"
        assert (out_conflict / "keep.en.srt").is_file()
        assert (out_conflict / "SAMPLE" / "keep.SAMPLE.mkv").read_bytes() == b"sample-bytes"

        # With --existing-file-policy keep_both, colliding file lands at numbered copy without clobbering.
        worker.on_start = write_two_and_succeed
        req_keep = jobs.DirectDownloadRequest(
            "RTLP",
            "m-keep-both",
            (jobs.DirectItemRequest("kb", None, "Keep Both"),),
            options={"--existing-file-policy": "keep_both"},
            output_dir=str(out_conflict),
        ).to_normalized_request(downloads)
        b_kb = store.admit(req_keep).job_id
        sync.run_direct_child(store.get_job(b_kb), store.get_job(b_kb).children[0])
        assert store.get_job(b_kb).state == "completed"
        assert existing_file.read_bytes() == b"new-bytes"
        assert (out_conflict / "keep (1).mkv").read_bytes() == b"new-bytes"

        # With --existing-file-policy skip, download still stages (never writes partials to target) and skips cleanly.
        skip_staging_seen: list[str] = []

        def record_skip_start(body: dict) -> dict:
            skip_staging_seen.append(str(body["output_dir"]))
            return write_two_and_succeed(body)

        worker.on_start = record_skip_start
        existing_file.write_bytes(b"stay-untouched")
        req_skip = jobs.DirectDownloadRequest(
            "RTLP",
            "m-skip",
            (jobs.DirectItemRequest("sk", None, "Skip"),),
            options={"--existing-file-policy": "skip"},
            output_dir=str(out_conflict),
        ).to_normalized_request(downloads)
        b_sk = store.admit(req_skip).job_id
        sync.run_direct_child(store.get_job(b_sk), store.get_job(b_sk).children[0])
        assert store.get_job(b_sk).state == "completed"
        assert skip_staging_seen and ".downstream-staging/" in skip_staging_seen[0]
        assert existing_file.read_bytes() == b"stay-untouched"

        # 3. Simulated mid-batch os.replace OSError rolls back already-moved file + backup.
        out_rb = downloads / "out-rollback"
        out_rb.mkdir()
        first_dst = out_rb / "part1.mkv"
        first_dst.write_bytes(b"old-part1")
        staging_rb = downloads / ".downstream-staging" / "rb-stage"
        staging_rb.mkdir(parents=True)
        (staging_rb / "part1.mkv").write_bytes(b"new-part1")
        (staging_rb / "part2.srt").write_bytes(b"new-part2")

        real_replace = os.replace

        def flaky_replace(src, dst):
            if str(dst).endswith("part2.srt"):
                raise OSError("simulated cross-device/IO error")
            return real_replace(src, dst)

        monkeypatch.setattr(os, "replace", flaky_replace)
        run = sync.EpisodeRun(_episode(), {"service": "RTLP"}, "direct")
        with pytest.raises(sync.JobFailed, match="Failed to publish download atomically"):
            sync._publish_staged_direct_outputs(
                run,
                staging_rb,
                out_rb,
                ["part1.mkv", "part2.srt"],
                str(staging_rb),
                require_video=True,
                overwrite=True,
            )
        assert first_dst.read_bytes() == b"old-part1"
        assert not (out_rb / "part2.srt").exists()
        assert (staging_rb / "part1.mkv").read_bytes() == b"new-part1"
    finally:
        sync.COORDINATOR.close_workers()
        worker.close()


def test_stale_worker_results_rejected_before_direct_publish_import_and_durable_mutation(tmp_path, monkeypatch):
    sync, _, downloads = _reload_modules(tmp_path, monkeypatch)
    worker = MockWorkerHTTP(downloads)
    try:
        _configure_worker(sync, worker, service="RTLP")
        (tmp_path / "config.yaml").write_text(
            f"settings: {{workers: {json.dumps(sync.SETTINGS['workers'])}}}\n"
            "service_defaults:\n  RTLP: {worker: eu-worker}\n"
            f"series:\n  111: {{service: RTLP, title: https://rtl/show, since: '{SINCE}'}}\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
        store = sync.job_store()

        # 1. Direct download loses ownership mid-download -> rejected before _publish_staged_direct_outputs.
        out_direct = downloads / "stale-direct"
        req = jobs.DirectDownloadRequest(
            "RTLP", "stale-movie", (jobs.DirectItemRequest("m1", None, "Stale Movie"),), output_dir=str(out_direct)
        ).to_normalized_request(downloads)
        batch_d = store.admit(req).job_id
        child_id_d = store.get_job(batch_d).children[0].id

        def supersede_during_poll(job_id: str, payload: dict) -> dict | None:
            # Cancel/stop the durable item while worker gen 1 is about to finish.
            if store.get_job(batch_d).children[0].state in jobs.ACTIVE_CHILD_STATES:
                store.stop_child(batch_d, "direct:RTLP:stale-movie:m1")
            return payload

        worker.on_get = supersede_during_poll
        sync.run_direct_child(store.get_job(batch_d), store.get_job(batch_d).children[0])
        assert store.get_job(batch_d).children[0].state == "stopped"
        assert not out_direct.exists() or list(out_direct.iterdir()) == []
        cards_d = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json") if p.stat().st_size]
        assert any(
            c.get("childId") == child_id_d and c["outcome"] == "stale" and c.get("stale_result") is True
            for c in cards_d
        )

        # 2. Sonarr finish/import_episode refuses stale attempt under IMPORT_LOCKS before ManualImport.
        worker.on_get = None
        ep = _episode(111, 2, 6, ep_id=102)
        req_s = jobs.NormalizedJobRequest("RTLP", "show", (jobs.episode_item(None, 102),), {"mode": "manual"})
        batch_s = store.admit(req_s).job_id
        store.start_child_attempt(batch_s, "sonarr:102", "44444444-4444-4444-8444-444444444444", backend="eu-worker")
        stale_run = sync.EpisodeRun(ep, {"service": "RTLP"}, "manual", batch=batch_s)
        stale_run.attempt_generation = 1
        stale_run.card.update(backend="eu-worker", job_id="44444444-4444-4444-8444-444444444444")

        # Superseded by generation 2 via fail + retry + start_child_attempt.
        store.fail_child(batch_s, "sonarr:102", jobs.FailureClassification("child", "download"))
        store.retry_item(batch_s, "sonarr:102")
        store.start_child_attempt(batch_s, "sonarr:102", "55555555-5555-4555-8555-555555555555", backend="eu-worker")

        out_ep = sync.episode_folder(ep)
        out_ep.mkdir(parents=True)
        (out_ep / "Show.S02E06.mkv").write_bytes(b"video")

        sonarr_post_called: list[str] = []
        ep_lookups: list[str] = []

        def fake_sonarr_get(endpoint: str, **kw):
            if endpoint == "manualimport":
                return [
                    {
                        "path": str(out_ep / "Show.S02E06.mkv"),
                        "quality": {"quality": {"name": "WEBDL-1080p", "id": 1080}},
                        "languages": [{"name": "English"}],
                        "rejections": [],
                    }
                ]
            ep_lookups.append(endpoint)
            return {}

        monkeypatch.setattr(sync, "sonarr_get", fake_sonarr_get)
        monkeypatch.setattr(sync.requests, "post", lambda *a, **kw: sonarr_post_called.append("post") or None)
        with pytest.raises(jobs.AttemptConflict):
            sync.import_episode(ep, out_ep, verify_ownership=stale_run.verify_ownership)
        assert ep_lookups == [] and sonarr_post_called == []

        # finish("downloaded") on stale_run marks run stale without overwriting generation-2 child in jobs.json.
        stale_run.finish("downloaded")
        assert stale_run.card["outcome"] == "stale"
        assert stale_run.card["stale_result"] is True
        gen2_child = store.get_job(batch_s).children[0]
        assert gen2_child.attempt_generation == 2
        assert gen2_child.attempt_job_id == "55555555-5555-4555-8555-555555555555"
        assert gen2_child.state == "queued"
    finally:
        sync.COORDINATOR.close_workers()
        worker.close()


def test_uncertain_submission_and_restart_reconciliation_on_worker(tmp_path, monkeypatch):
    sync, web, downloads = _reload_modules(tmp_path, monkeypatch)
    worker = MockWorkerHTTP(downloads)
    try:
        _configure_worker(sync, worker, service="RTLP")
        (tmp_path / "config.yaml").write_text(
            f"settings: {{workers: {json.dumps(sync.SETTINGS['workers'])}}}\n"
            "service_defaults:\n  RTLP: {worker: eu-worker}\n",
            encoding="utf-8",
        )
        now = datetime.now(timezone.utc)
        adopted_id = "66666666-6666-4666-8666-666666666666"
        staging_dir = downloads / ".downstream-staging" / "recover-run"
        staging_dir.mkdir(parents=True)
        (staging_dir / "adopted.mkv").write_bytes(b"recovered-video")
        remote_staging = f"{worker.worker_downloads}/.downstream-staging/recover-run"
        worker.jobs_data[adopted_id] = {
            "job_id": adopted_id,
            "service": "RTLP",
            "title_id": "movie",
            "created_time": now.isoformat(),
            "status": "completed",
            "parameters": {"output_dir": remote_staging},
            "output_files": ["adopted.mkv"],
        }

        out_dir = downloads / "recovered-out"
        req = jobs.DirectDownloadRequest(
            "RTLP", "movie", (jobs.DirectItemRequest("r1", None, "Recovered"),), output_dir=str(out_dir)
        ).to_normalized_request(downloads)
        store = sync.job_store()
        batch = store.admit(req).job_id
        submission = jobs.Submission("eu-worker", "RTLP", "movie", remote_staging, (), now)
        store.set_child_submission(batch, "direct:RTLP:movie:r1", submission)

        # Restart reconciliation adopts running/completed worker attempt with zero duplicate POST /api/download.
        assert web.resume_queue() == 1
        web.sync_threads[-1].join(5)
        assert not web.sync_threads[-1].is_alive()
        assert worker.start_count() == 0
        job = store.get_job(batch)
        assert job.state == "completed"
        assert job.children[0].attempt_history == (adopted_id,)
        assert (out_dir / "adopted.mkv").read_bytes() == b"recovered-video"

        # Unreachable worker during pending submission pauses cleanly rather than resubmitting.
        worker.close()
        b_unreach = store.admit(
            jobs.DirectDownloadRequest(
                "RTLP", "movie-2", (jobs.DirectItemRequest("r2", None, "Unreach"),), output_dir=str(downloads / "u2")
            ).to_normalized_request(downloads)
        ).job_id
        child_u2 = store.set_child_submission(
            b_unreach,
            "direct:RTLP:movie-2:r2",
            jobs.Submission("eu-worker", "RTLP", "movie-2", remote_staging, (), datetime.now(timezone.utc)),
        ).children[0]
        obs = sync.probe_attempt(child_u2, "eu-worker")
        assert obs.status == "unreachable"
    finally:
        sync.COORDINATOR.close_workers()
        if worker._thread.is_alive():
            worker.close()


def test_control_and_log_routes_forward_to_owning_worker(tmp_path, monkeypatch):
    sync, web, downloads = _reload_modules(tmp_path, monkeypatch)
    worker = MockWorkerHTTP(downloads)
    try:
        cfg = _configure_worker(sync, worker, service="RTLP")
        stored = web.read_config()
        stored["auth"] = {"password": web.hash_password("pw"), "secret": "s1"}
        stored["settings"] = {**stored["settings"], "workers": cfg["settings"]["workers"], "downloads": str(downloads)}
        web.write_config(stored)
        web.sonarr_sync.SETTINGS["workers"] = cfg["settings"]["workers"]

        worker_job_id = "77777777-7777-4777-8777-777777777777"
        worker.jobs_data[worker_job_id] = {"job_id": worker_job_id, "status": "downloading"}
        worker.logs = [{"timestamp": "2026-12-14T00:00:00Z", "level": "INFO", "message": "worker log line"}]

        run_id = "20261214-010101-000001-111-S02E05"
        sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        (sync.RUNS_DIR / f"{run_id}.json").write_text(
            json.dumps(
                {
                    "id": run_id,
                    "job_id": worker_job_id,
                    "backend": "eu-worker",
                    "prompt": {"id": "p1", "ask": "OTP"},
                    "live": {"status": "downloading"},
                }
            ),
            encoding="utf-8",
        )
        sync.EpisodeRun.active.add(run_id)

        async def go():
            h = {"X-DownStream": "1"}
            async with TestClient(TestServer(web.app)) as client:
                assert (await client.post("/api/login", json={"password": "pw"}, headers=h)).status == 200

                r_log = await client.get("/api/downloader/log?worker=eu-worker", headers=h)
                assert r_log.status == 200
                assert "worker log line" in (await r_log.json())["log"]

                r_unknown = await client.get("/api/downloader/log?worker=missing", headers=h)
                assert r_unknown.status == 404

                r_ans = await client.post(f"/api/runs/{run_id}/input", json={"response": "654321"}, headers=h)
                assert r_ans.status == 200 and (await r_ans.json()) == {"sent": True}

                r_cancel = await client.post(f"/api/downloader/jobs/{worker_job_id}/cancel?worker=eu-worker", headers=h)
                assert r_cancel.status == 200 and (await r_cancel.json()) == {"cancelling": True}

                r_stop = await client.post(f"/api/runs/{run_id}/stop", headers=h)
                assert r_stop.status == 200 and (await r_stop.json()) == {"stopping": True}

        asyncio.run(go())
        assert (worker_job_id, "654321") in worker.inputs
        assert worker.cancelled.count(worker_job_id) == 2
        sync.EpisodeRun.active.discard(run_id)
    finally:
        sync.COORDINATOR.close_workers()
        worker.close()


def test_retrying_stop_before_submit_does_not_hit_attempt_conflict(tmp_path, monkeypatch):
    sync, _, downloads = _reload_modules(tmp_path, monkeypatch)
    worker = MockWorkerHTTP(downloads)
    try:
        _configure_worker(sync, worker, service="RTLP")

        def fail_get(_job_id: str, _payload: dict) -> dict | None:
            return {"status": "failed", "error_message": "HTTP 502 Bad Gateway"}

        worker.on_get = fail_get
        out = downloads / "retry-stop"
        out.mkdir(parents=True, exist_ok=True)
        req = jobs.DirectDownloadRequest(
            "RTLP", "movie-retry", (jobs.DirectItemRequest("r1", None, "Retry Stop"),), output_dir=str(out)
        ).to_normalized_request(downloads)
        store = sync.job_store()
        batch = store.admit(req).job_id
        child = store.get_job(batch).children[0]
        run = sync.EpisodeRun(
            {},
            {"service": "RTLP", "episode": "Retry Stop", "direct": True},
            "direct",
            batch=batch,
            direct_child=child,
        )

        def stop_on_sleep(_: float) -> None:
            sync.stop_waiting_runs([run.id])

        try:
            sync.run_job_retrying(
                {
                    "service": "RTLP",
                    "title_id": "movie-retry",
                    "output_dir": f"{worker.worker_downloads}/retry-stop",
                },
                run,
                sleep=stop_on_sleep,
                backend="eu-worker",
            )
        except sync.JobFailed as exc:
            assert exc.status == "cancelled"
            run.finish("stopped")

        assert worker.start_count() == 1
        assert run.card["outcome"] == "stopped"
        assert "stale_result" not in run.card
        saved_job = store.get_job(batch)
        assert saved_job is not None and saved_job.state == "cancelled"
        assert saved_job.children[0].state == "stopped"
    finally:
        sync.COORDINATOR.close_workers()
        worker.close()


@responses.activate
def test_fallback_service_preflight_failure_after_worker_attempt_does_not_strand_child(tmp_path, monkeypatch):
    sync, _, downloads = _reload_modules(tmp_path, monkeypatch)
    worker = MockWorkerHTTP(downloads)
    try:
        cfg = _configure_worker(sync, worker, service="RTLP")
        cfg["settings"]["workers"].append(
            {
                "name": "us-worker",
                "url": worker.url,
                "api_key": worker.api_key,
                "downloads": worker.worker_downloads,
                "enabled": False,
                "max_concurrent": 0,
            }
        )
        cfg.setdefault("service_defaults", {})["ATVP"] = {"worker": "us-worker"}
        cfg["series"] = {
            111: {
                "service": "RTLP",
                "title": "https://rtl/show",
                "since": SINCE,
                "fallback": {"service": "ATVP", "title": "https://atvp/show"},
            }
        }
        sync.SETTINGS["workers"] = cfg["settings"]["workers"]
        sync.CONFIG_FILE.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

        def empty_start(body: dict) -> dict:
            jid = "88888888-8888-4888-8888-888888888888"
            worker.jobs_data[jid] = {
                "job_id": jid,
                "service": body.get("service"),
                "title_id": body.get("title_id"),
                "created_time": datetime.now(timezone.utc).isoformat(),
                "status": "completed",
                "parameters": dict(body),
                "output_files": [],
            }
            return {"job_id": jid, "status": "queued", "created_time": datetime.now(timezone.utc).isoformat()}

        worker.on_start = empty_start
        ep = _episode(111, 2, 5, ep_id=101)
        ep["series"]["path"] = "/tv/Show"
        responses.get(f"{SONARR}/api/v5/episode/101", json={"hasFile": False, "monitored": True})
        monkeypatch.setattr(sync, "wrong_number", lambda *a, **kw: None)
        monkeypatch.setattr(sync, "by_title", lambda *a, **kw: None)
        monkeypatch.setattr(sync, "tracks_on_service", lambda *a, **kw: None)
        monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
        monkeypatch.setattr(sync, "library_space_problem", lambda *a, **kw: "")

        store = sync.job_store()
        batch = store.admit(jobs.NormalizedJobRequest(None, None, (jobs.episode_item(None, 101),), {}, None)).job_id
        assert sync.sync(sync.read_file(), {}, [ep], batch=batch, manual=True, kind="manual") == 1
        saved_jobs = sync.job_store().load()
        assert len(saved_jobs) == 1
        assert saved_jobs[0].state == "failed"
        assert saved_jobs[0].children[0].state == "failed"
        cards = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json") if p.stat().st_size]
        assert cards and cards[0]["outcome"] == "failed"
        assert "stale_result" not in cards[0]
    finally:
        sync.COORDINATOR.close_workers()
        worker.close()


def test_removed_worker_inflight_stop_and_post_restart_failure(tmp_path, monkeypatch):
    sync, web, downloads = _reload_modules(tmp_path, monkeypatch)
    worker = MockWorkerHTTP(downloads)
    try:
        monkeypatch.setattr(web, "resume_queue", lambda *a, **kw: 0)
        cfg = _configure_worker(sync, worker, service="RTLP")
        stored = web.read_config()
        stored["auth"] = {"password": web.hash_password("pw"), "secret": "s1"}
        stored["settings"] = {**stored["settings"], "workers": cfg["settings"]["workers"], "downloads": str(downloads)}
        stored["service_defaults"] = {"RTLP": {"options": {}, "service_options": {}, "worker": "eu-worker"}}
        web.write_config(stored)
        web.sonarr_sync.SETTINGS["workers"] = cfg["settings"]["workers"]
        # Prime cached HTTP client before removing worker from config.yaml.
        assert sync.COORDINATOR.resolve_engine("eu-worker") is not None

        j1_id = "99999999-9999-4999-8999-999999999991"
        j2_id = "99999999-9999-4999-8999-999999999992"
        worker.jobs_data[j1_id] = {"job_id": j1_id, "status": "downloading"}
        worker.jobs_data[j2_id] = {"job_id": j2_id, "status": "downloading"}

        store = sync.job_store()
        b1 = store.admit(
            jobs.DirectDownloadRequest(
                "RTLP", "m1", (jobs.DirectItemRequest("a", None, "A"),), output_dir=str(downloads / "out1")
            ).to_normalized_request(downloads)
        ).job_id
        store.start_child_attempt(b1, "direct:RTLP:m1:a", j2_id, backend="eu-worker")

        b2 = store.admit(
            jobs.DirectDownloadRequest(
                "RTLP", "m2", (jobs.DirectItemRequest("b", None, "B"),), output_dir=str(downloads / "out2")
            ).to_normalized_request(downloads)
        ).job_id
        store.start_child_attempt(b2, "direct:RTLP:m2:b", "uncached-attempt", backend="eu-worker")

        sync.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        run1 = "20261214-010101-000001-111-S02E05"
        (sync.RUNS_DIR / f"{run1}.json").write_text(
            json.dumps({"id": run1, "job_id": j1_id, "backend": "eu-worker", "live": {"status": "downloading"}}),
            encoding="utf-8",
        )
        sync.EpisodeRun.active.add(run1)

        run2 = "20261214-010102-000002-111-S02E06"
        (sync.RUNS_DIR / f"{run2}.json").write_text(
            json.dumps(
                {
                    "id": run2,
                    "batch": b2,
                    "childId": "direct:RTLP:m2:b",
                    "job_id": "uncached-attempt",
                    "backend": "eu-worker",
                    "outcome": "running",
                    "step": "downloading",
                    "live": {"status": "downloading"},
                }
            ),
            encoding="utf-8",
        )
        sync.EpisodeRun.active.add(run2)

        # Delete worker from config completely while attempts are still in flight.
        removed_cfg = web.read_config()
        removed_cfg["settings"]["workers"] = []
        removed_cfg["service_defaults"] = {}
        web.write_config(removed_cfg)
        web.sonarr_sync.SETTINGS["workers"] = []

        async def go():
            h = {"X-DownStream": "1"}
            async with TestClient(TestServer(web.app)) as client:
                assert (await client.post("/api/login", json={"password": "pw"}, headers=h)).status == 200
                r_stop_run = await client.post(f"/api/runs/{run1}/stop", headers=h)
                assert r_stop_run.status == 200 and (await r_stop_run.json()) == {"stopping": True}

                r_stop_job = await client.post(f"/api/jobs/{b1}/stop", headers=h)
                assert r_stop_job.status == 200 and (await r_stop_job.json())["cancelled"] == 1

                # Drop cached worker engines to simulate a restart after worker removal.
                sync.COORDINATOR.close_workers()
                r_uncached_run = await client.post(f"/api/runs/{run2}/stop", headers=h)
                assert r_uncached_run.status == 502

                r_uncached_job = await client.post(f"/api/jobs/{b2}/stop", headers=h)
                assert r_uncached_job.status == 502

        asyncio.run(go())
        assert j1_id in worker.cancelled and j2_id in worker.cancelled
        stopped_job = store.get_job(b1)
        assert stopped_job is not None and stopped_job.state == "cancelled"
        assert stopped_job.children[0].state == "stopped"
        child_2 = store.get_job(b2).children[0]
        assert sync.abandon_retained_audio_attempt(b2, child_2, "eu-worker") is False
        sync.EpisodeRun.active.discard(run1)
        sync.EpisodeRun.active.discard(run2)
    finally:
        sync.COORDINATOR.close_workers()
        worker.close()


def test_restart_recovery_remote_worker_archive_skip_finishes_kept(tmp_path, monkeypatch):
    sync, web, downloads = _reload_modules(tmp_path, monkeypatch)
    worker = MockWorkerHTTP(downloads)
    try:
        _configure_worker(sync, worker, service="RTLP")
        (tmp_path / "config.yaml").write_text(
            f"settings: {{workers: {json.dumps(sync.SETTINGS['workers'])}}}\n"
            "service_defaults:\n  RTLP: {worker: eu-worker}\n",
            encoding="utf-8",
        )
        now = datetime.now(timezone.utc)
        adopted_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        staging_dir = downloads / ".downstream-staging" / "skip-run"
        staging_dir.mkdir(parents=True)
        remote_staging = f"{worker.worker_downloads}/.downstream-staging/skip-run"
        worker.jobs_data[adopted_id] = {
            "job_id": adopted_id,
            "service": "RTLP",
            "title_id": "movie-skip",
            "created_time": now.isoformat(),
            "status": "completed",
            "parameters": {"output_dir": remote_staging},
            "output_files": [],
            "already_present": [{"reason": "already_present", "title": "Episode 1"}],
        }

        out_dir = downloads / "skip-out"
        req = jobs.DirectDownloadRequest(
            "RTLP", "movie-skip", (jobs.DirectItemRequest("s1", None, "Skipped"),), output_dir=str(out_dir)
        ).to_normalized_request(downloads)
        store = sync.job_store()
        batch = store.admit(req).job_id
        store.set_child_submission(
            batch,
            "direct:RTLP:movie-skip:s1",
            jobs.Submission("eu-worker", "RTLP", "movie-skip", remote_staging, (), now),
        )

        assert web.resume_queue() == 1
        web.sync_threads[-1].join(5)
        assert not web.sync_threads[-1].is_alive()
        job = store.get_job(batch)
        assert job is not None and job.state == "completed"
        assert not staging_dir.exists()
        cards = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*.json") if p.stat().st_size]
        assert len(cards) == 1 and cards[0]["outcome"] == "kept"
    finally:
        sync.COORDINATOR.close_workers()
        worker.close()


def test_seen_by_worker_empty_downloads_uses_local_folder_over_downloader_downloads(tmp_path, monkeypatch):
    sync, _, downloads = _reload_modules(tmp_path, monkeypatch)
    sync.SETTINGS["downloader_downloads"] = "/builtin/other/dl"
    sync.SETTINGS["workers"] = [
        {
            "name": "eu-worker",
            "url": "http://127.0.0.1:8786",
            "api_key": "",
            "downloads": "",
            "enabled": True,
            "max_concurrent": 0,
        }
    ]
    target = downloads / "show"
    assert sync.seen_by_worker("eu-worker", target) == str(target)


def test_staging_symlink_escape_rejected(tmp_path, monkeypatch):
    sync, _, downloads = _reload_modules(tmp_path, monkeypatch)
    outside = tmp_path / "outside-secret"
    outside.mkdir()
    secret_file = outside / "config.yaml"
    secret_file.write_text("top-secret", encoding="utf-8")
    staging_root = downloads / ".downstream-staging"
    staging_root.mkdir(parents=True)
    symlink_stage = staging_root / "run-escape"
    symlink_stage.symlink_to(outside)
    out = downloads / "target"
    req = jobs.DirectDownloadRequest(
        "RTLP", "escape-movie", (jobs.DirectItemRequest("e1", None, "Escape"),), output_dir=str(out)
    ).to_normalized_request(downloads)
    store = sync.job_store()
    batch = store.admit(req).job_id
    child = store.get_job(batch).children[0]
    run = sync.EpisodeRun(
        {}, {"service": "RTLP"}, "direct", batch=batch, direct_child=child, coordinator=sync.COORDINATOR
    )
    try:
        with pytest.raises(sync.JobFailed, match="Invalid staging directory"):
            sync._publish_staged_direct_outputs(
                run,
                symlink_stage,
                out,
                ["config.yaml"],
                str(symlink_stage),
                require_video=False,
            )
        assert secret_file.exists() and not (out / "config.yaml").exists()

        # Also reject a symlinked .downstream-staging root itself before resolution.
        symlink_stage.unlink()
        staging_root.rmdir()
        staging_root.symlink_to(outside)
        nested = outside / "run-nested"
        nested.mkdir()
        (nested / "secret.mkv").write_bytes(b"secret")
        with pytest.raises(sync.JobFailed, match="Invalid staging directory"):
            sync._validate_staging_dir(staging_root / "run-nested", sync.COORDINATOR)
    finally:
        run.finish("failed", "rejected")


def test_admission_cdm_checks_route_to_selected_worker(tmp_path, monkeypatch):
    sync, web, downloads = _reload_modules(tmp_path, monkeypatch)
    worker = MockWorkerHTTP(downloads, services=["RTLP"], api_key="wk-cdm")
    worker.cdm_config = {"RTLP": "worker_l3"}
    try:
        # Built-in engine has a non-empty CDM map without RTLP or default.
        fake_builtin = FakeEngine(
            config=EngineConfig(dl={}, cdm={"ATVP": "main_l3"}, serve={}, services=["ATVP", "RTLP"], remote_services=[])
        )
        sync.COORDINATOR.set_engine(fake_builtin)
        sync.ENGINE = sync.COORDINATOR.engine
        cfg = web.read_config()
        cfg["settings"]["workers"] = [
            {
                "name": "cdm-worker",
                "url": worker.url,
                "api_key": "wk-cdm",
                "downloads": worker.worker_downloads,
                "enabled": True,
                "max_concurrent": 0,
            }
        ]
        cfg["service_defaults"] = {"RTLP": {"worker": "cdm-worker"}}
        cfg["series"] = {101: {"service": "RTLP", "title": "show-1"}}
        web.write_config(cfg)
        sync.SETTINGS.update(cfg["settings"])

        # Main alone refuses RTLP, but admission checks route RTLP to cdm-worker and succeed.
        assert sync.no_cdm("RTLP")
        req = jobs.DirectDownloadRequest(
            "RTLP", "movie-1", (jobs.DirectItemRequest("m1", None, "Movie"),), output_dir=str(downloads / "m1")
        ).to_normalized_request(downloads)
        web.check_direct_job(req)
        assert web.cdm_refusal([1]) == ""

        # If worker also lacks RTLP CDM, admission check rejects cleanly.
        worker.cdm_config = {"ATVP": "other_only"}
        with pytest.raises(aioweb.HTTPBadRequest):
            web.check_direct_job(req)
    finally:
        sync.COORDINATOR.close_workers()
        worker.close()


def test_worker_repoint_blocked_while_active_and_bound_attempt_stays_pinned(tmp_path, monkeypatch):
    sync, web, downloads = _reload_modules(tmp_path, monkeypatch)
    w_old = MockWorkerHTTP(downloads, worker_downloads="/old-dl", services=["RTLP"], api_key="old-key")
    w_new = MockWorkerHTTP(downloads, worker_downloads="/new-dl", services=["RTLP"], api_key="new-key")
    try:
        cfg = web.read_config()
        cfg["settings"]["workers"] = [
            {
                "name": "eu-worker",
                "url": w_old.url,
                "api_key": "old-key",
                "downloads": "/old-dl",
                "enabled": True,
                "max_concurrent": 0,
            }
        ]
        cfg["service_defaults"] = {"RTLP": {"worker": "eu-worker"}}
        web.write_config(cfg)
        sync.SETTINGS.update(cfg["settings"])

        old_eng = sync.COORDINATOR.worker_engine("eu-worker")
        jid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        w_old.jobs_data[jid] = {
            "job_id": jid,
            "service": "RTLP",
            "title_id": "m1",
            "status": "downloading",
            "progress": 42,
        }
        sync.COORDINATOR.bind_attempt(jid, "eu-worker", old_eng, "/old-dl")
        req = jobs.DirectDownloadRequest(
            "RTLP", "m1", (jobs.DirectItemRequest("a", None, "A"),), output_dir=str(downloads / "out")
        ).to_normalized_request(downloads)
        store = sync.job_store()
        batch = store.admit(req).job_id
        store.start_child_attempt(batch, "direct:RTLP:m1:a", jid, backend="eu-worker")

        # API save rejects repointing url/downloads while active attempt exists.
        with pytest.raises(aioweb.HTTPConflict) as exc_info:
            web._reject_repointed_active_workers(
                cfg["settings"]["workers"],
                [{**cfg["settings"]["workers"][0], "url": w_new.url}],
                sync.COORDINATOR,
            )
        assert "Cannot change worker eu-worker" in (exc_info.value.text or "")

        # Even if config is mutated externally, bound attempt stays pinned to w_old and /old-dl.
        sync.SETTINGS["workers"] = [{**cfg["settings"]["workers"][0], "url": w_new.url, "downloads": "/new-dl"}]
        _ = sync.COORDINATOR.worker_engine("eu-worker")
        child = store.get_job(batch).children[0]
        obs = sync.probe_attempt(child, "eu-worker")
        assert obs.status == "downloading"
        assert sync.seen_by_worker("eu-worker", downloads / "sub", job_id=jid) == "/old-dl/sub"
        sync.COORDINATOR.unbind_attempt(jid)
    finally:
        sync.COORDINATOR.close_workers()
        w_old.close()
        w_new.close()


def test_publish_rejects_directory_collision_handles_exdev_and_keeps_unconfirmed_staging(tmp_path, monkeypatch):
    import errno

    sync, _, downloads = _reload_modules(tmp_path, monkeypatch)
    out = downloads / "target"
    out.mkdir(parents=True)
    # 1. Existing directory at destination filename must be rejected even under replace.
    existing_dir = out / "movie.mkv"
    existing_dir.mkdir()
    sentinel = existing_dir / "keep.txt"
    sentinel.write_text("do-not-delete", encoding="utf-8")
    stage = downloads / ".downstream-staging" / "dir-collide"
    stage.mkdir(parents=True)
    (stage / "movie.mkv").write_bytes(b"new-video")
    req = jobs.DirectDownloadRequest(
        "RTLP", "dir-m", (jobs.DirectItemRequest("d1", None, "Dir"),), output_dir=str(out)
    ).to_normalized_request(downloads)
    store = sync.job_store()
    batch = store.admit(req).job_id
    child = store.get_job(batch).children[0]
    run = sync.EpisodeRun(
        {}, {"service": "RTLP"}, "direct", batch=batch, direct_child=child, coordinator=sync.COORDINATOR
    )
    try:
        with pytest.raises(sync.JobFailed, match="Destination path is a directory"):
            sync._publish_staged_direct_outputs(
                run, stage, out, ["movie.mkv"], str(stage), require_video=False, policy="replace"
            )
        assert existing_dir.is_dir() and sentinel.read_text(encoding="utf-8") == "do-not-delete"

        # 2. Cross-device EXDEV on os.replace falls back to stage_beside + os.replace cleanly.
        out_exdev = downloads / "exdev-out"
        out_exdev.mkdir()
        (out_exdev / "clip.mkv").write_bytes(b"old-clip")
        stage_exdev = downloads / ".downstream-staging" / "exdev-run"
        stage_exdev.mkdir(parents=True)
        (stage_exdev / "clip.mkv").write_bytes(b"new-clip")
        real_replace = os.replace

        def exdev_across_stage(src, dst):
            if ".downstream-staging" in str(src) or ".downstream-staging" in str(dst):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real_replace(src, dst)

        monkeypatch.setattr(os, "replace", exdev_across_stage)
        outcome, published = sync._publish_staged_direct_outputs(
            run, stage_exdev, out_exdev, ["clip.mkv"], str(stage_exdev), require_video=False, policy="replace"
        )
        assert outcome == "downloaded" and published == [str(out_exdev / "clip.mkv")]
        assert (out_exdev / "clip.mkv").read_bytes() == b"new-clip"
        assert not (stage_exdev / "clip.mkv").exists()
        assert not list(out_exdev.glob(".downstream-backup-*"))

        # 3. Pending durable submission keeps _has_unconfirmed_attempt True so staging is preserved.
        assert not sync._has_unconfirmed_attempt(run)
        store.set_child_submission(
            batch,
            child.id,
            jobs.Submission("eu-worker", "RTLP", "dir-m", str(stage), (), datetime.now(timezone.utc)),
        )
        assert sync._has_unconfirmed_attempt(run)
    finally:
        run.finish("failed", "cleanup")


def test_keep_both_numbers_companions_with_their_video(tmp_path, monkeypatch):
    sync, _, downloads = _reload_modules(tmp_path, monkeypatch)
    out = downloads / "keep-both"
    out.mkdir(parents=True)
    (out / "movie.mkv").write_bytes(b"old-video")
    (out / "movie.en.srt").write_bytes(b"old-subs")
    run = sync.EpisodeRun(_episode(), {"service": "RTLP"}, "direct")

    def stage(name: str) -> Path:
        staging = downloads / ".downstream-staging" / name
        staging.mkdir(parents=True)
        (staging / "movie.mkv").write_bytes(b"new-video")
        (staging / "movie.en.srt").write_bytes(b"new-subs")
        (staging / "movie.en.AAC.m4a").write_bytes(b"new-audio")
        (staging / "other.en.srt").write_bytes(b"other-subs")
        return staging

    # 1. Sidecars and standalone tracks follow the numbered video, unrelated files keep their names.
    staging = stage("kb-1")
    outcome, published = sync._publish_staged_direct_outputs(
        run, staging, out, ["movie.mkv"], str(staging), require_video=True, policy="keep_both"
    )
    assert outcome == "downloaded"
    assert sorted(Path(p).name for p in published) == [
        "movie (1).en.AAC.m4a",
        "movie (1).en.srt",
        "movie (1).mkv",
        "other.en.srt",
    ]
    assert (out / "movie.mkv").read_bytes() == b"old-video"
    assert (out / "movie.en.srt").read_bytes() == b"old-subs"
    assert (out / "movie (1).en.srt").read_bytes() == b"new-subs"
    assert (out / "movie (1).en.AAC.m4a").read_bytes() == b"new-audio"

    # 2. A number one of the companions already holds is passed over for the whole group.
    (out / "movie (1).mkv").unlink()
    (out / "other.en.srt").unlink()
    staging = stage("kb-2")
    _, published = sync._publish_staged_direct_outputs(
        run, staging, out, ["movie.mkv"], str(staging), require_video=True, policy="keep_both"
    )
    assert sorted(Path(p).name for p in published) == [
        "movie (2).en.AAC.m4a",
        "movie (2).en.srt",
        "movie (2).mkv",
        "other.en.srt",
    ]
    assert (out / "movie (1).en.srt").read_bytes() == b"new-subs"
    assert (out / "movie (2).mkv").read_bytes() == b"new-video"


def test_keep_both_reserves_each_video_group_whole(tmp_path, monkeypatch):
    sync, _, downloads = _reload_modules(tmp_path, monkeypatch)
    out = downloads / "keep-both-groups"
    out.mkdir(parents=True)
    (out / "movie.mkv").write_bytes(b"old-video")
    run = sync.EpisodeRun(_episode(), {"service": "RTLP"}, "direct")
    staging = downloads / ".downstream-staging" / "kb-groups"
    staging.mkdir(parents=True)
    files = {
        "movie.mkv": b"a-video",
        "movie.en.srt": b"a-subs",
        "movie (1).mp4": b"b-video",
        "movie (1).en.srt": b"b-subs",
    }
    for name, data in files.items():
        (staging / name).write_bytes(data)

    # The first video's numbered subtitle name is held for it, so the second video moves on with its own.
    _, published = sync._publish_staged_direct_outputs(
        run, staging, out, ["movie.mkv", "movie (1).mp4"], str(staging), require_video=True, policy="keep_both"
    )
    assert sorted(Path(p).name for p in published) == [
        "movie (1) (1).en.srt",
        "movie (1) (1).mp4",
        "movie (1).en.srt",
        "movie (1).mkv",
    ]
    assert (out / "movie.mkv").read_bytes() == b"old-video"
    assert (out / "movie (1).mkv").read_bytes() == b"a-video"
    assert (out / "movie (1).en.srt").read_bytes() == b"a-subs"
    assert (out / "movie (1) (1).mp4").read_bytes() == b"b-video"
    assert (out / "movie (1) (1).en.srt").read_bytes() == b"b-subs"


def test_keep_both_group_shares_one_stem_at_the_name_limit(tmp_path, monkeypatch):
    sync, _, downloads = _reload_modules(tmp_path, monkeypatch)
    out = downloads / "keep-both-long"
    out.mkdir(parents=True)
    run = sync.EpisodeRun(_episode(), {"service": "RTLP"}, "direct")

    def publish(name: str, *files: str) -> list[str]:
        staging = downloads / ".downstream-staging" / name
        staging.mkdir(parents=True)
        for file in files:
            (staging / file).write_bytes(b"new")
        _, published = sync._publish_staged_direct_outputs(
            run, staging, out, [files[0]], str(staging), require_video=True, policy="keep_both"
        )
        return sorted(Path(p).name for p in published)

    # 1. A 252-byte video and its 255-byte subtitle are cut to one stem that fits the longer name.
    stem = "m" * 248
    (out / f"{stem}.mkv").write_bytes(b"old")
    assert publish("long-1", f"{stem}.mkv", f"{stem}.en.srt") == [f"{stem[:244]} (1).en.srt", f"{stem[:244]} (1).mkv"]

    # 2. A taken sidecar numbers its free video with it.
    (out / "movie.en.srt").write_bytes(b"old-subs")
    assert publish("long-2", "movie.mkv", "movie.en.srt") == ["movie (1).en.srt", "movie (1).mkv"]
    assert not (out / "movie.mkv").exists()

    # 3. A sidecar name with no room left for a number is refused instead of searched forever.
    tail = f".{'x' * 249}.srt"
    (out / "a.mkv").write_bytes(b"old")
    (out / f"a{tail}").write_bytes(b"old")
    with pytest.raises(sync.JobFailed, match="already exists"):
        publish("long-3", "a.mkv", f"a{tail}")


def test_publication_lost_to_a_full_disk_is_downloaded_again(tmp_path, monkeypatch):
    sync, _, downloads = _reload_modules(tmp_path, monkeypatch)
    worker = MockWorkerHTTP(downloads)
    try:
        _configure_worker(sync, worker, service="RTLP")
        (tmp_path / "config.yaml").write_text(
            f"settings: {{workers: {json.dumps(sync.SETTINGS['workers'])}}}\n"
            "service_defaults:\n  RTLP: {worker: eu-worker}\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(sync, "no_cdm", lambda *a, **kw: "")
        disk_full = {"now": False}
        touch, move = Path.touch, sync._move_with_exdev_fallback

        def full(*_):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(
            Path,
            "touch",
            lambda self, *a, **kw: (
                full() if disk_full["now"] and self.parent.name == ".downstream-staging" else touch(self, *a, **kw)
            ),
        )
        monkeypatch.setattr(sync, "_move_with_exdev_fallback", lambda *a: full() if disk_full["now"] else move(*a))
        store = sync.job_store()
        out = downloads / "receipt-out"
        out.mkdir()
        bodies: list[dict] = []
        receipts: set[str] = set()
        results: dict[str, dict] = {}

        def download(body: dict) -> dict:
            # The worker honors its completion receipt under --skip-existing unless force bypasses it.
            bodies.append(body)
            job_id = str(uuid.uuid4())
            if body.get("skip_existing") and not body.get("force") and body["title_id"] in receipts:
                present = [{"reason": "already_present", "title": "Film", "title_id": body["title_id"]}]
                results[job_id] = {"status": "completed", "output_files": [], "already_present": present}
            else:
                staging = worker.to_local(body["output_dir"])
                staging.mkdir(parents=True, exist_ok=True)
                (staging / "film.mkv").write_bytes(b"film-bytes")
                receipts.add(body["title_id"])
                results[job_id] = {"status": "completed", "output_files": ["film.mkv"]}
                disk_full["now"] = fill_after_download
            return {"job_id": job_id, "status": "queued", "created_time": datetime.now(timezone.utc).isoformat()}

        worker.on_start = download
        worker.on_get = lambda jid, p: results.get(jid)
        req = jobs.DirectDownloadRequest(
            "RTLP",
            "receipt-film",
            (jobs.DirectItemRequest("f", None, "Film"),),
            options={"--skip-existing": True},
            output_dir=str(out),
        ).to_normalized_request(downloads)
        batch = store.admit(req).job_id

        def attempt() -> str:
            sync.run_direct_child(store.get_job(batch), store.get_job(batch).children[0])
            return store.get_job(batch).state

        # 1. A disk already full stops the attempt before the worker downloads anything.
        disk_full["now"], fill_after_download = True, False
        assert attempt() == "failed"
        assert bodies == []

        # 2. The disk fills after the download: publication and every later write fail, the receipt stays.
        disk_full["now"], fill_after_download = False, True
        store.retry_item(batch, store.get_job(batch).children[0].id)
        assert attempt() == "failed"
        assert bodies[0].get("skip_existing") is True and not bodies[0].get("force")
        assert not (out / "film.mkv").exists()

        # 3. With space again, the retry bypasses the receipt and delivers the file instead of reporting it kept.
        disk_full["now"], fill_after_download = False, False
        store.retry_item(batch, store.get_job(batch).children[0].id)
        assert attempt() == "completed"
        assert bodies[1].get("force") is True
        assert (out / "film.mkv").read_bytes() == b"film-bytes"
        assert not [p for p in (downloads / ".downstream-staging").iterdir() if p.name.startswith(".")]
    finally:
        sync.COORDINATOR.close_workers()
        worker.close()

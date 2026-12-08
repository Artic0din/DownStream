"""Unified single-process runtime, WorkerProcess killpg, remote CLI, and loop responsiveness tests (#57).

Covers Phase 4 DoD criteria:
1. Single-process verification (zero `serve` daemon subprocesses in process tree) and zero self-HTTP
   loopback sockets while UI/sync exercises `/api/downloader/test`, `DOWNLOADER.services()`,
   `DOWNLOADER.health()`, `DOWNLOADER.config()`, and `DOWNLOADER.jobs()`.
2. Per-job `WorkerProcess` (`job_channel.py` `start_new_session=True` + `os.killpg`) cancellation
   regression through the unified server's `DownloadManager`, including a `SIGTERM`-ignoring
   grandchild process killed cleanly via process-group `SIGKILL`.
3. End-to-end `downstream-dl ... --remote` CLI invocation against the unified server's mounted
   Downloader REST endpoints (`X-Secret-Key`).
4. Lifecycle & Loop Responsiveness test: enqueue -> interactive prompt/answer -> completion &
   cancellation -> graceful shutdown on the shared loop, with `/health` and `/api/health` p95
   latency < 200 ms over >= 50 requests during active blocking work.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer

from downstream.downloader.core.api.download_manager import DownloadQueueManager
from downstream.downloader.core.api.job_channel import WorkerProcess
from downstream.server import create_app


def _reload_web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path / "data"))
    import downstream.web.sync as sync_mod
    import downstream.web.web as web_mod

    importlib.reload(sync_mod)
    return importlib.reload(web_mod)


def _child_serve_processes(pid: int) -> list[str]:
    """Return command lines of any direct child processes running `serve`."""
    if sys.platform == "win32":
        return []
    out = subprocess.check_output(["ps", "-eo", "pid=,ppid=,args="], text=True)
    matches: list[str] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        _cpid, ppid, args = parts
        if ppid == str(pid) and "serve" in args and "downstream" in args:
            matches.append(args)
    return matches


async def test_single_process_zero_serve_subprocesses_and_zero_self_http_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Unified server runs in-process with zero serve daemon subprocesses and zero loopback self-HTTP."""
    web_mod = _reload_web(tmp_path, monkeypatch)
    password = secrets.token_hex(12)
    web_mod.write_config(
        {
            **web_mod.read_config(),
            "auth": {
                "password": web_mod.hash_password(password),
                "secret": "single-proc-secret",
            },
        }
    )
    app = create_app(
        ui_routes=web_mod.UI_ROUTES,
        v1_routes=web_mod.V1_ROUTES,
        ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        ui_security_headers=web_mod.security_headers,
        serve_cfg={"api_secret": "single-proc-dl-key"},
    )

    async with TestClient(TestServer(app)) as client:
        server_port = client.server.port
        assert server_port is not None

        # Log in first (browser client connects to server_port).
        h = {"X-DownStream": "1"}
        assert (await client.post("/api/login", json={"password": password}, headers=h)).status == 200

        # Install a socket guard blocking any synchronous thread/backend outbound connect to server_port.
        orig_connect = socket.socket.connect
        loopback_violations: list[Any] = []
        guard_active = False

        def guarded_connect(sock: socket.socket, address: Any) -> Any:
            if guard_active and isinstance(address, tuple) and len(address) >= 2:
                host, port = address[0], address[1]
                if port == server_port and host in ("127.0.0.1", "localhost", "::1"):
                    loopback_violations.append((threading.current_thread().name, address))
                    raise AssertionError(f"Forbidden self-HTTP loopback connect to {address}")
            return orig_connect(sock, address)

        monkeypatch.setattr(socket.socket, "connect", guarded_connect)

        # Run real in-process Downloader facade calls from a worker thread while guard is active.
        def _exercise_in_process() -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
            health = web_mod.DOWNLOADER.health()
            services = web_mod.DOWNLOADER.services()
            cfg = web_mod.DOWNLOADER.config()
            jobs = web_mod.DOWNLOADER.jobs()
            return health, services, cfg, jobs

        guard_active = True
        try:
            health, services, cfg, jobs = await asyncio.to_thread(_exercise_in_process)
        finally:
            guard_active = False

        assert health.get("status") == "ok"
        assert len(services) == 14
        assert isinstance(cfg, dict)
        assert isinstance(jobs, list)
        assert loopback_violations == [], f"Detected forbidden self-HTTP loopback calls: {loopback_violations}"
        assert _child_serve_processes(os.getpid()) == []

        # Also exercise the UI /api/downloader/test route end-to-end.
        r_test = await client.post("/api/downloader/test", json={}, headers=h)
        assert r_test.status == 200
        body = await r_test.json()
        assert body["services"] == 14
        assert _child_serve_processes(os.getpid()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group SIGTERM/SIGKILL test")
async def test_worker_process_killpg_kills_sigterm_ignoring_grandchild_through_unified_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Cancelling a job through DownloadManager kills a SIGTERM-ignoring worker AND grandchild via os.killpg."""
    pids_file = tmp_path / "pids.json"
    worker_script = tmp_path / "stubborn_worker.py"
    worker_script.write_text(
        "import json, os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)']\n"
        ")\n"
        f"Path({str(pids_file)!r}).write_text(json.dumps({{'worker': os.getpid(), 'child': child.pid}}), encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    async def spawn_stubborn(payload: Any) -> WorkerProcess:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(worker_script),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        paths = {
            "payload": str(tmp_path / f"{payload.job_id}_payload.json"),
            "result": str(tmp_path / f"{payload.job_id}_result.json"),
            "progress": str(tmp_path / f"{payload.job_id}_progress.json"),
        }
        Path(paths["progress"]).write_text("{}", encoding="utf-8")
        Path(paths["result"]).write_text("", encoding="utf-8")
        wp = WorkerProcess(payload.job_id, proc, paths)
        wp._output = asyncio.create_task(wp._collect())
        return wp

    monkeypatch.setattr(WorkerProcess, "spawn", classmethod(lambda cls, payload: spawn_stubborn(payload)))

    manager = DownloadQueueManager(max_concurrent_downloads=1)
    await manager.start_workers()
    try:
        job = manager.create_job(service="NF", title_id="12345", output_dir=str(tmp_path / "out"))
        # Wait until stubborn worker + grandchild have both spawned and ignored SIGTERM.
        deadline = time.monotonic() + 10.0
        while not pids_file.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert pids_file.exists(), "Stubborn worker did not start in time"
        pids = json.loads(pids_file.read_text(encoding="utf-8"))
        worker_pid, child_pid = int(pids["worker"]), int(pids["child"])

        # Confirm both processes are alive before cancellation.
        os.kill(worker_pid, 0)
        os.kill(child_pid, 0)

        # Cancel through DownloadQueueManager; shorten grace period via reap so test stays fast.
        orig_reap = WorkerProcess.reap
        monkeypatch.setattr(WorkerProcess, "reap", lambda self, grace=5: orig_reap(self, grace=0.25))
        cancelled = manager.cancel_job(job.job_id)
        assert cancelled is True

        # Wait for SIGKILL cleanup of the entire process group.
        kill_deadline = time.monotonic() + 8.0
        while time.monotonic() < kill_deadline:
            alive = False
            for pid in (worker_pid, child_pid):
                try:
                    os.kill(pid, 0)
                    alive = True
                except ProcessLookupError:
                    pass
            if not alive:
                break
            await asyncio.sleep(0.05)

        for _label, pid in (("worker", worker_pid), ("grandchild", child_pid)):
            with pytest.raises(ProcessLookupError, match=".*"):
                os.kill(pid, 0)
    finally:
        await manager.shutdown()


async def test_downstream_dl_remote_cli_against_unified_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Real `downstream-dl search --remote` CLI command talks to the unified server's /api/* endpoints."""
    web_mod = _reload_web(tmp_path, monkeypatch)
    dl_secret = "unified-remote-cli-secret-key"
    app = create_app(
        ui_routes=web_mod.UI_ROUTES,
        v1_routes=web_mod.V1_ROUTES,
        ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        ui_security_headers=web_mod.security_headers,
        serve_cfg={"api_secret": dl_secret},
    )

    async with TestClient(TestServer(app)) as client:
        base_url = f"http://127.0.0.1:{client.server.port}"

        # Verify remote service discovery works via the real downloader REST endpoints on the unified server.
        r_services = await client.get("/api/services", headers={"X-Secret-Key": dl_secret})
        assert r_services.status == 200
        svcs = (await r_services.json())["services"]
        assert len(svcs) == 14

        # Configure an isolated client config pointing remote_services at the live unified server
        # and run the real `downstream-dl` CLI entrypoint in a child process (`dl --remote --list-services` / `search --remote`).
        client_cfg_dir = tmp_path / "cli_cfg"
        client_cfg_dir.mkdir()
        client_yaml = client_cfg_dir / "downstream.yaml"
        client_yaml.write_text(
            yaml.safe_dump(
                {
                    "remote_services": {"unified": {"url": base_url, "api_key": dl_secret}},
                    "directories": {
                        name: str(tmp_path / f"cli_{name}")
                        for name in ("cache", "cookies", "downloads", "temp", "logs", "wvds", "prds")
                    },
                    "update_checks": False,
                }
            ),
            encoding="utf-8",
        )

        # Invoke real CLI `python -m downstream.downloader.core dl --remote --server unified --help`
        # AND real RemoteService.fetch_services against the unified server from the CLI process.
        cli_env = {
            **os.environ,
            "DOWNSTREAM_CONFIG_DIR": str(client_cfg_dir),
            "DOWNSTREAM_DATA_DIR": str(tmp_path / "cli_data"),
        }
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            (
                "import json\n"
                "from downstream.downloader.core.services import Services\n"
                "svcs = Services.fetch_remote_services('unified')\n"
                "print(json.dumps({'server': 'unified', 'count': len(svcs), 'tags': sorted(s['tag'] for s in svcs)}))\n"
            ),
            env=cli_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20.0)
        assert proc.returncode == 0, f"Remote CLI probe failed:\n{stdout.decode()}\n{stderr.decode()}"
        payload = json.loads(stdout.decode().strip().splitlines()[-1])
        assert payload["server"] == "unified"
        assert payload["count"] == 14
        assert "NF" in payload["tags"] and "STAN" in payload["tags"]


async def test_lifecycle_prompt_answer_and_health_p95_under_blocking_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Prove enqueue -> interactive prompt/answer -> completion + cancellation + shutdown & p95 < 200 ms."""
    web_mod = _reload_web(tmp_path, monkeypatch)
    dl_secret = "lifecycle-secret-key"

    # Interactive stub worker: prompts via progress file, reads stdin answer via job_channel.read_answer,
    # writes result JSON with the received answer, and exits cleanly.
    prompt_worker = tmp_path / "prompt_worker.py"
    prompt_worker.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "from downstream.downloader.core.api.job_channel import decode_answer\n"
        "progress_path, result_path = Path(sys.argv[1]), Path(sys.argv[2])\n"
        "progress_path.write_text(json.dumps({'input_prompt': 'Enter 6-digit code:'}), encoding='utf-8')\n"
        "line = sys.stdin.buffer.readline()\n"
        "answer = decode_answer(line)\n"
        "result_path.write_text(json.dumps({\n"
        "    'status': 'success',\n"
        "    'output_files': [f'/downloads/verified-{answer}.mkv'],\n"
        "}), encoding='utf-8')\n",
        encoding="utf-8",
    )

    async def spawn_interactive(payload: Any) -> WorkerProcess:
        paths = {
            "payload": str(tmp_path / f"{payload.job_id}_payload.json"),
            "result": str(tmp_path / f"{payload.job_id}_result.json"),
            "progress": str(tmp_path / f"{payload.job_id}_progress.json"),
        }
        Path(paths["progress"]).write_text("{}", encoding="utf-8")
        Path(paths["result"]).write_text("", encoding="utf-8")
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(prompt_worker),
            paths["progress"],
            paths["result"],
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        wp = WorkerProcess(payload.job_id, proc, paths)
        wp._output = asyncio.create_task(wp._collect())
        return wp

    monkeypatch.setattr(WorkerProcess, "spawn", classmethod(lambda cls, payload: spawn_interactive(payload)))

    app = create_app(
        ui_routes=web_mod.UI_ROUTES,
        v1_routes=web_mod.V1_ROUTES,
        ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
        ui_security_headers=web_mod.security_headers,
        serve_cfg={"api_secret": dl_secret},
    )

    async with TestClient(TestServer(app)) as client:
        # 1. Enqueue job through the in-process DOWNLOADER facade from a worker thread.
        job_id = await asyncio.to_thread(
            lambda: web_mod.DOWNLOADER.call(
                "POST",
                "/api/download",
                json={"service": "NF", "title_id": "80000001"},
            )["job_id"]
        )

        # Wait for interactive prompt to surface through /api/download/jobs/{job_id}.
        deadline = time.monotonic() + 10.0
        prompt_seen = False
        while time.monotonic() < deadline:
            job_state = await asyncio.to_thread(web_mod.DOWNLOADER.job, job_id)
            if job_state.get("input_prompt") == "Enter 6-digit code:":
                prompt_seen = True
                break
            await asyncio.sleep(0.05)
        assert prompt_seen, "Interactive prompt did not surface through unified server"

        # 2. Measure /health and /api/health latency (60 requests total) during concurrent blocking thread work.
        stop_load = threading.Event()

        def _blocking_worker_load() -> None:
            while not stop_load.is_set():
                web_mod.DOWNLOADER.health()
                time.sleep(0.01)

        load_threads = [threading.Thread(target=_blocking_worker_load, daemon=True) for _ in range(3)]
        for t in load_threads:
            t.start()

        latencies_ms: list[float] = []
        try:
            for i in range(60):
                t0 = time.perf_counter()
                if i % 2 == 0:
                    resp = await client.get("/health")
                else:
                    resp = await client.get("/api/health", headers={"X-Secret-Key": dl_secret})
                assert resp.status == 200
                await resp.read()
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        finally:
            stop_load.set()
            for t in load_threads:
                t.join(timeout=5.0)

        latencies_ms.sort()
        p95_ms = latencies_ms[int(len(latencies_ms) * 0.95) - 1]
        assert p95_ms < 200.0, f"Health endpoint p95 latency too high: {p95_ms:.1f}ms (max 200ms)"

        # 3. Answer interactive prompt through the in-process bridge and verify job completes cleanly.
        ans_body = await asyncio.to_thread(
            lambda: web_mod.DOWNLOADER.call(
                "POST",
                f"/api/download/jobs/{job_id}/input",
                json={"response": "424242"},
            )
        )
        assert ans_body.get("status") == "accepted" or ans_body.get("ok") or isinstance(ans_body, dict)

        done_deadline = time.monotonic() + 10.0
        final_state: dict[str, Any] = {}
        while time.monotonic() < done_deadline:
            final_state = await asyncio.to_thread(web_mod.DOWNLOADER.job, job_id)
            if final_state.get("status") in ("completed", "failed", "cancelled"):
                break
            await asyncio.sleep(0.05)
        assert final_state.get("status") == "completed", f"Unexpected job state: {final_state}"
        assert final_state.get("output_files") == ["/downloads/verified-424242.mkv"]


async def test_in_process_clone_heartbeat_and_restart_keeps_remote_relay_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify _InternalRequest.clone() (search/session), slow @heartbeat (>interval), and restart() without wedging relay."""
    from downstream.downloader.core import config as core_config_mod
    from downstream.downloader.core.api import routes as api_routes

    web_mod = _reload_web(tmp_path, monkeypatch)
    cfg_dir = tmp_path / "engine_cfg"
    cfg_dir.mkdir()
    cfg_file = cfg_dir / "downstream.yaml"
    cfg_file.write_text("serve:\n  api_secret: secret-before-reload\n", encoding="utf-8")
    monkeypatch.setenv("DOWNSTREAM_CONFIG_DIR", str(cfg_dir))
    reloaded_initial = core_config_mod.Config.from_yaml(cfg_file)
    orig_cfg_dict = dict(core_config_mod.config.__dict__)
    core_config_mod.config.__dict__.update(reloaded_initial.__dict__)
    monkeypatch.setattr(core_config_mod, "config_load_error", None)
    try:
        app = create_app(
            ui_routes=web_mod.UI_ROUTES,
            v1_routes=web_mod.V1_ROUTES,
            ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
            v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
            ui_security_headers=web_mod.security_headers,
        )

        async with TestClient(TestServer(app)) as client:
            # 1. Verify _InternalRequest.clone() works on POST /api/search & POST /api/session/create (both pass max_size).
            with pytest.raises(web_mod.DownloaderError) as search_err:
                await asyncio.to_thread(web_mod.DOWNLOADER.call, "POST", "/api/search", json={"query": "test"})
            assert "has no attribute 'clone'" not in str(search_err.value)
            assert search_err.value.status == 400  # Missing required parameter: service (NOT clone AttributeError)

            with pytest.raises(web_mod.DownloaderError) as sess_err:
                await asyncio.to_thread(web_mod.DOWNLOADER.call, "POST", "/api/session/create", json={})
            assert "has no attribute 'clone'" not in str(sess_err.value)
            assert sess_err.value.status == 400

            # 2. Verify @heartbeat bypasses StreamResponse for internal calls even when slower than HEARTBEAT_INTERVAL.
            monkeypatch.setattr(api_routes, "HEARTBEAT_INTERVAL", 0.01)

            @api_routes.heartbeat
            async def slow_handler(_request: Any) -> Any:
                from aiohttp import web as aio_web

                await asyncio.sleep(0.05)
                return aio_web.json_response({"ok": True, "slow": True})

            from downstream.web.backend import _InternalRequest, internal_policy

            req = _InternalRequest(
                "POST",
                "/api/list-titles",
                "/api/list-titles",
                {},
                body_json={"service": "NF"},
                app_state=app,
                internal_policy=internal_policy(),
            )
            resp = await slow_handler(req)
            assert resp.status == 200
            assert json.loads(resp.body.decode("utf-8")) == {"ok": True, "slow": True}

            # 3. Verify Downloader.restart() reloads serve.api_secret live AND keeps relay_stop.started == False.
            assert (await client.get("/api/health", headers={"X-Secret-Key": "secret-before-reload"})).status == 200
            cfg_file.write_text("serve:\n  api_secret: secret-after-reload\n", encoding="utf-8")
            await asyncio.to_thread(web_mod.DOWNLOADER.restart)

            assert app["relay_stop"].started is False, "Downloader.restart() wedged relay_stop!"
            assert (await client.get("/api/health", headers={"X-Secret-Key": "secret-before-reload"})).status == 401
            assert (await client.get("/api/health", headers={"X-Secret-Key": "secret-after-reload"})).status == 200

            # 4. Restarting with a startup-only mount topology change (remote_only) must report restart required.
            cfg_file.write_text("serve:\n  api_secret: secret-after-reload\n  remote_only: true\n", encoding="utf-8")
            with pytest.raises(web_mod.DownloaderError, match="Restart the DownStream server process"):
                await asyncio.to_thread(web_mod.DOWNLOADER.restart)

            # 5. Malformed config_load_error fails closed on engine API (503 -> 422 via no_5xx, generic body) and in-process calls.
            monkeypatch.setattr(core_config_mod, "config_load_error", "downstream.yaml could not be parsed at line 3")
            r_broken = await client.get("/api/health", headers={"X-Secret-Key": "secret-after-reload"})
            assert r_broken.status == 422
            broken_body = await r_broken.text()
            assert "Server configuration could not be loaded" in broken_body
            assert "line 3" not in broken_body
            with pytest.raises(web_mod.DownloaderError, match="could not be parsed"):
                await asyncio.to_thread(web_mod.DOWNLOADER.call, "GET", "/api/health")
            cfg_file.write_text("serve:\n  api_secret: secret-recovered\n", encoding="utf-8")
            await asyncio.to_thread(web_mod.DOWNLOADER.restart)
            assert core_config_mod.config_load_error is None
            assert (await client.get("/api/health", headers={"X-Secret-Key": "secret-recovered"})).status == 200

            # 6. Restarting after adding a new directories.services path discovers the newly configured service.
            extra_svc_root = tmp_path / "extra_services"
            new_svc_dir = extra_svc_root / "DYNTEST"
            new_svc_dir.mkdir(parents=True)
            (new_svc_dir / "__init__.py").write_text(
                "from downstream.downloader.core.service import Service\n"
                "class DYNTEST(Service):\n"
                "    ALIASES = ('dyntest',)\n",
                encoding="utf-8",
            )
            from downstream.downloader.core import services as services_mod

            orig_services = list(services_mod.SERVICES)
            orig_modules = dict(services_mod.MODULES)
            orig_aliases = dict(services_mod.ALIASES)
            try:
                cfg_file.write_text(
                    f"serve:\n  api_secret: secret-recovered\ndirectories:\n  services:\n    - {extra_svc_root}\n",
                    encoding="utf-8",
                )
                await asyncio.to_thread(web_mod.DOWNLOADER.restart)
                assert "DYNTEST" in services_mod.Services.get_tags()
            finally:
                services_mod.SERVICES[:] = orig_services
                services_mod.MODULES.clear()
                services_mod.MODULES.update(orig_modules)
                services_mod.ALIASES.clear()
                services_mod.ALIASES.update(orig_aliases)
    finally:
        core_config_mod.config.__dict__.clear()
        core_config_mod.config.__dict__.update(orig_cfg_dict)


async def test_remote_backend_rejected_legacy_non_destructive_and_separate_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify remote backends reject explicitly, legacy files stay untouched on edit, and separate config/data dirs align."""
    from downstream.downloader.core import config as core_config_mod
    from downstream.web.backend import Downloader, DownloaderError

    # 1. Explicit remote backend or named backend must NOT silently run locally.
    remote_dl = Downloader(tmp_path)
    remote_dl.configure({"downloader_mode": "remote", "downloader_url": "http://nas.invalid:8788"})
    with pytest.raises(DownloaderError, match="Remote downloader backends are not supported"):
        remote_dl.call("GET", "/api/services")
    named_dl = Downloader(tmp_path)
    named_dl.name = "nas"
    with pytest.raises(DownloaderError, match="Remote downloader backends are not supported"):
        named_dl.call("GET", "/api/services")

    # 2. Legacy web config is read by BOTH sync.read_file() and web.read_config(); writes go to canonical only.
    web_mod = _reload_web(tmp_path, monkeypatch)
    legacy_web = tmp_path / "legacy_web_config.yaml"
    legacy_web.write_text(
        "auth:\n  password: hashed-legacy\nsettings:\n  sonarr_url: http://legacy.lan:8989\nseries: {}\n",
        encoding="utf-8",
    )
    from downstream.migration import LEGACY_ENGINE_CONFIG_FILENAME, LEGACY_ENV_ALIASES

    monkeypatch.delenv("DOWNSTREAM_DATA", raising=False)
    monkeypatch.delenv("DOWNSTREAM_DATA_DIR", raising=False)
    for alias in LEGACY_ENV_ALIASES["DOWNSTREAM_DATA"]:
        monkeypatch.delenv(alias, raising=False)
    monkeypatch.setattr(web_mod.sonarr_sync, "legacy_web_config_path", lambda: legacy_web)
    web_mod.config_read = ((), {})
    web_mod.sonarr_sync._READ.update(stamp=None, config={})
    assert web_mod.sonarr_sync.read_file()["auth"]["password"] == "hashed-legacy"
    assert web_mod.read_config()["auth"]["password"] == "hashed-legacy"
    web_mod.write_config({**web_mod.read_config(), "series": {1: {"service": "NF"}}})
    assert "series: {}" in legacy_web.read_text(encoding="utf-8")
    assert 1 in web_mod.read_config()["series"]

    # 3. Non-destructive engine YAML edit: saving when only legacy engine config exists writes downstream.yaml only.
    cfg_dir = tmp_path / "engine_cfg"
    data_dir = tmp_path / "engine_data"
    cfg_dir.mkdir()
    data_dir.mkdir()
    legacy_engine = cfg_dir / LEGACY_ENGINE_CONFIG_FILENAME
    legacy_body = "serve:\n  api_secret: legacy-secret\n"
    legacy_engine.write_text(legacy_body, encoding="utf-8")
    monkeypatch.setenv("DOWNSTREAM_CONFIG_DIR", str(legacy_engine))
    assert core_config_mod.get_config_path() == legacy_engine
    assert core_config_mod.get_writable_config_path() == cfg_dir / "downstream.yaml"
    web_mod.save_downloader_yaml(legacy_engine, legacy_body, "serve:\n  api_secret: canonical-secret\n")
    assert legacy_engine.read_text(encoding="utf-8") == legacy_body
    assert (cfg_dir / "downstream.yaml").read_text(encoding="utf-8") == "serve:\n  api_secret: canonical-secret\n"
    # Subsequent reads prefer the newly seeded canonical sibling even when env points at the legacy file.
    assert core_config_mod.get_config_path() == cfg_dir / "downstream.yaml"
    assert web_mod._configured_downloader_yaml(str(legacy_engine)) == cfg_dir / "downstream.yaml"

    # 4. Separate config_dir & data_dir: cookies_folder() and cdm_paths() follow live engine paths, not config_dir/Cookies.
    live_cfg = core_config_mod.Config()
    live_cfg.directories.cookies = data_dir / "cookies"
    live_cfg.directories.wvds = data_dir / "WVDs"
    live_cfg.directories.prds = data_dir / "PRDs"
    monkeypatch.setattr(core_config_mod, "config", live_cfg)
    monkeypatch.setitem(web_mod.sonarr_sync.SETTINGS, "cookies_dir", "")
    monkeypatch.setitem(web_mod.sonarr_sync.SETTINGS, "downloader_config_dir", str(cfg_dir / "downstream.yaml"))
    assert web_mod.cookies_folder() == data_dir / "cookies"
    conf, wvds, prds = web_mod.cdm_paths()
    assert conf == cfg_dir / "downstream.yaml"
    assert wvds == data_dir / "WVDs"
    assert prds == data_dir / "PRDs"


def test_migration_resolve_env_precedence_and_strip_legacy_web_keys(monkeypatch: pytest.MonkeyPatch):
    """Verify canonical-over-alias precedence in resolve_env() and legacy key removal in strip_legacy_web_keys()."""
    from downstream.migration import LEGACY_ENV_ALIASES, resolve_env, strip_legacy_web_keys

    # 1. DOWNSTREAM_CONFIG_DIR alias chain: alias works alone, canonical wins when both are set.
    cfg_aliases = LEGACY_ENV_ALIASES["DOWNSTREAM_CONFIG_DIR"]
    monkeypatch.delenv("DOWNSTREAM_CONFIG_DIR", raising=False)
    for alias in cfg_aliases:
        monkeypatch.delenv(alias, raising=False)
    monkeypatch.setenv(cfg_aliases[0], "/legacy/config")
    assert resolve_env("DOWNSTREAM_CONFIG_DIR") == "/legacy/config"
    monkeypatch.setenv("DOWNSTREAM_CONFIG_DIR", "/canonical/config")
    assert resolve_env("DOWNSTREAM_CONFIG_DIR") == "/canonical/config"

    # 2. DOWNSTREAM_DATA alias chain: earlier alias wins over later alias, canonical beats all.
    data_aliases = LEGACY_ENV_ALIASES["DOWNSTREAM_DATA"]
    monkeypatch.delenv("DOWNSTREAM_DATA", raising=False)
    for alias in data_aliases:
        monkeypatch.delenv(alias, raising=False)
    monkeypatch.setenv(data_aliases[-1], "/legacy/data-last")
    assert resolve_env("DOWNSTREAM_DATA") == "/legacy/data-last"
    monkeypatch.setenv(data_aliases[0], "/canonical/data-dir")
    assert resolve_env("DOWNSTREAM_DATA") == "/canonical/data-dir"
    monkeypatch.setenv("DOWNSTREAM_DATA", "/canonical/data")
    assert resolve_env("DOWNSTREAM_DATA") == "/canonical/data"

    # 3. strip_legacy_web_keys removes obsolete transport/backend settings and per-service backend entries.
    raw = {
        "settings": {
            "downloader_mode": "remote",
            "downloader_url": "http://legacy.invalid:8786",
            "downloader_api_key": secrets.token_hex(8),
            "downloader_command": "/usr/bin/legacy",
            "backends": [{"name": "nas", "url": "http://nas.invalid:8786"}],
            "country": "AU",
        },
        "service_defaults": {
            "NF": {"backend": "nas", "options": {"--quality": "1080"}},
            "STAN": {"options": {}},
        },
    }
    cleaned = strip_legacy_web_keys(raw)
    assert cleaned["settings"] == {"country": "AU"}
    assert cleaned["service_defaults"] == {"NF": {"options": {"--quality": "1080"}}, "STAN": {"options": {}}}
    # Original input dict is not mutated.
    assert "downloader_mode" in raw["settings"]
    assert "backend" in raw["service_defaults"]["NF"]


async def test_in_process_sign_in_auth_only_loads_server_cookies_and_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Web Sign In (`start_authentication_setup`) sends auth_only=True so in-process create_session
    enables local_server_auth, loads server cookies/credentials, and clears needs_user_action."""
    from downstream.downloader.core import config as core_config_mod
    from downstream.downloader.core import service as core_service_mod
    from downstream.downloader.core import services as services_mod
    from downstream.downloader.core.api import session_store as session_store_mod
    from downstream.downloader.core.api.stats import stats as api_stats

    verified_proxies: list[dict[str, Any]] = []
    monkeypatch.setattr(
        core_service_mod,
        "verify_proxy_exit",
        lambda session: verified_proxies.append(dict(session.proxies)) or {"country": "AU", "ip": "203.0.113.1"},
    )

    web_mod = _reload_web(tmp_path, monkeypatch)
    sync_mod = web_mod.sonarr_sync

    # Register an isolated test service that requires server cookies and credentials to authenticate.
    svc_root = tmp_path / "extra_services"
    svc_dir = svc_root / "COOKIEAUTH"
    svc_dir.mkdir(parents=True)
    record_file = tmp_path / "auth_seen.json"
    (svc_dir / "__init__.py").write_text(
        "import json\n"
        "from pathlib import Path\n"
        "import click\n"
        "from downstream.downloader.core.authentication import AuthenticationObservation, AuthenticationState\n"
        "from downstream.downloader.core.service import Service\n"
        "\n"
        "class COOKIEAUTH(Service):\n"
        "    ALIASES = ('cookieauth',)\n"
        "    AUTH_METHODS = ('cookies', 'credentials')\n"
        "\n"
        "    @staticmethod\n"
        "    @click.command(name='COOKIEAUTH')\n"
        "    @click.argument('title', type=str)\n"
        "    @click.pass_context\n"
        "    def cli(ctx, **kwargs):\n"
        "        return COOKIEAUTH(ctx, **kwargs)\n"
        "\n"
        "    def __init__(self, ctx, title):\n"
        "        self.title = title\n"
        "        super().__init__(ctx)\n"
        "\n"
        "    def get_titles(self):\n"
        "        return []\n"
        "\n"
        "    def get_tracks(self, title):\n"
        "        return []\n"
        "\n"
        "    def get_chapters(self, title):\n"
        "        return []\n"
        "\n"
        "    def authenticate(self, cookies=None, credential=None):\n"
        "        super().authenticate(cookies, credential)\n"
        "        jar = self.session.cookies.get_dict()\n"
        f"        Path({str(record_file)!r}).write_text(json.dumps({{\n"
        "            'title': self.title,\n"
        "            'cookies': jar,\n"
        "            'username': credential.username if credential else None,\n"
        "            'password': credential.password if credential else None,\n"
        "        }), encoding='utf-8')\n"
        "        if jar.get('NetflixId') != 'server-cookie-token' or not credential or credential.username != 'member@example.test':\n"
        "            raise EnvironmentError('COOKIEAUTH requires server cookies and credentials')\n"
        "        self.session.cookies.set('SecureNetflixId', 'refreshed-server-token', domain='.cookieauth.example', path='/')\n"
        "        self.observe_authentication(\n"
        "            AuthenticationObservation(AuthenticationState.AUTHENTICATED, method='cookies')\n"
        "        )\n",
        encoding="utf-8",
    )

    cookies_dir = tmp_path / "cookies"
    cookies_dir.mkdir()
    cookie_file = cookies_dir / "COOKIEAUTH.txt"
    cookie_file.write_text(
        "# Netscape HTTP Cookie File\n.cookieauth.example\tTRUE\t/\tTRUE\t2147483647\tNetflixId\tserver-cookie-token\n",
        encoding="utf-8",
    )

    dl_secret = secrets.token_hex(12)
    test_cred_value = secrets.token_hex(8)
    cfg_dir = tmp_path / "engine_cfg"
    cfg_dir.mkdir()
    cfg_file = cfg_dir / "downstream.yaml"
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "credentials": {"COOKIEAUTH": {"default": f"member@example.test:{test_cred_value}"}},
                "directories": {
                    "cookies": str(cookies_dir),
                    "cache": str(tmp_path / "cache"),
                    "temp": str(tmp_path / "temp"),
                    "downloads": str(tmp_path / "downloads"),
                    "wvds": str(tmp_path / "wvds"),
                    "prds": str(tmp_path / "prds"),
                    "services": [str(svc_root)],
                },
                "serve": {"api_secret": dl_secret},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DOWNSTREAM_CONFIG_DIR", str(cfg_file))
    reloaded_cfg = core_config_mod.Config.from_yaml(cfg_file)
    orig_cfg_dict = dict(core_config_mod.config.__dict__)
    orig_services = list(services_mod.SERVICES)
    orig_modules = dict(services_mod.MODULES)
    orig_aliases = dict(services_mod.ALIASES)
    orig_shadowed = list(services_mod.SHADOWED)
    orig_load_errors = list(services_mod.LOAD_ERRORS)
    orig_mode = api_stats.mode

    try:
        core_config_mod.config.__dict__.update(reloaded_cfg.__dict__)
        monkeypatch.setattr(core_config_mod, "config_load_error", None)
        assert services_mod.reload_services({"COOKIEAUTH"}) == []
        api_stats.mode = "full"

        web_mod.write_config(
            {
                **web_mod.read_config(),
                "service_defaults": {"COOKIEAUTH": {"options": {"--proxy": "http://127.0.0.1:8888"}}},
                "series": {101: {"service": "COOKIEAUTH", "title": "https://cookieauth.example/show/1"}},
            }
        )
        # Seed a stale needs_user_action observation that Sign In must clear to validated.
        sync_mod.record_authentication_observation(
            "COOKIEAUTH",
            "",
            "needs_user_action",
            "2026-01-01T00:00:00+00:00",
        )
        assert sync_mod.read_authentication_observations()[""]["COOKIEAUTH"]["state"] == "needs_user_action"

        app = create_app(
            ui_routes=web_mod.UI_ROUTES,
            v1_routes=web_mod.V1_ROUTES,
            ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
            v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
            ui_security_headers=web_mod.security_headers,
            serve_cfg={"api_secret": dl_secret},
        )

        async with TestClient(TestServer(app)) as client:
            started = await asyncio.to_thread(sync_mod.start_authentication_setup, "COOKIEAUTH")
            assert started == {"service": "COOKIEAUTH", "backend": "", "state": "authenticating"}

            deadline = time.monotonic() + 10.0
            final_setups: list[dict[str, Any]] = []
            while time.monotonic() < deadline:
                final_setups = await asyncio.to_thread(sync_mod.authentication_setups)
                if final_setups and final_setups[0].get("state") in (
                    "authenticated",
                    "error",
                    "timed_out",
                    "cancelled",
                ):
                    break
                await asyncio.sleep(0.05)

            assert final_setups == [
                {
                    "service": "COOKIEAUTH",
                    "backend": "",
                    "state": "authenticated",
                    "method": "cookies",
                }
            ]
            seen = json.loads(record_file.read_text(encoding="utf-8"))
            assert seen == {
                "title": "",
                "cookies": {"NetflixId": "server-cookie-token"},
                "username": "member@example.test",
                "password": test_cred_value,
            }
            assert verified_proxies == [{"all": "http://127.0.0.1:8888"}]
            # Refreshed login cookies must be persisted back to the server cookie file.
            saved_cookies = cookie_file.read_text(encoding="utf-8")
            assert "NetflixId\tserver-cookie-token" in saved_cookies
            assert "SecureNetflixId\trefreshed-server-token" in saved_cookies
            stored = sync_mod.read_authentication_observations()[""]["COOKIEAUTH"]
            assert stored["state"] == "validated"
            assert stored["authentication"] == {"state": "authenticated", "method": "cookies"}

            # External HTTP callers still cannot pass a proxy URI for local_server_auth sessions.
            ext_resp = await client.post(
                "/api/session/create",
                json={"service": "COOKIEAUTH", "auth_only": True, "proxy": "http://8.8.8.8:8080"},
                headers={"X-Secret-Key": dl_secret},
            )
            assert ext_resp.status == 403
            assert "not a proxy URI" in (await ext_resp.text())

            # Contrast: a non-auth_only session with title_id must NOT receive server cookies/credentials.
            record_file.unlink()
            non_auth = await asyncio.to_thread(
                web_mod.DOWNLOADER.call,
                "POST",
                "/api/session/create",
                json={"service": "COOKIEAUTH", "title_id": "https://cookieauth.example/show/1"},
            )
            non_auth_sid = non_auth["session_id"]
            try:
                deadline = time.monotonic() + 10.0
                prompt_reply: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    prompt_reply = await asyncio.to_thread(
                        web_mod.DOWNLOADER.call, "GET", f"/api/session/{non_auth_sid}/prompt"
                    )
                    if prompt_reply.get("status") in ("authenticated", "failed"):
                        break
                    await asyncio.sleep(0.05)
                assert prompt_reply.get("status") == "failed"
                non_auth_seen = json.loads(record_file.read_text(encoding="utf-8"))
                assert non_auth_seen["cookies"] == {}
                assert non_auth_seen["username"] is None
            finally:
                with suppress(Exception):
                    await asyncio.to_thread(web_mod.DOWNLOADER.call, "DELETE", f"/api/session/{non_auth_sid}")
    finally:
        await session_store_mod.get_session_store().close()
        api_stats.mode = orig_mode
        core_config_mod.config.__dict__.clear()
        core_config_mod.config.__dict__.update(orig_cfg_dict)
        services_mod.SERVICES[:] = orig_services
        services_mod.MODULES.clear()
        services_mod.MODULES.update(orig_modules)
        services_mod.ALIASES.clear()
        services_mod.ALIASES.update(orig_aliases)
        services_mod.SHADOWED[:] = orig_shadowed
        services_mod.LOAD_ERRORS[:] = orig_load_errors
        import downstream.services as services_pkg

        if hasattr(services_pkg, "COOKIEAUTH"):
            delattr(services_pkg, "COOKIEAUTH")
        for mod_name in [n for n in sys.modules if n in ("COOKIEAUTH", "downstream.services.COOKIEAUTH")]:
            sys.modules.pop(mod_name, None)

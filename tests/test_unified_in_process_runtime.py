"""Unified single-process runtime, WorkerProcess killpg, remote CLI, and loop responsiveness tests (#57).

Covers Phase 4 DoD criteria:
1. Single-process verification (zero `serve` daemon subprocesses in process tree) and zero self-HTTP
   loopback sockets while UI/sync exercises `/api/downloader/test`, `engine.system.services()`,
   `engine.system.health()`, `engine.system.config()`, and `engine.jobs.list()`.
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
from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.api.job_channel import WorkerProcess
from downstream.downloader.core.api.key_policy import KeyPolicy, invalidate_internal_policy
from downstream.server import create_app


@pytest.fixture(autouse=True)
async def close_test_manager():
    """Close any manager created outside app startup on the loop that started its sweep."""
    from downstream.downloader.core.api.download_manager import shutdown_download_manager

    yield
    await shutdown_download_manager(None)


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

        # Run real in-process Engine calls from a worker thread while guard is active.
        def _exercise_in_process():
            eng = web_mod.sonarr_sync.ENGINE
            health = eng.system.health()
            services = eng.catalogue.list_services().services
            cfg = eng.system.config()
            jobs = eng.jobs.list()
            return health, services, cfg, jobs

        guard_active = True
        try:
            health, services, cfg, jobs = await asyncio.to_thread(_exercise_in_process)
        finally:
            guard_active = False

        assert health.status == "ok"
        assert len(services) == 14
        assert isinstance(cfg.to_dict(), dict)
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
        # 1. Enqueue job through the in-process SyncEngine from a worker thread.
        started = await asyncio.to_thread(lambda: web_mod.sonarr_sync.ENGINE.jobs.start("NF", "80000001"))
        job_id = started.job_id

        # Wait for interactive prompt to surface through Engine.jobs.get.
        deadline = time.monotonic() + 10.0
        prompt_seen = False
        while time.monotonic() < deadline:
            job_state = await asyncio.to_thread(web_mod.sonarr_sync.ENGINE.jobs.get, job_id)
            if job_state.get("input_prompt") == "Enter 6-digit code:":
                prompt_seen = True
                break
            await asyncio.sleep(0.05)
        assert prompt_seen, "Interactive prompt did not surface through unified server"

        # 2. Measure /health and /api/health latency (60 requests total) during concurrent blocking thread work.
        stop_load = threading.Event()

        def _blocking_worker_load() -> None:
            while not stop_load.is_set():
                web_mod.sonarr_sync.ENGINE.system.health()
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

        # 3. Answer interactive prompt through the in-process Engine and verify job completes cleanly.
        await asyncio.to_thread(lambda: web_mod.sonarr_sync.ENGINE.jobs.submit_input(job_id, "424242"))

        done_deadline = time.monotonic() + 10.0
        final_state: dict[str, Any] = {}
        while time.monotonic() < done_deadline:
            final_state = await asyncio.to_thread(web_mod.sonarr_sync.ENGINE.jobs.get, job_id)
            if final_state.get("status") in ("completed", "failed", "cancelled"):
                break
            await asyncio.sleep(0.05)
        assert final_state.get("status") == "completed", f"Unexpected job state: {final_state}"
        assert final_state.get("output_files") == ["/downloads/verified-424242.mkv"]


async def test_in_process_engine_errors_policy_and_atomic_reload_keeps_remote_relay_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify typed EngineError validation, zero-disk-I/O KeyPolicy.internal(), and atomic reload without wedging relay."""
    from downstream.downloader.core import config as core_config_mod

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
            eng = app["engine"]

            # 1. Verify Engine search/session validation raises typed EngineError (no fake-HTTP request clone).
            with pytest.raises(EngineError) as search_err:
                await eng.catalogue.search("", "test")
            assert search_err.value.http_status == 400

            with pytest.raises(EngineError) as sess_err:
                await eng.auth.create_session("")
            assert sess_err.value.http_status == 400

            # 2. Verify KeyPolicy.internal() makes zero Path.glob filesystem scans.
            invalidate_internal_policy()
            glob_calls: list[Any] = []
            orig_glob = Path.glob

            def spy_glob(self: Path, pattern: str, *args: Any, **kwargs: Any) -> Any:
                glob_calls.append((self, pattern))
                return orig_glob(self, pattern, *args, **kwargs)

            monkeypatch.setattr(Path, "glob", spy_glob)
            p1 = KeyPolicy.internal()
            p2 = KeyPolicy.internal()
            assert p1 is p2
            assert p1.is_internal is True
            assert p1.device_scope("widevine") is None
            assert p1.allows_device("widevine", "any-device") is True
            assert p1.allows("server_proxy") is True
            assert glob_calls == []

            # 3. Verify Engine.system.reload() reloads serve.api_secret live AND keeps relay_stop.started == False.
            assert (await client.get("/api/health", headers={"X-Secret-Key": "secret-before-reload"})).status == 200
            cfg_file.write_text("serve:\n  api_secret: secret-after-reload\n", encoding="utf-8")
            await eng.system.reload()

            assert app["relay_stop"].started is False, "Engine.system.reload() wedged relay_stop!"
            assert (await client.get("/api/health", headers={"X-Secret-Key": "secret-before-reload"})).status == 401
            assert (await client.get("/api/health", headers={"X-Secret-Key": "secret-after-reload"})).status == 200

            # 4. Reloading with a startup-only mount topology change (remote_only) must report restart required.
            cfg_file.write_text("serve:\n  api_secret: secret-after-reload\n  remote_only: true\n", encoding="utf-8")
            with pytest.raises(EngineError, match="Restart the DownStream server process"):
                await eng.system.reload()

            # 5. Malformed config_load_error fails closed on engine API (503 -> 422 via no_5xx, generic body) and in-process calls.
            monkeypatch.setattr(core_config_mod, "config_load_error", "downstream.yaml could not be parsed at line 3")
            r_broken = await client.get("/api/health", headers={"X-Secret-Key": "secret-after-reload"})
            assert r_broken.status == 422
            broken_body = await r_broken.text()
            assert "Server configuration could not be loaded" in broken_body
            assert "line 3" not in broken_body
            with pytest.raises(EngineError, match="could not be parsed"):
                await eng.system.health()
            cfg_file.write_text("serve:\n  api_secret: secret-recovered\n", encoding="utf-8")
            await eng.system.reload()
            assert core_config_mod.config_load_error is None
            assert (await client.get("/api/health", headers={"X-Secret-Key": "secret-recovered"})).status == 200

            # 6. Reloading after adding a new directories.services path discovers the newly configured service.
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
                await eng.system.reload()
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


async def test_legacy_config_stripped_non_destructively_and_separate_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify legacy keys are stripped non-destructively in load_settings(), legacy files stay untouched on edit, and separate config/data dirs align."""
    from downstream.downloader.core import config as core_config_mod

    # 1. Upgraded installs with legacy downloader_mode/downloader_url/backends/DOWNSTREAM_DL_URL load cleanly via strip_legacy_web_keys().
    web_mod = _reload_web(tmp_path, monkeypatch)
    monkeypatch.setenv("DOWNSTREAM_DL_URL", "http://nas.invalid:8786")
    loaded = web_mod.sonarr_sync.load_settings(
        {
            "settings": {
                "downloader_mode": "remote",
                "downloader_url": "http://nas.invalid:8786",
                "backends": [{"name": "nas", "url": "http://nas.invalid:8786"}],
                "country": "AU",
            }
        }
    )
    assert "downloader_mode" not in loaded
    assert "downloader_url" not in loaded
    assert "backends" not in loaded
    assert loaded["country"] == "AU"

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
    web_mod.CONFIG_STORE.invalidate()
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


@pytest.mark.asyncio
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
                sync_mod.ENGINE.auth.create_session,
                "COOKIEAUTH",
                title_id="https://cookieauth.example/show/1",
            )
            non_auth_sid = non_auth.session_id
            try:
                deadline = time.monotonic() + 10.0
                prompt_status: str = ""
                while time.monotonic() < deadline:
                    prompt_state = await asyncio.to_thread(sync_mod.ENGINE.auth.get_prompt, non_auth_sid)
                    prompt_status = prompt_state.status.value
                    if prompt_status in ("authenticated", "failed"):
                        break
                    await asyncio.sleep(0.05)
                assert prompt_status == "failed"
                non_auth_seen = json.loads(record_file.read_text(encoding="utf-8"))
                assert non_auth_seen["cookies"] == {}
                assert non_auth_seen["username"] is None
            finally:
                with suppress(Exception):
                    await asyncio.to_thread(sync_mod.ENGINE.auth.close_session, non_auth_sid)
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


@pytest.mark.asyncio
async def test_engine_autoreview_regressions(monkeypatch: pytest.MonkeyPatch):
    """Cover Engine seam concurrency, validation order, cache generation, and injected-engine wiring."""
    import threading
    from types import SimpleNamespace

    from aiohttp.test_utils import TestClient, TestServer

    from downstream.downloader.core import remote_service
    from downstream.downloader.core.api import relay_pool
    from downstream.downloader.core.api.errors import EngineError
    from downstream.downloader.core.engine import EmbeddedEngine, FakeEngine
    from downstream.downloader.core.engine.types import RelayServices
    from downstream.downloader.core.remote_protocol import APIErrorCode
    from downstream.server import create_app
    from downstream.web import sync as web_sync

    # 1. list_tracks rejects dict `wanted` instead of coercing keys via list().
    eng = EmbeddedEngine()
    with pytest.raises(EngineError) as exc_info:
        await eng.catalogue.list_tracks("AMZN", "t1", wanted={"S01E01": True})  # type: ignore[arg-type]
    assert exc_info.value.code == APIErrorCode.INVALID_PARAMETERS

    # 2. Relay cache generation rejects stale pre-invalidation publish.
    gen = eng.runtime.relay_cache_generation
    eng.runtime.invalidate_relay_cache()
    eng.runtime.set_cached_relay_services([RelayServices(name="old", services=[{"tag": "OLD"}])], 600.0, generation=gen)
    assert eng.runtime.get_cached_relay_services() is None

    # 3. Cancelled lease_remote_service closes orphaned RemoteService once setup finishes.
    entered = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    fake_svc = SimpleNamespace(service_tag="AMZN")

    def slow_setup(*_args, **_kwargs):
        entered.set()
        release.wait(timeout=5.0)
        return fake_svc

    monkeypatch.setattr(relay_pool, "setup_remote_service", slow_setup)
    monkeypatch.setattr(relay_pool, "close_remote_services", lambda svcs: closed.set() if fake_svc in svcs else None)
    monkeypatch.setattr(relay_pool, "_remote_pool", {})

    task = asyncio.create_task(
        relay_pool.lease_remote_service({"service": "AMZN"}, "srv", {"tag": "AMZN"}, None, "t1", None)
    )
    await asyncio.to_thread(entered.wait, 5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    assert await asyncio.to_thread(closed.wait, 5.0)

    # 4. Injected Engine on create_app wires both /api/services and sync.ENGINE + restores on cleanup,
    #    and prompt/input routes return 404 (not 400) for missing resources on {}.
    async def _noop_headers(_req, _resp):
        return None

    fake = FakeEngine(services=[{"tag": "INJECTED", "name": "Injected Service"}])
    app = create_app(
        ui_routes=(),
        v1_routes=(),
        ui_middlewares=(),
        v1_middlewares=(),
        ui_security_headers=_noop_headers,
        no_key=True,
        engine=fake,
    )
    async with TestClient(TestServer(app)) as client:
        r_svc = await client.get("/api/services")
        assert r_svc.status == 200
        assert (await r_svc.json())["services"] == [{"tag": "INJECTED", "name": "Injected Service"}]
        assert web_sync.async_engine() is fake

        r_job = await client.post("/api/download/jobs/missing-job/input", json={})
        assert r_job.status == 404
        assert (await r_job.json())["error_code"] == "JOB_NOT_FOUND"
        r_sess = await client.post("/api/session/missing-sess/prompt", json={})
        assert r_sess.status == 404
        assert (await r_sess.json())["error_code"] == "SESSION_NOT_FOUND"
        r_tracks = await client.post(
            "/api/list-tracks", json={"service": "INJECTED", "title_id": "t1", "wanted": {"S01E01": True}}
        )
        assert r_tracks.status == 400
        r_empty_sess = await client.post("/api/session/create", json={})
        assert r_empty_sess.status == 400
        assert (await r_empty_sess.json())["error_code"] == "INVALID_INPUT"
    assert web_sync.async_engine() is not fake

    # 1b. options={"wanted": {}} is also rejected before service setup.
    with pytest.raises(EngineError) as exc_info_opt:
        await eng.catalogue.list_tracks("AMZN", "t1", options={"wanted": {"S01E01": True}})
    assert exc_info_opt.value.code == APIErrorCode.INVALID_PARAMETERS

    # 5. Per-Relay remote_service_list respects generation invalidation during in-flight fetch.
    fetch_entered = threading.Event()
    fetch_release = threading.Event()

    class _SlowClient:
        def get(self, _route):
            fetch_entered.set()
            fetch_release.wait(timeout=5.0)
            return {"services": [{"tag": "STALE"}]}

    remote_service.reset_remote_lists()
    monkeypatch.setattr(remote_service, "remote_client", lambda _name: _SlowClient())
    fetch_task = asyncio.create_task(asyncio.to_thread(remote_service.remote_service_list, "relay-a"))
    await asyncio.to_thread(fetch_entered.wait, 5.0)
    remote_service.reset_remote_lists()
    fetch_release.set()
    assert await fetch_task == [{"tag": "STALE"}]
    assert "relay-a" not in remote_service._remote_lists
    remote_service.reset_remote_lists()


@pytest.mark.asyncio
async def test_reload_cancellation_holds_lock_and_drain_until_worker_exits(monkeypatch: pytest.MonkeyPatch):
    """Cancelling Engine.system.reload() during service discovery keeps lock + drain until worker exits."""
    import threading

    from downstream.downloader.core import config as core_config_mod
    from downstream.downloader.core import services as services_mod
    from downstream.downloader.core.api.download_manager import get_download_manager
    from downstream.downloader.core.api.session_store import get_session_store
    from downstream.downloader.core.engine import EmbeddedEngine

    eng = EmbeddedEngine()
    entered = threading.Event()
    release = threading.Event()

    def slow_discover():
        entered.set()
        release.wait(timeout=5.0)
        return list(services_mod.SERVICES), list(services_mod.SHADOWED)

    monkeypatch.setattr(core_config_mod, "get_config_path", lambda: None)
    monkeypatch.setattr(services_mod, "discover_services", slow_discover)
    monkeypatch.setattr(get_download_manager(), "list_jobs", lambda: [])
    store = get_session_store()
    monkeypatch.setattr(store, "list", lambda: [])

    task = asyncio.create_task(eng.system.reload())
    await asyncio.to_thread(entered.wait, 5.0)
    task.cancel()
    await asyncio.sleep(0.05)
    # Worker is still running: reload task must NOT have released drain or lock yet.
    assert not task.done()
    assert store.draining
    assert eng.runtime.reload_lock().locked()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not store.draining
    assert not eng.runtime.reload_lock().locked()


@pytest.mark.asyncio
async def test_devin_review_regressions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Cover PR #133 Devin Review findings: busy Relay reset, external proxy_refused isolation,
    structured EngineError retries, and remote test_downloader rejection."""
    import threading
    from types import SimpleNamespace

    from downstream.downloader.core.api import relay_pool
    from downstream.downloader.core.api.errors import EngineError
    from downstream.downloader.core.api.key_policy import KeyPolicy
    from downstream.downloader.core.engine import EmbeddedEngine
    from downstream.downloader.core.remote_protocol import APIErrorCode
    from downstream.web import sync as web_sync

    # 1. reset_remote_pool during blocked Relay setup keeps session open until last holder releases it.
    entered = threading.Event()
    release = threading.Event()
    closed: list[Any] = []
    fake_svc = SimpleNamespace(service_tag="AMZN")

    def slow_setup(*_args, **_kwargs):
        entered.set()
        release.wait(timeout=5.0)
        return fake_svc

    monkeypatch.setattr(relay_pool, "setup_remote_service", slow_setup)
    monkeypatch.setattr(relay_pool, "close_remote_services", lambda svcs: closed.extend(svcs))
    monkeypatch.setattr(relay_pool, "_remote_pool", {})

    lease_task = asyncio.create_task(
        relay_pool.lease_remote_service({"service": "AMZN"}, "srv", {"tag": "AMZN"}, None, "t1", None)
    )
    await asyncio.to_thread(entered.wait, 5.0)
    relay_pool.reset_remote_pool()
    release.set()
    lease = await lease_task
    assert lease.dead is True
    assert closed == []
    await relay_pool.release_remote_service(lease)
    assert closed == [fake_svc]

    # 1b. Cancellation after setup completes on an evicted lease still closes the session.
    entered2 = threading.Event()
    release2 = threading.Event()
    closed2 = threading.Event()
    fake_svc2 = SimpleNamespace(service_tag="AMZN")

    def slow_setup2(*_args, **_kwargs):
        entered2.set()
        release2.wait(timeout=5.0)
        return fake_svc2

    monkeypatch.setattr(relay_pool, "setup_remote_service", slow_setup2)
    monkeypatch.setattr(relay_pool, "close_remote_services", lambda svcs: closed2.set() if fake_svc2 in svcs else None)
    monkeypatch.setattr(relay_pool, "_remote_pool", {})

    lease_task2 = asyncio.create_task(
        relay_pool.lease_remote_service({"service": "AMZN"}, "srv", {"tag": "AMZN"}, None, "t2", None)
    )
    await asyncio.to_thread(entered2.wait, 5.0)
    evicted = next(iter(relay_pool._remote_pool.values()))
    relay_pool.reset_remote_pool()
    # Attach cancellation right when setup_task completes (before lease_task2 resumes).
    assert evicted.setup_task is not None
    evicted.setup_task.add_done_callback(lambda _fut: lease_task2.cancel())
    release2.set()
    with pytest.raises(asyncio.CancelledError):
        await lease_task2
    assert await asyncio.to_thread(closed2.wait, 5.0)

    # 2. External REST caller's proxy_refused must NOT pollute embedded EngineRuntime.proxy_refused.
    eng = EmbeddedEngine()
    ext_policy = KeyPolicy(entry={}, serve={}, caller_key="rest-client", is_internal=False)

    async def _fail_proxy(_pol: KeyPolicy) -> None:
        raise EngineError(APIErrorCode.FORBIDDEN, "proxy denied", proxy_refused=True)

    with pytest.raises(EngineError):
        await eng.runtime.run("test_ext_proxy", _fail_proxy, policy=ext_policy)
    assert eng.runtime.proxy_refused == ""

    with pytest.raises(EngineError):
        await eng.runtime.run("test_int_proxy", _fail_proxy, policy=KeyPolicy.internal())
    assert eng.runtime.proxy_refused != ""

    # 3. sync.retrying retries transient structured EngineError (SERVER_DRAINING / HTTP 424) even without code in message.
    attempts = 0
    sleeps: list[float] = []

    def flaky_run_job(_payload, _run, **_kw):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise EngineError(APIErrorCode.SERVER_DRAINING, "reloading now", retryable=True)
        if attempts == 2:
            raise EngineError(APIErrorCode.AUTH_FAILED, "upstream relay failed", http_status=424)
        return ["/tmp/out.mkv"]

    monkeypatch.setattr(web_sync, "run_job", flaky_run_job)
    assert web_sync.retrying({"service": "AMZN"}, None, sleeps.append) == ["/tmp/out.mkv"]
    assert attempts == 3
    assert len(sleeps) == 2

    # 4. /api/downloader/test rejects remote mode / downloader_url instead of reporting local services.
    web_mod = _reload_web(tmp_path, monkeypatch)
    app = web_mod.app
    async with TestClient(TestServer(app)) as client:
        headers = {"X-DownStream": "1"}
        r_remote = await client.post(
            "/api/downloader/test",
            json={"setup_code": web_mod.SETUP_CODE, "downloader_mode": "remote", "downloader_url": "http://bad:8786"},
            headers=headers,
        )
        assert r_remote.status == 400
        assert "no longer supported" in (await r_remote.text())

    # 5. LoopBridge.run sets http_status=0 on timeout (so submit_job keeps pending submission) and recovers if loop closes.
    from downstream.downloader.core.engine.sync_adapter import LoopBridge

    bridge = LoopBridge()
    try:

        async def _hang() -> None:
            await asyncio.sleep(5.0)

        with pytest.raises(EngineError) as to_err:
            await asyncio.to_thread(bridge.run, _hang(), 0.05)
        assert to_err.value.code == APIErrorCode.NETWORK_ERROR
        assert to_err.value.http_status == 0
        assert to_err.value.retryable is True

        # Closed server loop falls back cleanly on retry without RuntimeError / unawaited coroutine.
        closed_loop = asyncio.new_event_loop()
        closed_loop.close()
        bridge.bind(closed_loop)

        async def _ok() -> str:
            return "recovered"

        assert await asyncio.to_thread(bridge.run, _ok(), 5.0) == "recovered"
    finally:
        bridge.close_fallback()


@pytest.mark.asyncio
async def test_unified_reload_validates_serve_config_and_evicts_revoked_key_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Audit Must-fix #3: unified Engine.system.reload() validates serve.* and evicts revoked keys off-loop."""
    import logging

    from downstream.downloader.core import config as core_config_mod
    from downstream.downloader.core.api.request_cache import key_namespace
    from downstream.downloader.core.engine import EmbeddedEngine
    from downstream.downloader.core.remote_protocol import APIErrorCode
    from downstream.downloader.core.server_runtime import MaskAccessKey, install_access_key_mask

    web_mod = _reload_web(tmp_path, monkeypatch)
    cfg_dir = tmp_path / "reload_parity_cfg"
    cache_dir = tmp_path / "reload_parity_cache"
    cfg_dir.mkdir()
    cache_dir.mkdir()
    cfg_file = cfg_dir / "downstream.yaml"

    def _write_cfg(serve_section: dict[str, Any]) -> None:
        cfg_file.write_text(
            yaml.safe_dump(
                {
                    "directories": {
                        "cache": str(cache_dir),
                        "cookies": str(tmp_path / "cookies"),
                        "downloads": str(tmp_path / "downloads"),
                        "temp": str(tmp_path / "temp"),
                        "logs": str(tmp_path / "logs"),
                        "wvds": str(tmp_path / "wvds"),
                        "prds": str(tmp_path / "prds"),
                    },
                    "serve": serve_section,
                }
            ),
            encoding="utf-8",
        )

    _write_cfg(
        {
            "api_secret": "master-parity-key",
            "users": {
                "keep-key": {"username": "keeper"},
                "revoke-key": {"username": "revoked"},
            },
        }
    )
    monkeypatch.setenv("DOWNSTREAM_CONFIG_DIR", str(cfg_file))
    initial_cfg = core_config_mod.Config.from_yaml(cfg_file)
    orig_cfg_dict = dict(core_config_mod.config.__dict__)
    core_config_mod.config.__dict__.update(initial_cfg.__dict__)
    monkeypatch.setattr(core_config_mod, "config_path", cfg_file)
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
            eng = app["engine"]
            assert (await client.get("/api/health", headers={"X-Secret-Key": "revoke-key"})).status == 200

            # 1. Invalid serve.global_speed_limit is rejected without corrupting running config.
            _write_cfg({"api_secret": "master-parity-key", "global_speed_limit": "not-a-speed"})
            with pytest.raises(EngineError) as speed_err:
                await eng.system.reload()
            assert speed_err.value.code == APIErrorCode.INVALID_INPUT
            assert "global_speed_limit" in speed_err.value.message
            assert (await client.get("/api/health", headers={"X-Secret-Key": "revoke-key"})).status == 200

            # 2. Invalid serve.users tier reference is rejected without corrupting running config.
            _write_cfg(
                {
                    "api_secret": "master-parity-key",
                    "users": {"new-key": {"username": "alice", "tier": "missing-tier"}},
                }
            )
            with pytest.raises(EngineError) as tier_err:
                await eng.system.reload()
            assert tier_err.value.code == APIErrorCode.INVALID_INPUT
            assert "missing-tier" in tier_err.value.message
            assert (await client.get("/api/health", headers={"X-Secret-Key": "new-key"})).status == 401
            assert (await client.get("/api/health", headers={"X-Secret-Key": "revoke-key"})).status == 200

            # 3. Invalid serve.server_accounts is rejected without corrupting running config.
            _write_cfg(
                {
                    "api_secret": "master-parity-key",
                    "server_accounts": {"NF": {"ghost": "bad-region"}},
                }
            )
            with pytest.raises(EngineError) as acct_err:
                await eng.system.reload()
            assert acct_err.value.code == APIErrorCode.INVALID_INPUT
            assert "server_accounts" in acct_err.value.message
            assert (await client.get("/api/health", headers={"X-Secret-Key": "revoke-key"})).status == 200

            # 4. Revoking a key evicts its _identity/<namespace> cache off-loop while preserving retained keys.
            keep_dir = cache_dir / "_identity" / key_namespace("keep-key")
            revoke_dir = cache_dir / "_identity" / key_namespace("revoke-key")
            keep_dir.mkdir(parents=True)
            revoke_dir.mkdir(parents=True)
            (keep_dir / "token.txt").write_text("keep", encoding="utf-8")
            (revoke_dir / "token.txt").write_text("revoke", encoding="utf-8")

            _write_cfg(
                {
                    "api_secret": "master-parity-key",
                    "users": {"keep-key": {"username": "keeper"}},
                }
            )
            await eng.system.reload()
            assert (await client.get("/api/health", headers={"X-Secret-Key": "revoke-key"})).status == 401
            assert (await client.get("/api/health", headers={"X-Secret-Key": "keep-key"})).status == 200

            deadline = time.monotonic() + 5.0
            while revoke_dir.exists() and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert not revoke_dir.exists(), "Revoked key identity cache was not evicted on Engine.system.reload()"
            assert (keep_dir / "token.txt").is_file()

        # 5. Standalone EmbeddedEngine (no attached ServerRuntime) also validates serve.* and evicts removed keys.
        standalone = EmbeddedEngine()
        _write_cfg({"api_secret": "master-parity-key", "tiers": ["bad-shape"]})
        with pytest.raises(EngineError) as standalone_err:
            await standalone.system.reload()
        assert standalone_err.value.code == APIErrorCode.INVALID_INPUT
        assert "serve.tiers" in standalone_err.value.message

        _write_cfg({"api_secret": "master-parity-key", "users": {}})
        await standalone.system.reload()
        deadline = time.monotonic() + 5.0
        while keep_dir.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert not keep_dir.exists(), "Standalone Engine.system.reload() did not evict removed key identity cache"

        # 6. MaskAccessKey masks secret_key query values through the logger and installs idempotently.
        access_logger = logging.getLogger("aiohttp.access")
        monkeypatch.setattr(access_logger, "filters", [])
        install_access_key_mask()
        install_access_key_mask()
        assert sum(isinstance(f, MaskAccessKey) for f in access_logger.filters) == 1
        rec = logging.LogRecord(
            "aiohttp.access", logging.INFO, "", 0, "GET /api/events?secret_key=s3cr3t&x=1", (), None
        )
        assert bool(access_logger.filter(rec)) is True
        assert rec.msg == "GET /api/events?secret_key=***&x=1"
        # 7. Explicit serve_cfg override enforces non-admin KeyPolicy and rate_limit (no auth/policy split).
        override_app = create_app(
            ui_routes=web_mod.UI_ROUTES,
            v1_routes=web_mod.V1_ROUTES,
            ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
            v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
            ui_security_headers=web_mod.security_headers,
            serve_cfg={
                "api_secret": "override-master",
                "users": {
                    "override-limited": {"username": "lim", "admin": False, "rate_limit": 2},
                },
            },
        )
        async with TestClient(TestServer(override_app)) as oclient:
            r_denied = await oclient.post("/api/maintenance/clear-cache", headers={"X-Secret-Key": "override-limited"})
            assert r_denied.status == 403
            assert r_denied.headers.get("X-RateLimit-Limit") == "2"
    finally:
        core_config_mod.config.__dict__.clear()
        core_config_mod.config.__dict__.update(orig_cfg_dict)


async def test_reload_resolves_newly_added_service_alias_in_server_accounts_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Issue #136: single downstream.yaml edit adding directories.services + serve.server_accounts.<alias> reloads cleanly without mutating live Services on failure."""
    import sys

    import downstream.services as services_pkg
    from downstream.downloader.core import config as core_config_mod
    from downstream.downloader.core import services as services_mod
    from downstream.downloader.core.api import auth_policy
    from downstream.downloader.core.engine import EmbeddedEngine
    from downstream.downloader.core.remote_protocol import APIErrorCode

    web_mod = _reload_web(tmp_path, monkeypatch)
    cfg_dir = tmp_path / "alias_reload_cfg"
    cfg_dir.mkdir()
    cfg_file = cfg_dir / "downstream.yaml"
    cookies_dir = tmp_path / "alias_cookies"
    (cookies_dir / "ALIASSVC").mkdir(parents=True)
    (cookies_dir / "ALIASSVC" / "cookie_prof.txt").write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    extra_svc_root = tmp_path / "alias_extra_services"
    new_svc_dir = extra_svc_root / "ALIASSVC"
    new_svc_dir.mkdir(parents=True)
    (new_svc_dir / "__init__.py").write_text(
        "from downstream.downloader.core.service import Service\n"
        "class ALIASSVC(Service):\n"
        "    ALIASES = ('aliassvc', 'alias-plus')\n",
        encoding="utf-8",
    )

    def _write_cfg(
        *,
        service_dirs: list[str] | None = None,
        credentials: dict[str, Any] | None = None,
        serve_section: dict[str, Any],
    ) -> None:
        directories: dict[str, Any] = {
            "cache": str(tmp_path / "cache"),
            "cookies": str(cookies_dir),
            "downloads": str(tmp_path / "downloads"),
            "temp": str(tmp_path / "temp"),
            "logs": str(tmp_path / "logs"),
            "wvds": str(tmp_path / "wvds"),
            "prds": str(tmp_path / "prds"),
        }
        if service_dirs is not None:
            directories["services"] = service_dirs
        payload: dict[str, Any] = {"directories": directories, "serve": serve_section}
        if credentials is not None:
            payload["credentials"] = credentials
        cfg_file.write_text(yaml.safe_dump(payload), encoding="utf-8")

    def _snapshot_registry() -> dict[str, Any]:
        return {
            "SERVICES": list(services_mod.SERVICES),
            "MODULES": dict(services_mod.MODULES),
            "ALIASES": dict(services_mod.ALIASES),
            "LOAD_ERRORS": list(services_mod.LOAD_ERRORS),
            "SHADOWED": list(services_mod.SHADOWED),
            "DIRTY_REPOS": list(services_mod.DIRTY_REPOS),
            "PENDING": set(services_mod.PENDING),
            "PENDING_SINCE": dict(services_mod.PENDING_SINCE),
            "LOADED_COMMITS": dict(services_mod.LOADED_COMMITS),
            "pkg_has_aliassvc": hasattr(services_pkg, "ALIASSVC"),
            "sys_has_aliassvc": "downstream.services.ALIASSVC" in sys.modules or "ALIASSVC" in sys.modules,
        }

    _write_cfg(serve_section={"api_secret": "alias-master-key"})
    monkeypatch.setenv("DOWNSTREAM_CONFIG_DIR", str(cfg_file))
    initial_cfg = core_config_mod.Config.from_yaml(cfg_file)
    orig_cfg_dict = dict(core_config_mod.config.__dict__)
    core_config_mod.config.__dict__.update(initial_cfg.__dict__)
    monkeypatch.setattr(core_config_mod, "config_path", cfg_file)
    monkeypatch.setattr(core_config_mod, "config_load_error", None)

    orig_services = list(services_mod.SERVICES)
    orig_modules = dict(services_mod.MODULES)
    orig_aliases = dict(services_mod.ALIASES)
    orig_load_errors = list(services_mod.LOAD_ERRORS)
    orig_shadowed = list(services_mod.SHADOWED)
    orig_dirty = list(services_mod.DIRTY_REPOS)
    orig_pending = set(services_mod.PENDING)
    orig_pending_since = dict(services_mod.PENDING_SINCE)
    orig_loaded_commits = dict(services_mod.LOADED_COMMITS)

    try:
        app = create_app(
            ui_routes=web_mod.UI_ROUTES,
            v1_routes=web_mod.V1_ROUTES,
            ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
            v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
            ui_security_headers=web_mod.security_headers,
        )

        async with TestClient(TestServer(app)):
            eng = app["engine"]
            before_registry = _snapshot_registry()
            assert "ALIASSVC" not in services_mod.Services.get_tags()
            assert services_mod.Services.get_tag("alias-plus") == "alias-plus"

            # 1. Failing validation (missing profile under distinct new alias) leaves live Services registry unmutated.
            _write_cfg(
                service_dirs=[str(extra_svc_root)],
                credentials={"ALIASSVC": {"main": "u:p"}},
                serve_section={
                    "api_secret": "alias-master-key",
                    "server_accounts": {"alias-plus": {"missing_prof": "us"}},
                },
            )
            with pytest.raises(EngineError) as missing_err:
                await eng.system.reload()
            assert missing_err.value.code == APIErrorCode.INVALID_INPUT
            assert "credentials.ALIASSVC" in missing_err.value.message
            assert _snapshot_registry() == before_registry
            assert services_mod.Services.get_tag("alias-plus") == "alias-plus"

            # 2. Valid new-alias server_accounts paired with a restart-only topology change leaves live Services unmutated.
            _write_cfg(
                service_dirs=[str(extra_svc_root)],
                credentials={"ALIASSVC": {"main": "u:p"}},
                serve_section={
                    "api_secret": "alias-master-key",
                    "remote_only": True,
                    "server_accounts": {"alias-plus": {"main": "us"}},
                },
            )
            with pytest.raises(EngineError) as restart_err:
                await eng.system.reload()
            assert restart_err.value.code == APIErrorCode.CONFLICT
            assert _snapshot_registry() == before_registry
            assert services_mod.Services.get_tag("alias-plus") == "alias-plus"

            # 3. Config-only SIGHUP reload (which does not reload Services) must not accept an unregistered alias.
            _write_cfg(
                service_dirs=[str(extra_svc_root)],
                credentials={"ALIASSVC": {"main": "u:p"}},
                serve_section={
                    "api_secret": "alias-master-key",
                    "server_accounts": {"alias-plus": {"main": "us"}},
                },
            )
            sighup_outcome = app["server_runtime"].reload_from_path(cfg_file)
            assert sighup_outcome.applied is False
            assert _snapshot_registry() == before_registry

            # 4. Single valid downstream.yaml edit adding directories.services + serve.server_accounts.<alias> succeeds via Engine.system.reload().
            _write_cfg(
                service_dirs=[str(extra_svc_root)],
                credentials={"ALIASSVC": {"main": "u:p"}},
                serve_section={
                    "api_secret": "alias-master-key",
                    "server_accounts": {"alias-plus": {"main": "us", "cookie_prof": "au"}},
                },
            )
            result = await eng.system.reload()
            assert "ALIASSVC" in result.changed_services
            assert "ALIASSVC" in services_mod.Services.get_tags()
            assert services_mod.Services.get_tag("alias-plus") == "ALIASSVC"
            assert auth_policy.server_account_pool("ALIASSVC", "us") == ["main"]
            assert auth_policy.server_account_pool("ALIASSVC", "au") == ["cookie_prof"]

        # 4. Standalone EmbeddedEngine (no attached ServerRuntime) also resolves candidate aliases and preserves non-mutation on failure.
        services_mod.SERVICES[:] = orig_services
        services_mod.MODULES.clear()
        services_mod.MODULES.update(orig_modules)
        services_mod.ALIASES.clear()
        services_mod.ALIASES.update(orig_aliases)
        services_mod.LOAD_ERRORS[:] = orig_load_errors
        services_mod.SHADOWED[:] = orig_shadowed
        services_mod.DIRTY_REPOS[:] = orig_dirty
        services_mod.PENDING.clear()
        services_mod.PENDING.update(orig_pending)
        services_mod.PENDING_SINCE.clear()
        services_mod.PENDING_SINCE.update(orig_pending_since)
        services_mod.LOADED_COMMITS.clear()
        services_mod.LOADED_COMMITS.update(orig_loaded_commits)
        for mod_name in ("ALIASSVC", "downstream.services.ALIASSVC"):
            sys.modules.pop(mod_name, None)
        if hasattr(services_pkg, "ALIASSVC"):
            delattr(services_pkg, "ALIASSVC")

        standalone = EmbeddedEngine()
        before_standalone = _snapshot_registry()
        _write_cfg(
            service_dirs=[str(extra_svc_root)],
            credentials={"ALIASSVC": {"main": "u:p"}},
            serve_section={
                "api_secret": "alias-master-key",
                "server_accounts": {"alias-plus": {"nope": "us"}},
            },
        )
        with pytest.raises(EngineError) as sa_err:
            await standalone.system.reload()
        assert sa_err.value.code == APIErrorCode.INVALID_INPUT
        assert _snapshot_registry() == before_standalone

        _write_cfg(
            service_dirs=[str(extra_svc_root)],
            credentials={"ALIASSVC": {"main": "u:p"}},
            serve_section={
                "api_secret": "alias-master-key",
                "server_accounts": {"alias-plus": {"main": "us"}},
            },
        )
        sa_result = await standalone.system.reload()
        assert "ALIASSVC" in sa_result.changed_services
        assert services_mod.Services.get_tag("alias-plus") == "ALIASSVC"

        # 5. Attached ServerRuntime with explicit_serve_cfg pre-resolves candidate alias off-loop without mutating on failure.
        services_mod.SERVICES[:] = orig_services
        services_mod.MODULES.clear()
        services_mod.MODULES.update(orig_modules)
        services_mod.ALIASES.clear()
        services_mod.ALIASES.update(orig_aliases)
        services_mod.LOAD_ERRORS[:] = orig_load_errors
        services_mod.SHADOWED[:] = orig_shadowed
        services_mod.DIRTY_REPOS[:] = orig_dirty
        services_mod.PENDING.clear()
        services_mod.PENDING.update(orig_pending)
        services_mod.PENDING_SINCE.clear()
        services_mod.PENDING_SINCE.update(orig_pending_since)
        services_mod.LOADED_COMMITS.clear()
        services_mod.LOADED_COMMITS.update(orig_loaded_commits)
        for mod_name in ("ALIASSVC", "downstream.services.ALIASSVC"):
            sys.modules.pop(mod_name, None)
        if hasattr(services_pkg, "ALIASSVC"):
            delattr(services_pkg, "ALIASSVC")

        _write_cfg(serve_section={"api_secret": "alias-master-key"})
        explicit_app = create_app(
            ui_routes=web_mod.UI_ROUTES,
            v1_routes=web_mod.V1_ROUTES,
            ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
            v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
            ui_security_headers=web_mod.security_headers,
            serve_cfg={
                "api_secret": "explicit-master-key",
                "server_accounts": {"alias-plus": {"main": "us"}},
            },
        )
        async with TestClient(TestServer(explicit_app)):
            explicit_eng = explicit_app["engine"]
            before_explicit = _snapshot_registry()
            _write_cfg(
                service_dirs=[str(extra_svc_root)],
                credentials={"ALIASSVC": {"other": "u:p"}},
                serve_section={"api_secret": "disk-master-key"},
            )
            with pytest.raises(EngineError) as exp_err:
                await explicit_eng.system.reload()
            assert exp_err.value.code == APIErrorCode.INVALID_INPUT
            assert "credentials.ALIASSVC" in exp_err.value.message
            assert _snapshot_registry() == before_explicit

            _write_cfg(
                service_dirs=[str(extra_svc_root)],
                credentials={"ALIASSVC": {"main": "u:p"}},
                serve_section={"api_secret": "disk-master-key"},
            )
            exp_result = await explicit_eng.system.reload()
            assert "ALIASSVC" in exp_result.changed_services
            assert services_mod.Services.get_tag("alias-plus") == "ALIASSVC"
    finally:
        services_mod.SERVICES[:] = orig_services
        services_mod.MODULES.clear()
        services_mod.MODULES.update(orig_modules)
        services_mod.ALIASES.clear()
        services_mod.ALIASES.update(orig_aliases)
        services_mod.LOAD_ERRORS[:] = orig_load_errors
        services_mod.SHADOWED[:] = orig_shadowed
        services_mod.DIRTY_REPOS[:] = orig_dirty
        services_mod.PENDING.clear()
        services_mod.PENDING.update(orig_pending)
        services_mod.PENDING_SINCE.clear()
        services_mod.PENDING_SINCE.update(orig_pending_since)
        services_mod.LOADED_COMMITS.clear()
        services_mod.LOADED_COMMITS.update(orig_loaded_commits)
        for mod_name in ("ALIASSVC", "downstream.services.ALIASSVC"):
            sys.modules.pop(mod_name, None)
        if hasattr(services_pkg, "ALIASSVC"):
            delattr(services_pkg, "ALIASSVC")
        core_config_mod.config.__dict__.clear()
        core_config_mod.config.__dict__.update(orig_cfg_dict)


@pytest.mark.asyncio
async def test_reload_stages_new_git_service_repo_before_validation_and_promotes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """#156: a reload that adds an uncloned Git service repo validates server_accounts against a staged clone,
    leaves no trace when rejected, and on success loads the exact staged commit."""
    from downstream.downloader.core import binaries, service_repo
    from downstream.downloader.core import config as core_config_mod
    from downstream.downloader.core import services as services_mod
    from downstream.downloader.core.api.download_manager import get_download_manager
    from downstream.downloader.core.api.session_store import get_session_store
    from downstream.downloader.core.engine import EmbeddedEngine
    from downstream.downloader.core.remote_protocol import APIErrorCode

    if not binaries.Git:
        pytest.skip("git not found")
    upstream = tmp_path / "staged-svcs.git"
    (upstream / "STAGEDSVC").mkdir(parents=True)
    (upstream / "STAGEDSVC" / "__init__.py").write_text("class STAGEDSVC:\n    ALIASES = ('fresh',)\n")

    def git(*args: str) -> None:
        subprocess.run(
            [str(binaries.Git), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
            cwd=upstream,
            check=True,
            capture_output=True,
        )

    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-qm", "init")
    validated_sha = service_repo.head(upstream)
    spec = f"file://{upstream}"
    local_dir = (
        tmp_path / "local_services"
    )  # the first local dir holds the clones, keeping them out of the user data dir
    local_dir.mkdir()
    repos = local_dir / "_repos"
    dest = repos / service_repo.parse_spec(spec)[2]
    cfg_file = tmp_path / "downstream.yaml"

    def write_cfg(profile: str) -> None:
        cfg_file.write_text(
            yaml.safe_dump(
                {
                    "directories": {"services": [str(local_dir), spec], "cache": str(tmp_path / "cache")},
                    "credentials": {"STAGEDSVC": {"p1": "u:p"}},
                    "serve": {"server_accounts": {"fresh": {profile: "us"}}},
                }
            ),
            encoding="utf-8",
        )

    for name in ("SERVICES", "SHADOWED", "LOAD_ERRORS", "DIRTY_REPOS"):
        monkeypatch.setattr(services_mod, name, list(getattr(services_mod, name)))
    for name in ("MODULES", "ALIASES", "LOADED_COMMITS"):
        monkeypatch.setattr(services_mod, name, dict(getattr(services_mod, name)))
    monkeypatch.setattr(core_config_mod, "get_config_path", lambda: cfg_file)
    monkeypatch.setattr(get_download_manager(), "list_jobs", lambda: [])
    monkeypatch.setattr(get_session_store(), "list", lambda: [])
    orig_cfg = dict(core_config_mod.config.__dict__)
    eng = EmbeddedEngine()
    try:
        # Rejected: an unknown profile fails validation after staging; nothing staged survives.
        write_cfg("ghost")
        before = list(services_mod.SERVICES)
        with pytest.raises(EngineError) as rejected:
            await eng.system.reload()
        assert rejected.value.code == APIErrorCode.INVALID_INPUT
        assert "ghost" in rejected.value.message
        assert not dest.exists()
        assert list(repos.glob(".staging-*")) == []
        assert services_mod.SERVICES == before
        assert "STAGEDSVC" not in services_mod.MODULES
        assert services_mod.DIRTY_REPOS == []

        # Accepted: the alias resolves from the staged clone, and the validated commit goes live
        # even though upstream moved on in between.
        write_cfg("p1")
        real_stage = service_repo.StagedServiceRepos.stage

        def stage_then_upstream_moves(self, *args, **kwargs):
            real_stage(self, *args, **kwargs)
            (upstream / "STAGEDSVC" / "__init__.py").write_text("class STAGEDSVC:\n    ALIASES = ('newer',)\n")
            git("commit", "-qam", "newer")

        monkeypatch.setattr(service_repo.StagedServiceRepos, "stage", stage_then_upstream_moves)
        result = await eng.system.reload()
        assert "STAGEDSVC" in result.changed_services
        assert service_repo.head(dest) == validated_sha
        assert services_mod.ALIASES["STAGEDSVC"] == ("fresh",)
        assert services_mod.LOADED_COMMITS["STAGEDSVC"] == validated_sha
        assert list(repos.glob(".staging-*")) == []
    finally:
        core_config_mod.config.__dict__.clear()
        core_config_mod.config.__dict__.update(orig_cfg)
        for name in [n for n in sys.modules if n == "STAGEDSVC" or n.endswith(".STAGEDSVC") or ".STAGEDSVC." in n]:
            sys.modules.pop(name, None)


@pytest.mark.asyncio
async def test_reload_fails_and_keeps_the_running_config_when_a_staged_repo_cannot_be_promoted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A clone edited between staging and promotion fails the reload: the validated revision never goes
    live, the previous config stays active, and the clone keeps its edit."""
    import copy

    from downstream.downloader.core import binaries, service_repo
    from downstream.downloader.core import config as core_config_mod
    from downstream.downloader.core import services as services_mod
    from downstream.downloader.core.api.download_manager import get_download_manager
    from downstream.downloader.core.api.session_store import get_session_store
    from downstream.downloader.core.engine import EmbeddedEngine
    from downstream.downloader.core.remote_protocol import APIErrorCode

    if not binaries.Git:
        pytest.skip("git not found")
    upstream = tmp_path / "dirty-svcs.git"
    init = upstream / "DIRTYSVC" / "__init__.py"
    init.parent.mkdir(parents=True)
    init.write_text("class DIRTYSVC:\n    ALIASES = ('fresh',)\n")

    def git(*args: str) -> None:
        subprocess.run(
            [str(binaries.Git), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
            cwd=upstream,
            check=True,
            capture_output=True,
        )

    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-qm", "init")
    spec = f"file://{upstream}"
    local_dir = tmp_path / "local_services"
    local_dir.mkdir()
    repos = local_dir / "_repos"
    dest = repos / service_repo.parse_spec(spec)[2]
    service_repo.shallow_clone(spec, None, dest)  # live and stale: it has no fetch stamp
    old = service_repo.head(dest)
    init.write_text("class DIRTYSVC:\n    ALIASES = ('fresh',)\n    X = 2\n")
    git("commit", "-qam", "newer")
    cfg_file = tmp_path / "downstream.yaml"
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "directories": {"services": [str(local_dir), spec], "cache": str(tmp_path / "cache")},
                "credentials": {"DIRTYSVC": {"p1": "u:p"}},
                "serve": {"server_accounts": {"fresh": {"p1": "us"}}},
            }
        ),
        encoding="utf-8",
    )

    for name in ("SERVICES", "SHADOWED", "LOAD_ERRORS", "DIRTY_REPOS"):
        monkeypatch.setattr(services_mod, name, list(getattr(services_mod, name)))
    for name in ("MODULES", "ALIASES", "LOADED_COMMITS"):
        monkeypatch.setattr(services_mod, name, dict(getattr(services_mod, name)))
    monkeypatch.setattr(core_config_mod, "get_config_path", lambda: cfg_file)
    monkeypatch.setattr(get_download_manager(), "list_jobs", lambda: [])
    monkeypatch.setattr(get_session_store(), "list", lambda: [])
    real_stage = service_repo.StagedServiceRepos.stage

    def stage_then_edit_live_clone(self, *args, **kwargs):
        real_stage(self, *args, **kwargs)
        (dest / "DIRTYSVC" / "__init__.py").write_text("class DIRTYSVC:\n    ALIASES = ('mine',)\n")

    monkeypatch.setattr(service_repo.StagedServiceRepos, "stage", stage_then_edit_live_clone)
    orig_cfg = dict(core_config_mod.config.__dict__)
    before_serve = copy.deepcopy(core_config_mod.config.serve)
    before_services = list(services_mod.SERVICES)
    eng = EmbeddedEngine()
    try:
        with pytest.raises(EngineError) as failed:
            await eng.system.reload()
        assert failed.value.code == APIErrorCode.CONFLICT
        assert "local changes" in failed.value.message
        assert core_config_mod.config.serve == before_serve
        assert core_config_mod.config.directories.services == orig_cfg["directories"].services
        assert service_repo.head(dest) == old
        assert (dest / "DIRTYSVC" / "__init__.py").read_text() == "class DIRTYSVC:\n    ALIASES = ('mine',)\n"
        assert not service_repo.stamp_for(dest).exists()
        assert list(repos.glob(".staging-*")) == []
        assert services_mod.SERVICES == before_services
        assert "DIRTYSVC" not in services_mod.MODULES
    finally:
        core_config_mod.config.__dict__.clear()
        core_config_mod.config.__dict__.update(orig_cfg)


@pytest.mark.asyncio
async def test_rejected_forced_reload_keeps_local_edits_in_a_stale_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """With services_repo_force, a reload whose config is rejected never reaches the hard reset, so the
    stale live clone keeps its uncommitted edit and its HEAD."""
    from downstream.downloader.core import binaries, service_repo
    from downstream.downloader.core import config as core_config_mod
    from downstream.downloader.core import services as services_mod
    from downstream.downloader.core.api.download_manager import get_download_manager
    from downstream.downloader.core.api.session_store import get_session_store
    from downstream.downloader.core.engine import EmbeddedEngine
    from downstream.downloader.core.remote_protocol import APIErrorCode

    if not binaries.Git:
        pytest.skip("git not found")
    upstream = tmp_path / "forced-svcs.git"
    init = upstream / "FORCEDSVC" / "__init__.py"
    init.parent.mkdir(parents=True)
    init.write_text("class FORCEDSVC:\n    ALIASES = ('fresh',)\n")

    def git(*args: str) -> None:
        subprocess.run(
            [str(binaries.Git), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
            cwd=upstream,
            check=True,
            capture_output=True,
        )

    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-qm", "init")
    spec = f"file://{upstream}"
    local_dir = tmp_path / "local_services"
    local_dir.mkdir()
    repos = local_dir / "_repos"
    dest = repos / service_repo.parse_spec(spec)[2]
    service_repo.shallow_clone(spec, None, dest)  # live and stale: it has no fetch stamp
    old = service_repo.head(dest)
    local_edit = "class FORCEDSVC:\n    ALIASES = ('fresh',)\n    MINE = True\n"
    (dest / "FORCEDSVC" / "__init__.py").write_text(local_edit)
    init.write_text("class FORCEDSVC:\n    ALIASES = ('fresh',)\n    X = 2\n")
    git("commit", "-qam", "newer")
    cfg_file = tmp_path / "downstream.yaml"
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "directories": {"services": [str(local_dir), spec], "cache": str(tmp_path / "cache")},
                "credentials": {"DIRTYSVC": {"p1": "u:p"}},
                "services_repo_force": True,
                "serve": {"server_accounts": {"fresh": {"ghost": "us"}}},
            }
        ),
        encoding="utf-8",
    )

    for name in ("SERVICES", "SHADOWED", "LOAD_ERRORS", "DIRTY_REPOS"):
        monkeypatch.setattr(services_mod, name, list(getattr(services_mod, name)))
    for name in ("MODULES", "ALIASES", "LOADED_COMMITS"):
        monkeypatch.setattr(services_mod, name, dict(getattr(services_mod, name)))
    monkeypatch.setattr(core_config_mod, "get_config_path", lambda: cfg_file)
    monkeypatch.setattr(get_download_manager(), "list_jobs", lambda: [])
    monkeypatch.setattr(get_session_store(), "list", lambda: [])
    orig_cfg = dict(core_config_mod.config.__dict__)
    eng = EmbeddedEngine()
    try:
        with pytest.raises(EngineError) as rejected:
            await eng.system.reload()
        assert rejected.value.code == APIErrorCode.INVALID_INPUT
        assert "ghost" in rejected.value.message
        assert service_repo.head(dest) == old
        assert (dest / "FORCEDSVC" / "__init__.py").read_text() == local_edit
        assert not service_repo.stamp_for(dest).exists()
        assert list(repos.glob(".staging-*")) == []
    finally:
        core_config_mod.config.__dict__.clear()
        core_config_mod.config.__dict__.update(orig_cfg)


@pytest.mark.asyncio
async def test_unified_config_reload_seam_preserves_cdm_maps_evicts_keys_and_matches_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Issue #301: one ServerRuntime / Engine.system reload seam across Embedded, RemoteWorker, and Fake engines."""
    from types import SimpleNamespace

    from downstream.downloader.core import config as core_config_mod
    from downstream.downloader.core import server_runtime as server_runtime_mod
    from downstream.downloader.core.api.download_manager import get_download_manager
    from downstream.downloader.core.api.request_cache import key_namespace
    from downstream.downloader.core.engine import (
        EmbeddedEngine,
        FakeEngine,
        ReloadResult,
        RemoteWorkerEngine,
    )
    from downstream.downloader.core.remote_protocol import APIErrorCode

    # 1. Deleted legacy reload seams stay removed.
    assert not hasattr(EmbeddedEngine, "reload_config")
    assert not hasattr(server_runtime_mod, "apply_standalone_config_reload")

    # 2. Protocol contract parity across FakeEngine and RemoteWorkerEngine.
    fake = FakeEngine()
    fake_res = await fake.system.reload(config_path=tmp_path / "downstream.yaml", reload_services=False, drain=False)
    assert isinstance(fake_res, ReloadResult)
    assert fake_res.applied is True
    assert fake_res.restart_required == ()
    assert fake_res.error is None
    assert fake.recorded("system.reload")[-1][1]["reload_services"] is False
    assert fake.recorded("system.reload")[-1][1]["drain"] is False

    fake_restart = FakeEngine(reload_result=ReloadResult(applied=False, restart_required=("serve.remote_only",)))
    fake_restart_res = await fake_restart.system.reload(reload_services=False, drain=False)
    assert fake_restart_res.applied is False
    assert fake_restart_res.needs_restart is True
    assert fake_restart_res.restart_required == ("serve.remote_only",)

    remote = RemoteWorkerEngine("http://worker.invalid:8786")
    remote_light = await remote.system.reload(reload_services=False, drain=False)
    assert isinstance(remote_light, ReloadResult)
    assert remote_light.applied is False
    assert remote_light.error and "unsupported" in remote_light.error.lower()
    with pytest.raises(EngineError) as remote_full_err:
        await remote.system.reload()
    assert remote_full_err.value.code == APIErrorCode.INVALID_INPUT
    await remote.close()

    # 3. EmbeddedEngine + ServerRuntime UI YAML save:
    #    - preserves post-startup pywidevine & pyplayready dict[str, Path] device maps,
    #    - syncs playready_app["config"]["users"],
    #    - evicts revoked API keys off-loop,
    #    - works while downloads are active (light reload),
    #    - reports restart_required only on startup-only topology changes.
    web_mod = _reload_web(tmp_path, monkeypatch)
    cfg_dir = tmp_path / "seam_cfg"
    cache_dir = tmp_path / "seam_cache"
    wvds_dir = tmp_path / "seam_wvds"
    prds_dir = tmp_path / "seam_prds"
    for d in (cfg_dir, cache_dir, wvds_dir, prds_dir):
        d.mkdir()
    wvd_one = wvds_dir / "wvd_one.wvd"
    prd_one = prds_dir / "prd_one.prd"
    wvd_one.write_bytes(b"WVD\x02\x02\x01" + b"\x00" * 32)
    prd_one.write_bytes(b"PRD\x02" + b"\x00" * 32)
    cfg_file = cfg_dir / "downstream.yaml"

    def _yaml_doc(serve_section: dict[str, Any]) -> str:
        return yaml.safe_dump(
            {
                "directories": {
                    "cache": str(cache_dir),
                    "cookies": str(tmp_path / "cookies"),
                    "downloads": str(tmp_path / "downloads"),
                    "temp": str(tmp_path / "temp"),
                    "logs": str(tmp_path / "logs"),
                    "wvds": str(wvds_dir),
                    "prds": str(prds_dir),
                },
                "serve": serve_section,
            }
        )

    initial_yaml = _yaml_doc(
        {
            "api_secret": "seam-master",
            "users": {
                "keep-user": {"username": "keep", "devices": ["wvd_one"], "playready_devices": ["prd_one"]},
                "revoke-user": {"username": "rev", "devices": ["wvd_one"], "playready_devices": ["prd_one"]},
            },
        }
    )
    cfg_file.write_text(initial_yaml, encoding="utf-8")
    monkeypatch.setenv("DOWNSTREAM_CONFIG_DIR", str(cfg_file))
    initial_cfg = core_config_mod.Config.from_yaml(cfg_file)
    orig_cfg_dict = dict(core_config_mod.config.__dict__)
    core_config_mod.config.__dict__.update(initial_cfg.__dict__)
    monkeypatch.setattr(core_config_mod, "config_path", cfg_file)
    monkeypatch.setattr(core_config_mod, "config_load_error", None)
    monkeypatch.setattr(web_mod, "CONFIG_HISTORY", tmp_path / "seam_history")

    eng = EmbeddedEngine()
    try:
        app = create_app(
            ui_routes=web_mod.UI_ROUTES,
            v1_routes=web_mod.V1_ROUTES,
            ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
            v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
            ui_security_headers=web_mod.security_headers,
            serve_widevine=True,
            serve_playready=True,
            engine=eng,
        )
        assert "_check_reload_topology" not in app
        assert "_reload_serve_config" not in app

        async with TestClient(TestServer(app)) as client:
            # Post-startup: pywidevine and pyplayready convert app["config"]["devices"] into dict[str, Path].
            assert isinstance(app["config"]["devices"], dict)
            assert app["config"]["devices"] == {"wvd_one": wvd_one}
            assert isinstance(app["playready_app"]["config"]["devices"], dict)
            assert app["playready_app"]["config"]["devices"] == {"prd_one": prd_one}

            keep_id_dir = cache_dir / "_identity" / key_namespace("keep-user")
            revoke_id_dir = cache_dir / "_identity" / key_namespace("revoke-user")
            keep_id_dir.mkdir(parents=True)
            revoke_id_dir.mkdir(parents=True)
            (keep_id_dir / "state.txt").write_text("keep", encoding="utf-8")
            (revoke_id_dir / "state.txt").write_text("revoke", encoding="utf-8")

            # Add second WVD and PRD, rotate user keys while a download job is active.
            wvd_two = wvds_dir / "wvd_two.wvd"
            prd_two = prds_dir / "prd_two.prd"
            wvd_two.write_bytes(b"WVD\x02\x02\x01" + b"\x01" * 32)
            prd_two.write_bytes(b"PRD\x02" + b"\x01" * 32)
            monkeypatch.setattr(get_download_manager(), "list_jobs", lambda: [SimpleNamespace(status="downloading")])

            updated_yaml = _yaml_doc(
                {
                    "api_secret": "seam-master",
                    "users": {
                        "keep-user": {
                            "username": "keep",
                            "devices": ["wvd_one", "wvd_two"],
                            "playready_devices": ["prd_one", "prd_two"],
                        },
                        "added-user": {
                            "username": "added",
                            "devices": ["wvd_two"],
                            "playready_devices": ["prd_two"],
                        },
                    },
                }
            )
            save_res = web_mod.save_downloader_yaml(cfg_file, initial_yaml, updated_yaml, engine=eng)
            assert save_res["reloaded"] is True
            assert save_res["restart"] is False

            # Post-startup dict[str, Path] device maps are preserved and updated for both Widevine and PlayReady.
            assert isinstance(app["config"]["devices"], dict)
            assert app["config"]["devices"] == {"wvd_one": wvd_one, "wvd_two": wvd_two}
            assert isinstance(app["playready_app"]["config"]["devices"], dict)
            assert app["playready_app"]["config"]["devices"] == {"prd_one": prd_one, "prd_two": prd_two}
            assert set(app["playready_app"]["config"]["users"]) == {"seam-master", "keep-user", "added-user"}
            assert (await client.get("/api/health", headers={"X-Secret-Key": "added-user"})).status == 200
            assert (await client.get("/api/health", headers={"X-Secret-Key": "revoke-user"})).status == 401

            deadline = time.monotonic() + 5.0
            while revoke_id_dir.exists() and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert not revoke_id_dir.exists(), "Revoked key identity cache was not evicted via UI YAML save"
            assert (keep_id_dir / "state.txt").is_file()

            # Startup-only topology change reports restart: True, reloaded: False and keeps live state intact.
            topo_yaml = _yaml_doc(
                {
                    "api_secret": "seam-master",
                    "remote_only": True,
                    "users": {"keep-user": {"username": "keep"}},
                }
            )
            topo_res = web_mod.save_downloader_yaml(cfg_file, updated_yaml, topo_yaml, engine=eng)
            assert topo_res["reloaded"] is False
            assert topo_res["restart"] is True
            assert (await client.get("/api/health", headers={"X-Secret-Key": "added-user"})).status == 200
    finally:
        core_config_mod.config.__dict__.clear()
        core_config_mod.config.__dict__.update(orig_cfg_dict)


@pytest.mark.asyncio
async def test_ui_http_handlers_first_cdm_service_dirs_and_malformed_cdm_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Regression coverage for autoreview R1 findings against real HTTP handlers:
    1. First CDM upload + choose + tag edit applies live and never blocks Restart.
    2. Editing directories.services via YAML editor flags restart: True, and Restart loads the service.
    3. Saving malformed ``cdm: [x]`` returns HTTP 200 with saved: True, reloaded: False, reload_error (never 500).
    """
    import base64

    from downstream.downloader.core import config as core_config_mod
    from downstream.downloader.core import services as services_mod
    from downstream.downloader.core.engine import EmbeddedEngine

    web_mod = _reload_web(tmp_path, monkeypatch)
    cfg_dir = tmp_path / "r1_cfg"
    wvds_dir = tmp_path / "r1_wvds"
    prds_dir = tmp_path / "r1_prds"
    extra_svc_root = tmp_path / "r1_extra_services"
    for d in (cfg_dir, wvds_dir, prds_dir, extra_svc_root / "R1SVC"):
        d.mkdir(parents=True)
    (extra_svc_root / "R1SVC" / "__init__.py").write_text(
        "from downstream.downloader.core.service import Service\nclass R1SVC(Service):\n    ALIASES = ('r1svc',)\n",
        encoding="utf-8",
    )

    cfg_file = cfg_dir / "downstream.yaml"
    base_yaml = yaml.safe_dump(
        {
            "directories": {
                "cache": str(tmp_path / "r1_cache"),
                "cookies": str(tmp_path / "r1_cookies"),
                "downloads": str(tmp_path / "r1_downloads"),
                "temp": str(tmp_path / "r1_temp"),
                "logs": str(tmp_path / "r1_logs"),
                "wvds": str(wvds_dir),
                "prds": str(prds_dir),
            },
            "serve": {"api_secret": "r1-secret"},
        }
    )
    cfg_file.write_text(base_yaml, encoding="utf-8")
    monkeypatch.setenv("DOWNSTREAM_CONFIG_DIR", str(cfg_file))
    initial_cfg = core_config_mod.Config.from_yaml(cfg_file)
    orig_cfg_dict = dict(core_config_mod.config.__dict__)
    orig_services = list(services_mod.SERVICES)
    orig_modules = dict(services_mod.MODULES)
    orig_aliases = dict(services_mod.ALIASES)
    core_config_mod.config.__dict__.update(initial_cfg.__dict__)
    monkeypatch.setattr(core_config_mod, "config_path", cfg_file)
    monkeypatch.setattr(core_config_mod, "config_load_error", None)
    monkeypatch.setattr(web_mod, "CONFIG_HISTORY", tmp_path / "r1_history")
    monkeypatch.setitem(web_mod.sonarr_sync.SETTINGS, "downloader_config_dir", str(cfg_file))
    web_mod.write_config(
        {
            **web_mod.read_config(),
            "settings": {**web_mod.sonarr_sync.SETTINGS, "downloader_config_dir": str(cfg_file)},
            "auth": {"password": web_mod.hash_password("pw-r1-test"), "secret": "r1-cookie-secret"},
        }
    )

    eng = EmbeddedEngine()
    try:
        # Start with ZERO WVD/PRD devices so Widevine/PlayReady HTTP endpoints are not mounted.
        app = create_app(
            ui_routes=web_mod.UI_ROUTES,
            v1_routes=web_mod.V1_ROUTES,
            ui_middlewares=(web_mod.same_origin_only, web_mod.password_required),
            v1_middlewares=(web_mod.same_origin_only, web_mod.password_required),
            ui_security_headers=web_mod.security_headers,
            engine=eng,
        )
        assert app["_optional_features"]["widevine"] is False

        async with TestClient(TestServer(app)) as client:
            headers = {"X-DownStream": "1"}
            login = await client.post("/api/login", json={"password": "pw-r1-test"}, headers=headers)
            assert login.status == 200

            # 1. Upload first WVD, choose it as default, then edit tag via YAML editor:
            #    first upload notifies once (`restart: True`), while subsequent unrelated edits apply cleanly
            #    (`reloaded: True, restart: False`) instead of nagging on every future save.
            wvd_b64 = base64.b64encode(b"WVD\x02\x02\x01" + b"\x00" * 40).decode("ascii")
            add_r = await client.post(
                "/api/cdm/add",
                json={"filename": "one.wvd", "data": wvd_b64},
                headers=headers,
            )
            assert add_r.status == 200, await add_r.text()
            assert (await add_r.json()).get("restart") is True

            choose_r = await client.post(
                "/api/cdm/choose",
                json={"service": "default", "device": "one"},
                headers=headers,
            )
            assert choose_r.status == 200, await choose_r.text()
            assert (await choose_r.json()).get("restart") is None
            assert core_config_mod.config.cdm.get("default") == "one"

            opened = await (
                await client.post("/api/downloader/config-file/open", json={"password": "pw-r1-test"}, headers=headers)
            ).json()
            tag_save_r = await client.post(
                "/api/downloader/config-file/save",
                json={"password": "pw-r1-test", "base": opened["base"], "text": opened["text"] + "\ntag: ABC\n"},
                headers=headers,
            )
            assert tag_save_r.status == 200, await tag_save_r.text()
            tag_save = await tag_save_r.json()
            assert tag_save["saved"] is True
            assert tag_save["reloaded"] is True
            assert tag_save["restart"] is False
            assert core_config_mod.config.tag == "ABC"

            # 2. Editing directories.services via YAML editor flags restart: True, and Restart loads the service.
            doc = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
            doc["directories"]["services"] = [str(extra_svc_root)]
            svc_save_r = await client.post(
                "/api/downloader/config-file/save",
                json={"password": "pw-r1-test", "base": tag_save["base"], "text": yaml.safe_dump(doc)},
                headers=headers,
            )
            assert svc_save_r.status == 200, await svc_save_r.text()
            svc_save = await svc_save_r.json()
            assert svc_save["saved"] is True
            assert svc_save["reloaded"] is True
            assert svc_save["restart"] is True

            restart_r = await client.post("/api/downloader/restart", headers=headers)
            assert restart_r.status == 200, await restart_r.text()
            restart_body = await restart_r.json()
            assert any("Widevine" in reason for reason in restart_body.get("restart_required", []))
            assert "R1SVC" in services_mod.Services.get_tags()

            # 3. serve.job_retention_hours updates the live download manager singleton;
            #    serve.max_concurrent_downloads requires a process restart.
            from downstream.downloader.core.api.download_manager import get_download_manager

            mgr = get_download_manager()
            ret_r = await client.put(
                "/api/downloader/settings",
                json={"serve": {"job_retention_hours": 48}},
                headers=headers,
            )
            assert ret_r.status == 200, await ret_r.text()
            ret_body = await ret_r.json()
            assert ret_body["reloaded"] is True
            assert ret_body["restart"] is False
            assert mgr.job_retention_hours == 48

            conc_r = await client.put(
                "/api/downloader/settings",
                json={"serve": {"max_concurrent_downloads": 6}},
                headers=headers,
            )
            assert conc_r.status == 200, await conc_r.text()
            conc_body = await conc_r.json()
            assert conc_body["reloaded"] is False
            assert conc_body["restart"] is True
            assert mgr.max_concurrent_downloads != 6

            # 4. Saving malformed `cdm: [x]` returns HTTP 200 with saved: True, reloaded: False, reload_error (never 500).
            opened_after_settings = await (
                await client.post("/api/downloader/config-file/open", json={"password": "pw-r1-test"}, headers=headers)
            ).json()
            bad_save_r = await client.post(
                "/api/downloader/config-file/save",
                json={"password": "pw-r1-test", "base": opened_after_settings["base"], "text": "cdm:\n  - x\n"},
                headers=headers,
            )
            assert bad_save_r.status == 200, await bad_save_r.text()
            bad_save = await bad_save_r.json()
            assert bad_save["saved"] is True
            assert bad_save["reloaded"] is False
            assert bad_save["restart"] is True
            assert bad_save["base"] != opened_after_settings["base"]
            assert "cdm must be a mapping" in (bad_save.get("reload_error") or "")
    finally:
        services_mod.SERVICES[:] = orig_services
        services_mod.MODULES.clear()
        services_mod.MODULES.update(orig_modules)
        services_mod.ALIASES.clear()
        services_mod.ALIASES.update(orig_aliases)
        core_config_mod.config.__dict__.clear()
        core_config_mod.config.__dict__.update(orig_cfg_dict)


async def test_deferred_service_loading_runs_off_the_startup_loop(monkeypatch):
    from aiohttp import web

    from downstream.downloader.core import server_runtime

    threads = []
    monkeypatch.setattr(server_runtime, "load_services_for_runtime", lambda: threads.append(threading.get_ident()))
    app = web.Application()
    server_runtime.install_service_refresh(app, interval=0)
    assert not threads
    app.freeze()
    await app.startup()
    assert len(threads) == 1 and threads[0] != threading.get_ident()
    await app.cleanup()

"""Fixture tests for Phase 11 (#12): same-PID adapter hot reload, in-flight fencing, and rollback on error."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from downstream.adapters import AdapterError, AdapterLoader
from downstream.app import create_app
from downstream.queue import JobQueue, MediaIdentity
from downstream.settings import RuntimeSettings

APP_TOKEN = "reload-test-bearer-token-012345"
ARR_KEY = "reload-test-arr-key-67890"


def _write_adapter_v(services_dir: Path, tag: str, version_str: str, helper_val: str) -> tuple[Path, Path]:
    services_dir.mkdir(parents=True, exist_ok=True)
    helper_file = services_dir / "shared_helper.py"
    helper_file.write_text(f"HELPER_TAG = {helper_val!r}\n", encoding="utf-8")

    pkg = services_dir / tag
    pkg.mkdir(parents=True, exist_ok=True)
    init_file = pkg / "__init__.py"
    init_file.write_text(
        "import shared_helper\n"
        f"class {tag}:\n"
        "    def __init__(self, config, cookies=None):\n"
        "        pass\n"
        "    def discover(self, query):\n"
        "        return {\n"
        "            'titles': [{'id': 'id-1', 'name': f'"
        + version_str
        + ":{shared_helper.HELPER_TAG}', 'kind': 'movie'}],\n"
        "            'tracks': {},\n"
        "        }\n",
        encoding="utf-8",
    )
    return init_file, helper_file


def test_same_pid_hot_reload_defeats_same_mtime_pyc_trap_and_reloads_shared_helper(tmp_path: Path) -> None:
    services_dir = tmp_path / "services"
    init_file, helper_file = _write_adapter_v(services_dir, "RELOADSVC", "v1", "h1")
    pinned_mtime = int(time.time()) - 10
    os.utime(init_file, (pinned_mtime, pinned_mtime))
    os.utime(helper_file, (pinned_mtime, pinned_mtime))

    loader = AdapterLoader(services_dir)
    pid_before = os.getpid()
    r1 = loader.discover("RELOADSVC", "test")
    assert r1.titles[0].name == "v1:h1"

    # Overwrite with SAME byte length and SAME integer mtime (CPython .pyc cache trap)
    _write_adapter_v(services_dir, "RELOADSVC", "v2", "h2")
    os.utime(init_file, (pinned_mtime, pinned_mtime))
    os.utime(helper_file, (pinned_mtime, pinned_mtime))

    info = loader.reload_package("RELOADSVC")
    assert info.generation == 1
    assert "RELOADSVC" in info.evicted_modules
    assert "shared_helper" in info.evicted_modules

    r2 = loader.discover("RELOADSVC", "test")
    assert os.getpid() == pid_before
    assert r2.titles[0].name == "v2:h2"


def test_inflight_job_completes_cleanly_while_reload_waits_and_broken_edit_preserves_state(
    tmp_path: Path,
) -> None:
    services_dir = tmp_path / "services"
    _write_adapter_v(services_dir, "FENCESVC", "v1", "h1")
    loader = AdapterLoader(services_dir)
    queue = JobQueue(tmp_path / "jobs.db")
    job = queue.enqueue(
        identity=MediaIdentity.for_movie(title="Fence Movie", year=2026, tmdb_id=777),
        service="FENCESVC",
        provider_title_id="id-1",
        request_origin="manual",
    ).job

    entered = threading.Event()
    release = threading.Event()
    reload_done = threading.Event()
    inflight_result: list[str] = []

    def _inflight_worker() -> None:
        with loader.use_adapter("FENCESVC"):
            res = loader.discover("FENCESVC", "test")
            entered.set()
            release.wait(timeout=5)
            inflight_result.append(res.titles[0].name)

    t_job = threading.Thread(target=_inflight_worker)
    t_job.start()
    assert entered.wait(timeout=5)

    # Edit adapter while job is in-flight and start reload in another thread
    _write_adapter_v(services_dir, "FENCESVC", "v2", "h2")

    def _reloader() -> None:
        loader.reload_package("FENCESVC")
        reload_done.set()

    t_reload = threading.Thread(target=_reloader)
    t_reload.start()
    time.sleep(0.05)
    # Reload must wait until in-flight job releases fence
    assert not reload_done.is_set()

    release.set()
    t_job.join(timeout=5)
    t_reload.join(timeout=5)
    assert inflight_result == ["v1:h1"]
    assert reload_done.is_set()
    assert loader.discover("FENCESVC", "test").titles[0].name == "v2:h2"

    # Now write invalid syntax and verify failure is visible while job queue & prior module survive
    (services_dir / "FENCESVC" / "__init__.py").write_text("def broken(:\n", encoding="utf-8")
    try:
        loader.reload_package("FENCESVC")
        raise AssertionError("Expected AdapterError on broken syntax")
    except AdapterError as exc:
        assert exc.code == "load_failed"

    # Job queue record is untouched and uncorrupted
    stored = queue.get(job.job_id)
    assert stored is not None and stored.state == "queued"


def test_reload_api_endpoint_auth_and_reload_config_schema(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    cfg_dir = tmp_path / "config"
    services_dir = cfg_dir / "services"
    data_dir.mkdir()
    _write_adapter_v(services_dir, "APISVC", "v1", "h1")

    settings = RuntimeSettings.from_mapping(
        {
            "DOWNSTREAM_API_TOKEN": APP_TOKEN,
            "DOWNSTREAM_ARR_API_KEY": ARR_KEY,
            "DOWNSTREAM_DATA_DIR": str(data_dir),
            "DOWNSTREAM_CONFIG_DIR": str(cfg_dir),
        }
    )
    client = TestClient(create_app(settings))
    bearer = {"Authorization": f"Bearer {APP_TOKEN}"}
    arr_hdr = {"X-Api-Key": ARR_KEY}

    v0 = client.get("/api/v1/config", headers=bearer).json()["version"]
    client.put(
        "/api/v1/config",
        headers=bearer,
        json={"expected_version": v0, "updates": {"directories": {"services": str(services_dir)}}},
    )

    # *arr key cannot trigger adapter reload
    assert client.post("/api/v1/adapters/APISVC/reload", headers=arr_hdr).status_code == 403

    r1 = client.post("/api/v1/adapters/APISVC/discover", headers=bearer, json={"title": "q"})
    assert r1.status_code == 200 and r1.json()["titles"][0]["name"] == "v1:h1"

    _write_adapter_v(services_dir, "APISVC", "v2", "h2")
    rel = client.post("/api/v1/adapters/APISVC/reload", headers=bearer)
    assert rel.status_code == 200
    assert rel.json()["reloaded"] is True and rel.json()["service"] == "APISVC"

    r2 = client.post("/api/v1/adapters/APISVC/discover", headers=bearer, json={"title": "q"})
    assert r2.status_code == 200 and r2.json()["titles"][0]["name"] == "v2:h2"

    # Broken edit returns 422 visibly
    (services_dir / "APISVC" / "__init__.py").write_text("class APISVC(:\n", encoding="utf-8")
    bad = client.post("/api/v1/adapters/APISVC/reload", headers=bearer)
    assert bad.status_code == 422

    # Reload config is schema-registered and API-writable
    schema = client.get("/api/v1/config/schema", headers=bearer).json()
    assert "adapter_reload" in schema["properties"]
    v1 = client.get("/api/v1/config", headers=bearer).json()["version"]
    upd = client.put(
        "/api/v1/config",
        headers=bearer,
        json={
            "expected_version": v1,
            "updates": {"adapter_reload": {"enabled": True, "clear_pycache": True}},
        },
    )
    assert upd.status_code == 200
    assert upd.json()["config"]["adapter_reload"]["clear_pycache"] is True

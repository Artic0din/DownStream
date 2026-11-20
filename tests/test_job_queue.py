"""Fixture tests for Phase 10 (#11): canonical dedupe queue, import_owner, restart resume, and API routes."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from downstream.app import create_app
from downstream.queue import JobQueue, MediaIdentity
from downstream.settings import RuntimeSettings

APP_TOKEN = "queue-test-bearer-token-012345"
ARR_KEY = "queue-test-arr-key-67890"


def test_concurrent_scheduler_and_arr_requests_converge_to_one_job_and_one_import(tmp_path: Path) -> None:
    queue = JobQueue(tmp_path / "jobs.db")
    ep_from_aubc = MediaIdentity.for_episode(title="Bluey", season=1, episode=1, tvdb_id=354308)
    ep_from_nine = MediaIdentity.for_episode(title="Bluey (AU)", season=1, episode=1, tvdb_id=354308)
    assert ep_from_aubc.dedupe_key == ep_from_nine.dedupe_key

    def _enqueue(idx: int) -> tuple[str, bool, str]:
        if idx % 2 == 0:
            res = queue.enqueue(
                identity=ep_from_aubc,
                service="AUBC",
                provider_title_id="CH1702Q005S00",
                request_origin="scheduler",
            )
        else:
            res = queue.enqueue(
                identity=ep_from_nine,
                service="NINE",
                provider_title_id="nine-alt-999",
                request_origin="arr",
            )
        return res.job.job_id, res.created, res.job.import_owner

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_enqueue, range(8)))

    job_ids = {r[0] for r in results}
    created_count = sum(1 for r in results if r[1])
    owners = {r[2] for r in results}
    assert len(job_ids) == 1
    assert created_count == 1
    assert len(owners) == 1 and next(iter(owners)) in {"downstream", "arr"}

    # Movie dedupe across providers + distinct media remain distinct
    m1 = queue.enqueue(
        identity=MediaIdentity.for_movie(title="The Matrix", year=1999, tmdb_id=603),
        service="STAN",
        provider_title_id="stan-603",
        request_origin="scheduler",
    )
    m2 = queue.enqueue(
        identity=MediaIdentity.for_movie(title="Matrix", year=1999, tmdb_id=603),
        service="NF",
        provider_title_id="nf-20557",
        request_origin="arr",
    )
    ep2 = queue.enqueue(
        identity=MediaIdentity.for_episode(title="Bluey", season=1, episode=2, tvdb_id=354308),
        service="AUBC",
        provider_title_id="CH1702Q005S00-e2",
        request_origin="scheduler",
    )
    assert m1.created is True and m2.created is False and m1.job.job_id == m2.job.job_id
    assert m1.job.import_owner == "downstream"
    assert ep2.created is True and ep2.job.job_id not in job_ids


def test_restart_checkpoint_resume_and_single_import_guard_and_failure_state(tmp_path: Path) -> None:
    db_path = tmp_path / "jobs.db"
    q1 = JobQueue(db_path)
    ep = MediaIdentity.for_episode(title="Bluey", season=1, episode=3, tvdb_id=354308)
    created = q1.enqueue(identity=ep, service="AUBC", provider_title_id="p1", request_origin="scheduler")
    job_id = created.job.job_id

    q1.advance_checkpoint(job_id, state="running", checkpoint_stage="muxed", output_path="/downloads/e3.mkv")

    # Simulate process restart by opening a fresh JobQueue on the same SQLite DB
    q2 = JobQueue(db_path)
    resumable = q2.list_resumable()
    assert len(resumable) == 1
    assert resumable[0].job_id == job_id
    assert resumable[0].checkpoint_stage == "muxed"

    # First import succeeds; second import attempt is refused without duplicating
    assert q2.claim_import(job_id) is True
    assert q2.claim_import(job_id) is False
    imported = q2.get(job_id)
    assert imported is not None and imported.state == "completed" and imported.imported is True

    # Failed job exposes visible error state without silently creating a duplicate
    ep_fail = MediaIdentity.for_episode(title="Bluey", season=1, episode=4, tvdb_id=354308)
    f1 = q2.enqueue(identity=ep_fail, service="AUBC", provider_title_id="p4", request_origin="arr")
    q2.mark_failed(f1.job.job_id, "upstream_404: manifest missing")
    f_dup = q2.enqueue(identity=ep_fail, service="AUBC", provider_title_id="p4", request_origin="arr")
    assert f_dup.created is False
    assert f_dup.job.state == "failed"
    assert f_dup.job.error_message == "upstream_404: manifest missing"

    retried = q2.retry(f1.job.job_id)
    assert retried.state == "queued" and retried.error_message is None and retried.attempts == 1


def test_jobs_api_auth_search_creates_no_jobs_and_queue_config_schema(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    cfg_dir = tmp_path / "config"
    svc_dir = cfg_dir / "services" / "DEMO"
    data_dir.mkdir()
    svc_dir.mkdir(parents=True)
    (svc_dir / "__init__.py").write_text(
        "class DEMO:\n"
        "    def __init__(self, config, cookies=None):\n"
        "        pass\n"
        "    def discover(self, query):\n"
        "        return {'titles': [{'id': 'd1', 'name': 'Demo', 'kind': 'movie'}], 'tracks': {}}\n",
        encoding="utf-8",
    )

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

    # Point directories.services to test services folder
    v0 = client.get("/api/v1/config", headers=bearer).json()["version"]
    assert (
        client.put(
            "/api/v1/config",
            headers=bearer,
            json={
                "expected_version": v0,
                "updates": {"directories": {"services": str(cfg_dir / "services")}},
            },
        ).status_code
        == 200
    )

    # *arr key cannot touch /api/v1/jobs
    assert client.get("/api/v1/jobs", headers=arr_hdr).status_code == 403

    # Search/discover alone creates zero jobs
    disc = client.post("/api/v1/adapters/DEMO/discover", headers=bearer, json={"title": "demo"})
    assert disc.status_code == 200
    assert client.get("/api/v1/jobs", headers=bearer).json()["jobs"] == []

    # Creating a job via API sets import_owner based on request_origin and deduplicates
    payload = {
        "media_type": "episode",
        "title": "Bluey",
        "season": 1,
        "episode": 5,
        "tvdb_id": 354308,
        "service": "DEMO",
        "provider_title_id": "d1",
        "request_origin": "arr",
    }
    r1 = client.post("/api/v1/jobs", headers=bearer, json=payload)
    r2 = client.post("/api/v1/jobs", headers=bearer, json={**payload, "request_origin": "scheduler"})
    assert r1.status_code == 201 and r1.json()["created"] is True
    assert r1.json()["job"]["import_owner"] == "arr"
    assert r2.status_code == 200 and r2.json()["created"] is False
    assert r2.json()["job"]["job_id"] == r1.json()["job"]["job_id"]

    # Queue settings are schema-registered and API-writable
    schema = client.get("/api/v1/config/schema", headers=bearer).json()
    assert "queue" in schema["properties"]
    v1 = client.get("/api/v1/config", headers=bearer).json()["version"]
    upd = client.put(
        "/api/v1/config",
        headers=bearer,
        json={"expected_version": v1, "updates": {"queue": {"max_concurrent_jobs": 4, "retry_limit": 2}}},
    )
    assert upd.status_code == 200
    assert upd.json()["config"]["queue"]["max_concurrent_jobs"] == 4

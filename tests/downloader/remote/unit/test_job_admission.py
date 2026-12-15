"""Download job admission: one checked, merged and allowed job spec for a create and for a retry."""

import asyncio
from types import SimpleNamespace

import pytest

from downstream.downloader.core.api import auth_policy, job_admission, relay_pool
from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.config import config
from downstream.downloader.core.engine import EmbeddedEngine
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.downloader.core.services import Services

pytestmark = pytest.mark.unit


@pytest.fixture
def server(monkeypatch, tmp_path):
    """A server with the EXAMPLE service installed and no serve or service config."""
    monkeypatch.setattr(config, "serve", {}, raising=False)
    monkeypatch.setattr(config, "services", {}, raising=False)
    monkeypatch.setattr(config.directories, "downloads", tmp_path)
    monkeypatch.setattr(auth_policy, "validate_service", lambda tag, policy=None: "EXAMPLE")
    monkeypatch.setattr(Services, "load", lambda tag: SimpleNamespace())
    return tmp_path


def admit(body):
    return asyncio.run(job_admission.admit_job({"service": "example", "title_id": "t1", **body}))


def test_a_retry_admits_the_same_job_as_its_create(server):
    spec = admit({"workers": 4, "output_dir": "shows", "lang": ["en"]})
    again = admit(job_admission.resubmission(spec.service, spec.title_id, spec.params))
    assert again == spec
    assert spec.params["client_keys"] == ["lang", "output_dir", "workers"]
    assert spec.params["output_dir"] == str((server / "shows").resolve())


def test_a_retry_takes_the_server_defaults_of_today(server, monkeypatch):
    spec = admit({"lang": ["en"]})
    monkeypatch.setattr(config, "serve", {"workers": 9})
    again = admit(job_admission.resubmission(spec.service, spec.title_id, spec.params))
    assert again.params["workers"] == 9
    assert again.params["lang"] == ["en"]


def test_a_retry_whose_parameters_no_longer_pass_gets_the_refusal_of_a_create(server, monkeypatch, tmp_path_factory):
    spec = admit({"output_dir": "shows"})
    monkeypatch.setattr(config.directories, "downloads", tmp_path_factory.mktemp("moved"))
    with pytest.raises(APIError) as retried:
        admit(job_admission.resubmission(spec.service, spec.title_id, spec.params))
    with pytest.raises(APIError) as created:
        admit({"output_dir": spec.params["output_dir"]})
    assert retried.value.error_code is created.value.error_code is APIErrorCode.INVALID_PARAMETERS
    assert retried.value.message == created.value.message


def test_a_job_without_a_client_keys_stamp_resubmits_every_parameter_but_the_server_stamps():
    body = job_admission.resubmission("EXAMPLE", "t1", {"workers": 2, "server_proxy": True})
    assert body == {"workers": 2, "service": "EXAMPLE", "title_id": "t1"}


def test_the_server_proxy_stamp_comes_from_the_key_policy(server):
    assert admit({"server_proxy": True}).params["server_proxy"] is False


def test_a_profile_that_names_a_path_is_invalid_parameters(server):
    with pytest.raises(APIError) as ei:
        admit({"profile": "../x"})
    assert ei.value.error_code is APIErrorCode.INVALID_PARAMETERS
    assert ei.value.details == {"service": "EXAMPLE", "title_id": "t1"}


def test_a_serve_default_that_dl_refuses_with_the_request_is_refused_at_create(server, monkeypatch):
    monkeypatch.setattr(config, "serve", {"sample": "120-180"})
    with pytest.raises(APIError) as ei:
        admit({"include_sample": True})
    assert ei.value.error_code is APIErrorCode.INVALID_PARAMETERS
    assert "--include-sample" in ei.value.message


@pytest.mark.parametrize(
    ("serve", "services", "body", "prefix"),
    [
        ({"workers": 0}, {}, {}, "serve: workers"),
        ({}, {"EXAMPLE": {"dl": {"imdb_id": "nope"}}}, {}, "services.EXAMPLE.dl: imdb_id"),
        ({"no_subs": "maybe"}, {}, {}, "serve: Invalid no_subs"),
        ({"wanted": "zz"}, {}, {}, "serve: Invalid wanted"),
        ({"all_drm": True}, {}, {"cdm": "dev"}, "all_drm needs a CDM"),
    ],
)
def test_a_bad_config_default_is_refused_at_admission(server, monkeypatch, serve, services, body, prefix):
    monkeypatch.setattr(config, "serve", serve)
    monkeypatch.setattr(config, "services", services)
    with pytest.raises(APIError) as ei:
        admit(body)
    assert ei.value.error_code is APIErrorCode.INVALID_PARAMETERS
    assert ei.value.message.startswith(prefix)


def test_a_bad_config_default_that_a_later_layer_replaces_is_not_read(server, monkeypatch):
    monkeypatch.setattr(config, "serve", {"workers": 0, "imdb_id": "nope"})
    monkeypatch.setattr(config, "services", {"EXAMPLE": {"dl": {"workers": 4, "tmdb_id": -3}}})
    params = admit({"imdb_id": "tt1", "tmdb_id": None}).params
    assert (params["workers"], params["imdb_id"]) == (4, "tt1")


def test_a_relayed_job_does_not_read_the_local_service_defaults(server, monkeypatch):
    async def relay(data, policy):
        return "box", {"tag": "EXAMPLE"}, {**data, "service": "EXAMPLE"}

    monkeypatch.setattr(relay_pool, "relay_target", relay)
    monkeypatch.setattr(config, "services", {"EXAMPLE": {"dl": {"workers": 0}}})
    assert admit({"remote": "box"}).params["workers"] is None


def test_config_defaults_in_their_cli_form_pass_and_are_stored_raw(server, monkeypatch):
    serve = {"lang": "en", "a_lang": "orig,-es", "latest_episodes": "3", "output_dir": "/elsewhere", "profile": "my p"}
    monkeypatch.setattr(config, "serve", serve)
    monkeypatch.setattr(config, "services", {"EXAMPLE": {"dl": {"quality": "1080p", "no_subs": "yes"}}})
    params = admit({}).params
    assert {k: params[k] for k in serve} == serve
    assert (params["quality"], params["no_subs"]) == ("1080p", "yes")


def test_a_relayed_retry_resubmits_only_what_the_client_sent(server, monkeypatch):
    async def relay(data, policy):
        return "box", {"tag": "EXAMPLE"}, {**data, "service": "EXAMPLE"}

    monkeypatch.setattr(relay_pool, "relay_target", relay)
    monkeypatch.setattr(config, "serve", {"lang": "en", "workers": 8})
    spec = admit({"remote": "box", "quality": [1080]})
    assert spec.params["client_keys"] == ["quality", "remote"]
    monkeypatch.setattr(config, "serve", {"lang": "en", "workers": 2})
    again = admit(job_admission.resubmission(spec.service, spec.title_id, spec.params))
    assert again.params["workers"] == 2


def test_a_retry_refused_by_admission_queues_no_job(server, monkeypatch):
    from datetime import datetime

    from downstream.downloader.core.api import download_manager as dm

    spec = admit({"output_dir": "shows"})
    job = SimpleNamespace(
        service=spec.service, title_id=spec.title_id, parameters=spec.params, status=dm.JobStatus.FAILED
    )
    created = []

    async def start_workers():
        return None

    manager = SimpleNamespace(
        get_job=lambda job_id: job,
        start_workers=start_workers,
        create_job=lambda *a, **k: (
            created.append(k) or SimpleNamespace(job_id="j", status=dm.JobStatus.QUEUED, created_time=datetime.now())
        ),
    )
    monkeypatch.setattr(dm, "get_download_manager", lambda: manager)
    monkeypatch.setattr(auth_policy, "owns_job", lambda job, policy: True)
    monkeypatch.setattr(config.directories, "downloads", server / "moved")
    with pytest.raises(APIError) as ei:
        asyncio.run(EmbeddedEngine().jobs.retry("j0"))
    assert ei.value.error_code is APIErrorCode.INVALID_PARAMETERS
    assert created == []


def test_http_retry_routes_through_injected_app_engine():
    from aiohttp.test_utils import TestClient, TestServer

    from downstream.downloader.core.engine.fake import FakeEngine
    from downstream.server import create_app

    async def noop(*_args):
        return None

    async def exercise():
        app = create_app(
            ui_routes=(),
            v1_routes=(),
            ui_middlewares=(),
            v1_middlewares=(),
            ui_security_headers=noop,
            serve_cfg={},
            no_key=True,
            enable_docs=False,
            engine=FakeEngine(services=[{"tag": "INJECTED", "name": "Injected"}]),
        )
        async with TestClient(TestServer(app)) as client:
            started = await client.post("/api/download", json={"service": "INJECTED", "title_id": "film"})
            assert started.status == 202
            job_id = (await started.json())["job_id"]

            active_retry = await client.post(f"/api/download/jobs/{job_id}/retry", json={})
            assert active_retry.status == 409
            assert (await active_retry.json())["error_code"] == APIErrorCode.CONFLICT.value

            cancelled = await client.delete(f"/api/download/jobs/{job_id}")
            assert cancelled.status == 200
            detail = await client.get(f"/api/download/jobs/{job_id}")
            assert detail.status == 200
            assert (await detail.json())["status"] == "cancelled"

            retried = await client.post(f"/api/download/jobs/{job_id}/retry", json={})
            assert retried.status == 202
            retried_body = await retried.json()
            assert retried_body["job_id"] != job_id
            assert retried_body["status"] == "queued"

            retried_detail = await client.get(f"/api/download/jobs/{retried_body['job_id']}")
            assert retried_detail.status == 200
            assert (await retried_detail.json())["title_id"] == "film"

            missing = await client.post("/api/download/jobs/missing/retry", json={})
            assert missing.status == 404
            assert (await missing.json())["error_code"] == APIErrorCode.JOB_NOT_FOUND.value

    asyncio.run(exercise())


def test_fake_engine_retry_enforces_and_assigns_caller_ownership():
    from aiohttp.test_utils import TestClient, TestServer

    from downstream.downloader.core.engine.fake import FakeEngine
    from downstream.server import create_app

    async def noop(*_args):
        return None

    async def exercise():
        fake = FakeEngine(
            services=[{"tag": "INJECTED", "name": "Injected"}],
            jobs={
                "ownerless-1": {
                    "job_id": "ownerless-1",
                    "service": "INJECTED",
                    "title_id": "legacy-film",
                    "status": "failed",
                    "parameters": {},
                }
            },
        )
        app = create_app(
            ui_routes=(),
            v1_routes=(),
            ui_middlewares=(),
            v1_middlewares=(),
            ui_security_headers=noop,
            serve_cfg={"users": {"owner-a": {"server_cdm": True}, "owner-b": {"server_cdm": True}}},
            no_key=False,
            enable_docs=False,
            engine=fake,
        )
        headers_a = {"X-Secret-Key": "owner-a"}
        headers_b = {"X-Secret-Key": "owner-b"}
        async with TestClient(TestServer(app)) as client:
            started = await client.post(
                "/api/download",
                json={"service": "INJECTED", "title_id": "film"},
                headers=headers_a,
            )
            assert started.status == 202
            job_id = (await started.json())["job_id"]
            assert fake._jobs.jobs[job_id]["owner_key"] == "owner-a"

            list_a = await client.get("/api/download/jobs", headers=headers_a)
            assert list_a.status == 200
            assert all("owner_key" not in entry for entry in (await list_a.json())["jobs"])
            detail_a = await client.get(f"/api/download/jobs/{job_id}", headers=headers_a)
            assert detail_a.status == 200
            assert "owner_key" not in (await detail_a.json())

            list_b = await client.get("/api/download/jobs", headers=headers_b)
            assert list_b.status == 200
            assert [entry["job_id"] for entry in (await list_b.json())["jobs"]] == ["ownerless-1"]
            assert (await client.get(f"/api/download/jobs/{job_id}", headers=headers_b)).status == 404
            assert (await client.delete(f"/api/download/jobs/{job_id}", headers=headers_b)).status == 404

            from downstream.downloader.core.api.errors import EngineError
            from downstream.downloader.core.api.key_policy import KeyPolicy

            with pytest.raises(EngineError) as unowned_input:
                await fake.jobs.submit_input(job_id, "yes", policy=KeyPolicy.of("owner-b"))
            assert unowned_input.value.code is APIErrorCode.JOB_NOT_FOUND

            cancelled = await client.delete(f"/api/download/jobs/{job_id}", headers=headers_a)
            assert cancelled.status == 200

            wrong_owner = await client.post(f"/api/download/jobs/{job_id}/retry", json={}, headers=headers_b)
            assert wrong_owner.status == 404
            assert (await wrong_owner.json())["error_code"] == APIErrorCode.JOB_NOT_FOUND.value

            right_owner = await client.post(f"/api/download/jobs/{job_id}/retry", json={}, headers=headers_a)
            assert right_owner.status == 202
            retried_id = (await right_owner.json())["job_id"]
            assert fake._jobs.jobs[retried_id]["owner_key"] == "owner-a"

            claimed = await client.post("/api/download/jobs/ownerless-1/retry", json={}, headers=headers_a)
            assert claimed.status == 202
            claimed_id = (await claimed.json())["job_id"]
            assert fake._jobs.jobs[claimed_id]["owner_key"] == "owner-a"

            other_retry = await client.post(f"/api/download/jobs/{claimed_id}/retry", json={}, headers=headers_b)
            assert other_retry.status == 404
            assert (await other_retry.json())["error_code"] == APIErrorCode.JOB_NOT_FOUND.value

    asyncio.run(exercise())


def test_embedded_engine_jobs_retry_enforces_status_ownership_and_current_defaults(server, monkeypatch):
    from datetime import datetime

    from downstream.downloader.core.api import download_manager as dm
    from downstream.downloader.core.api.key_policy import KeyPolicy
    from downstream.downloader.core.engine.embedded import EmbeddedEngine

    spec = admit({"lang": ["en"]})
    created = []
    job = SimpleNamespace(
        service=spec.service,
        title_id=spec.title_id,
        parameters=spec.params,
        status=dm.JobStatus.FAILED,
        owner_key="owner-a",
    )

    async def start_workers():
        return None

    manager = SimpleNamespace(
        get_job=lambda job_id: job if job_id == "j1" else None,
        start_workers=start_workers,
        create_job=lambda svc, title_id, owner_key=None, **params: (
            created.append((svc, title_id, owner_key, params))
            or SimpleNamespace(job_id="j2", status=dm.JobStatus.QUEUED, created_time=datetime.now())
        ),
    )
    monkeypatch.setattr(dm, "get_download_manager", lambda: manager)
    monkeypatch.setattr(config, "serve", {"workers": 7})

    engine = EmbeddedEngine()
    serve_users = {"users": {"owner-a": {"server_cdm": True}, "owner-b": {"server_cdm": True}}}
    owner_policy = KeyPolicy.of("owner-a", serve=serve_users)
    other_policy = KeyPolicy.of("owner-b", serve=serve_users)

    started = asyncio.run(engine.jobs.retry("j1", policy=owner_policy))
    assert (started.job_id, started.status) == ("j2", "queued")
    assert len(created) == 1
    assert created[0][2] == "owner-a"
    assert created[0][3]["workers"] == 7
    assert created[0][3]["lang"] == ["en"]

    with pytest.raises(APIError) as unowned:
        asyncio.run(engine.jobs.retry("j1", policy=other_policy))
    assert unowned.value.error_code is APIErrorCode.JOB_NOT_FOUND

    job.status = dm.JobStatus.QUEUED
    with pytest.raises(APIError) as non_terminal:
        asyncio.run(engine.jobs.retry("j1", policy=owner_policy))
    assert non_terminal.value.error_code is APIErrorCode.CONFLICT


def test_fake_jobs_start_and_retry_skip_preexisting_fake_job_ids():
    from downstream.downloader.core.engine import FakeEngine

    existing = {
        "job_id": "fake-job-1",
        "service": "INJECTED",
        "title_id": "film",
        "status": "failed",
        "parameters": {"profile": "keep-me"},
    }
    fake = FakeEngine(services=[{"tag": "INJECTED", "name": "Injected"}], jobs={"fake-job-1": dict(existing)})

    retried = asyncio.run(fake.jobs.retry("fake-job-1"))
    assert retried.job_id == "fake-job-2"
    assert fake._jobs.jobs["fake-job-1"] == existing
    assert fake._jobs.jobs["fake-job-2"]["parameters"] == {"profile": "keep-me"}

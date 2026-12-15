"""Only keys that opt in may have the server run the CDM licensing."""

from datetime import datetime
from types import SimpleNamespace

import pytest

from downstream.downloader.core.api import auth_policy, job_admission
from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.config import config
from downstream.downloader.core.engine import EmbeddedEngine
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.downloader.core.services import Services

pytestmark = pytest.mark.unit

USERS = {
    "tier1key": {"username": "tier1"},
    "tier3key": {"username": "tier3", "server_cdm": True},
    "tier2key": {"username": "tier2", "server_cdm": ["example1"]},
}

ENTITLEMENTS = [
    ("tier3key", True),
    ("tier1key", False),
    ("adminsecret", True),  # no users entry, e.g. api_secret
    (None, True),
]


@pytest.fixture
def serve_users(monkeypatch):
    monkeypatch.setattr(config, "serve", {"users": USERS}, raising=False)


def policy_for(key):
    return KeyPolicy.of(key)


def test_download_gate_uses_job_service(serve_users):
    job_admission.enforce_download_gates({"service": "EXAMPLE1"}, policy_for("tier2key"))
    with pytest.raises(APIError):
        job_admission.enforce_download_gates({"service": "EXAMPLE2"}, policy_for("tier2key"))


@pytest.mark.parametrize(("service", "allowed"), [("EXAMPLE1", True), ("EXAMPLE2", False)])
async def test_retry_gate_uses_job_service(serve_users, monkeypatch, service, allowed):
    # The job keeps its tag outside `parameters`, so the retry gate must add it back.
    from downstream.downloader.core.api import download_manager as dm

    job = SimpleNamespace(service=service, title_id="t1", parameters={}, status=dm.JobStatus.FAILED)
    new_job = SimpleNamespace(job_id="new", status=dm.JobStatus.QUEUED, created_time=datetime.now())

    async def start_workers():
        return None

    manager = SimpleNamespace(
        get_job=lambda job_id: job,
        start_workers=start_workers,
        create_job=lambda *args, **kwargs: new_job,
    )
    monkeypatch.setattr(dm, "get_download_manager", lambda: manager)
    monkeypatch.setattr(auth_policy, "owns_job", lambda job, policy: True)
    monkeypatch.setattr(auth_policy, "validate_service", lambda tag, policy=None: tag)
    monkeypatch.setattr(Services, "load", lambda tag: SimpleNamespace())

    if allowed:
        started = await EmbeddedEngine().jobs.retry("job1", policy=policy_for("tier2key"))
        assert started.job_id == "new"
    else:
        with pytest.raises(APIError) as ei:
            await EmbeddedEngine().jobs.retry("job1", policy=policy_for("tier2key"))
        assert ei.value.error_code == APIErrorCode.FORBIDDEN


@pytest.mark.parametrize(("key", "allowed"), ENTITLEMENTS)
def test_download_gate_follows_entitlement(serve_users, key, allowed):
    # A download job licenses with the server CDM, so submission obeys the same gate.
    if allowed:
        job_admission.enforce_download_gates({}, policy_for(key))
    else:
        with pytest.raises(APIError) as ei:
            job_admission.enforce_download_gates({}, policy_for(key))
        assert ei.value.error_code == APIErrorCode.FORBIDDEN

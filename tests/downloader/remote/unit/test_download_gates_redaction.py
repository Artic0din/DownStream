"""Unit tests for the /api/download security gates (per-request CDM + credential overrides)
and the secret redaction applied to job parameters and error/stderr fields."""

from __future__ import annotations

from datetime import datetime

import pytest

from tests.downloader.admission import refusal
from downstream.downloader.core.api import auth_policy
from downstream.downloader.core.api.download_manager import (
    DownloadJob,
    JobStatus,
    _redact_text,
    redact_parameters,
    secret_values,
)
from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.config import config
from downstream.downloader.core.engine import EmbeddedEngine
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.downloader.core.services import Services

pytestmark = pytest.mark.unit


def test_redact_parameters_masks_secrets_and_proxy_userinfo():
    params = {
        "service": "EXAMPLE",
        "credential": "user:hunter2",
        "password": "pw",
        "token": "tok",
        "api_key": "ak",
        "proxy": "http://bob:secret@proxy.example:8080",
        "quality": "1080p",
    }
    red = redact_parameters(params)
    assert red["credential"] == "***"
    assert red["password"] == "***"
    assert red["token"] == "***"
    assert red["api_key"] == "***"
    assert red["proxy"] == "http://***@proxy.example:8080"
    assert red["quality"] == "1080p"  # non-secret left intact
    assert params["credential"] == "user:hunter2"  # original dict not mutated


def test_secret_values_includes_password_half_and_dict_values():
    secrets = secret_values({"credential": "user:hunter2", "credentials": {"d": "alice:wonder"}})
    assert "user:hunter2" in secrets  # full credential
    assert "hunter2" in secrets  # password half of user:pass
    assert "alice:wonder" in secrets  # value from the credentials map


def test_redact_text_scrubs_credential_and_proxy_from_free_text():
    params = {"credential": "user:hunter2", "proxy": "http://bob:secret@p:1"}
    out = _redact_text("auth failed for user:hunter2 via http://bob:secret@p:1", params)
    assert "hunter2" not in out
    assert "bob:secret@" not in out
    assert "***" in out


def test_to_dict_full_details_redacts_error_fields_and_parameters():
    job = DownloadJob(
        job_id="j1",
        status=JobStatus.FAILED,
        created_time=datetime(2026, 1, 1),
        service="EXAMPLE",
        title_id="t",
        parameters={"credential": "user:hunter2"},
    )
    job.error_message = "login failed for user:hunter2"
    job.worker_stderr = "Traceback ... user:hunter2 ..."
    d = job.to_dict(include_full_details=True)
    assert "hunter2" not in d["error_message"]
    assert "hunter2" not in d["worker_stderr"]
    assert d["parameters"]["credential"] == "***"


class _PastGate(Exception):
    """Raised by the stubbed download manager to prove a request got past the gate."""


@pytest.fixture
def stub_handler(monkeypatch):
    """Make the service valid and make the first call after the gate (get_download_manager) explode, so a
    forbidden request raises FORBIDDEN and an allowed request reaches the download manager."""
    from downstream.downloader.core.api import download_manager

    monkeypatch.setattr(auth_policy, "validate_service", lambda tag, policy=None: tag)
    monkeypatch.setattr(Services, "load", lambda tag: object())

    reached: list[bool] = []

    def boom(*_args, **_kwargs):
        reached.append(True)
        raise _PastGate()

    monkeypatch.setattr(download_manager, "get_download_manager", boom)
    return monkeypatch, reached


async def test_cdm_override_forbidden_by_default(stub_handler):
    mp, reached = stub_handler
    mp.setattr(config, "serve", {})
    with pytest.raises(APIError) as ei:
        await EmbeddedEngine().jobs.start("EXAMPLE", "t", options={"cdm": "dev"})
    assert ei.value.error_code == APIErrorCode.FORBIDDEN
    assert not reached


async def test_cdm_override_allowlist_permits_only_named_device(stub_handler):
    mp, reached = stub_handler
    mp.setattr(config, "serve", {"cdm_overrides": ["good"]})
    with pytest.raises(APIError):
        await EmbeddedEngine().jobs.start("EXAMPLE", "t", options={"cdm": "good"})
    assert len(reached) == 1
    with pytest.raises(APIError) as ei:
        await EmbeddedEngine().jobs.start("EXAMPLE", "t", options={"cdm": "other"})
    assert ei.value.error_code == APIErrorCode.FORBIDDEN
    assert len(reached) == 1


async def test_credential_forbidden_by_default(stub_handler):
    mp, reached = stub_handler
    mp.setattr(config, "serve", {})
    with pytest.raises(APIError) as ei:
        await EmbeddedEngine().jobs.start("EXAMPLE", "t", options={"credential": "u:p"})
    assert ei.value.error_code == APIErrorCode.FORBIDDEN
    assert not reached


async def test_credential_allowed_when_enabled(stub_handler):
    mp, reached = stub_handler
    mp.setattr(config, "serve", {"allow_job_credentials": True})
    with pytest.raises(APIError):
        await EmbeddedEngine().jobs.start("EXAMPLE", "t", options={"credential": "u:p"})
    assert len(reached) == 1


def test_range_validation_rejects_unknown_and_lists_hdr10p():
    err = refusal({"range": ["HDR99"]})
    assert err and "hdr10p" in err.lower() and "HDR99" in err

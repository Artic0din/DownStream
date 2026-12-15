"""RnetSession.request logs "Retrying" only when a retry follows."""

from types import SimpleNamespace

import pytest

from downstream.downloader.core import session as session_module
from downstream.downloader.core.session import MaxRetriesError, RnetSession


@pytest.fixture
def rate_limited(monkeypatch):
    s = RnetSession()
    monkeypatch.setattr(s, "ensure_client", lambda: SimpleNamespace(request=lambda *a, **k: None))
    monkeypatch.setattr(s, "get_sleep_time", lambda *a: 0)
    monkeypatch.setattr(
        session_module,
        "RnetResponse",
        lambda raw: SimpleNamespace(status_code=429, reason="Too Many Requests", ok=False),
    )
    return s


@pytest.mark.parametrize(("max_retries", "attempts"), [(0, ""), (2, " after 3 attempts")])
def test_spent_budget_names_the_attempts_and_host_not_the_url(rate_limited, max_retries, attempts):
    with pytest.raises(MaxRetriesError) as raised:
        rate_limited.get("https://example.invalid/x?hmac=secret", max_retries=max_retries)

    assert str(raised.value) == f"GET example.invalid failed{attempts}: 429 Too Many Requests"


def test_debug_requests_log_redacts_sensitive_query_params(monkeypatch, caplog):
    import logging

    from downstream.downloader.core.config import config

    s = RnetSession()
    monkeypatch.setattr(config, "debug_requests", True)
    monkeypatch.setattr(s, "ensure_client", lambda: SimpleNamespace(request=lambda *a, **k: None))
    monkeypatch.setattr(
        session_module,
        "RnetResponse",
        lambda raw: SimpleNamespace(
            status_code=200,
            reason="OK",
            ok=True,
            headers={"content-length": "5"},
            content_length=5,
            content=b"hello",
            version="HTTP/2",
        ),
    )
    monkeypatch.setattr(s, "absorb_cookies", lambda r: r)
    with caplog.at_level(logging.DEBUG, logger="RnetSession"):
        s.get(
            "https://api.example/v1/items?token=supersecret&api_key=k999&hmac=hm1&Signature=sg2"
            "&sig=s3&key=k4&jwt=j5&session=ss6&X-Amz-Signature=amz7&access_key=ak8&session_id=sid9"
            "&hdnts=exp=1~acl=/*~hmac=akamaisekret&next=https%3A%2F%2Fx.test%2Fcb%3Ftoken%3Dnestedsec%26ok%3D1&page=2",
            max_retries=0,
            record_request=False,
        )

    for leaked in (
        "supersecret",
        "k999",
        "hm1",
        "sg2",
        "s3",
        "k4",
        "j5",
        "ss6",
        "amz7",
        "ak8",
        "sid9",
        "akamaisekret",
        "nestedsec",
    ):
        assert leaked not in caplog.text
    assert "token=***" in caplog.text
    assert "hmac=***" in caplog.text
    assert "X-Amz-Signature=***" in caplog.text
    assert "page=2" in caplog.text

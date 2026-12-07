from __future__ import annotations

from collections import deque
from datetime import UTC, datetime
from typing import Any
from unittest.mock import Mock

import pytest
import requests

import downstream.services.TEN.pairing as pairing_module
from service_helpers import StubHTTPAdapter
from downstream.services._common.provider_http import ProviderTransportError
from downstream.services.TEN import TEN
from downstream.services.TEN.pairing import DevicePairing

GENERATE_URL = "https://10.com.au/api/device/code"
STATUS_URL = "https://10.com.au/api/device/status"


class FakeResponse:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> object:
        return self._payload


class FakeSession:
    def __init__(self, responses: list[FakeResponse | Exception]) -> None:
        self.responses = deque(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append((url, kwargs))
        response = self.responses.popleft()
        if isinstance(response, Exception):
            raise response
        return response


def test_pairing_starts_with_the_android_tv_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    session = FakeSession([FakeResponse({"code": "abc12", "expiry": 2_000})])
    monkeypatch.setattr(pairing_module.time, "time", lambda: 1_000)
    monkeypatch.setattr(pairing_module, "auth_header", lambda: "signed-at-request-time")
    pairing = DevicePairing(
        session,  # type: ignore[arg-type]
        generate_url=GENERATE_URL,
        status_url=STATUS_URL,
        device_identifier="device-id",
        app_version="7.7.3",
    )

    service = object.__new__(TEN)
    service.config = {
        "pairing": {"app_version": "test"},
        "endpoints": {"pair": GENERATE_URL, "pair_status": STATUS_URL},
    }
    service.session = StubHTTPAdapter().session()
    monkeypatch.setitem(TEN._pair_interactively.__globals__, "DevicePairing", lambda *args, **kwargs: pairing)
    notice = Mock()
    service.wait_for_approval = notice
    service._pair_interactively()
    prompt = notice.call_args
    assert prompt.kwargs.get("url") == "https://10.com.au/activate"
    assert prompt.kwargs.get("code") == "abc12"
    assert prompt.kwargs.get("expires_at") == datetime.fromtimestamp(2000, UTC)
    assert "device-id" not in prompt.args[0]

    assert pairing.code == "abc12"
    assert pairing.expires_in == 1_000
    assert pairing.interval == 5
    assert pairing.approval_url == "https://10.com.au/activate"
    assert session.calls == [
        (
            GENERATE_URL,
            {
                "headers": {"X-Network-Ten-Auth": "signed-at-request-time"},
                "json": {
                    "deviceIdentifier": "device-id",
                    "machine": "tv",
                    "system": "Android",
                    "systemVersion": "12",
                    "platform": "android",
                    "appVersion": "7.7.3",
                    "ipAddress": "string",
                },
                "timeout": 10,
            },
        )
    ]


def test_pairing_poll_waits_until_ten_returns_an_account(monkeypatch: pytest.MonkeyPatch) -> None:
    approved = {
        "memberId": "member-1",
        "jwt": {
            "accessToken": "access-value",
            "refreshToken": "refresh-value",
            "expiresIn": 3_600.0,
        },
    }
    session = FakeSession(
        [
            FakeResponse({"code": "abc12", "expiry": 2_000}),
            FakeResponse({"success": False, "errorMessage": "Not approved"}),
            FakeResponse(approved),
        ]
    )
    monkeypatch.setattr(pairing_module.time, "time", lambda: 1_000)
    monkeypatch.setattr(pairing_module, "auth_header", lambda: "signed-at-request-time")
    pairing = DevicePairing(
        session,  # type: ignore[arg-type]
        generate_url=GENERATE_URL,
        status_url=STATUS_URL,
        device_identifier="device-id",
        app_version="7.7.3",
    )
    pairing.start()

    assert pairing.poll() is None
    tokens = pairing.poll()
    assert tokens == approved["jwt"]
    assert tokens["expiresIn"] == 3_600
    assert isinstance(tokens["expiresIn"], int)
    assert session.calls[1:] == [
        (
            STATUS_URL,
            {
                "headers": {"X-Network-Ten-Auth": "signed-at-request-time"},
                "json": {
                    "code": "abc12",
                    "deviceIdentifier": "device-id",
                    "expiry": 2_000,
                },
                "timeout": 10,
            },
        ),
        (
            STATUS_URL,
            {
                "headers": {"X-Network-Ten-Auth": "signed-at-request-time"},
                "json": {
                    "code": "abc12",
                    "deviceIdentifier": "device-id",
                    "expiry": 2_000,
                },
                "timeout": 10,
            },
        ),
    ]


def test_pairing_rejects_an_approved_response_without_renewable_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = FakeSession(
        [
            FakeResponse({"code": "abc12", "expiry": 2_000}),
            FakeResponse({"memberId": "member-1", "jwt": {"accessToken": "access-value"}}),
        ]
    )
    monkeypatch.setattr(pairing_module.time, "time", lambda: 1_000)
    pairing = DevicePairing(
        session,  # type: ignore[arg-type]
        generate_url=GENERATE_URL,
        status_url=STATUS_URL,
        device_identifier="device-id",
        app_version="7.7.3",
    )
    pairing.start()

    with pytest.raises(ValueError, match="renewable session"):
        pairing.poll()


def make_pairing(session: FakeSession, **overrides: str) -> DevicePairing:
    return DevicePairing(
        session,  # type: ignore[arg-type]
        generate_url=overrides.get("generate_url", GENERATE_URL),
        status_url=overrides.get("status_url", STATUS_URL),
        device_identifier="device-id",
        app_version="7.7.3",
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"generate_url": "https://example.invalid/api/device/code"},
        {"generate_url": "http://10.com.au/api/device/code"},
        {"status_url": "https://example.invalid/api/device/status"},
        {"status_url": "http://10.com.au/api/device/status"},
    ],
)
def test_pairing_rejects_a_non_https_or_foreign_endpoint(overrides: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="pairing.* URL is invalid") as error:
        make_pairing(FakeSession([]), **overrides)

    assert next(iter(overrides.values())) not in str(error.value)


@pytest.mark.parametrize("status_code", [408, 425, 429, 500, 503])
def test_pairing_poll_keeps_waiting_on_a_transient_status(monkeypatch: pytest.MonkeyPatch, status_code: int) -> None:
    session = FakeSession([FakeResponse({"code": "abc12", "expiry": 2_000}), FakeResponse({}, status_code)])
    monkeypatch.setattr(pairing_module.time, "time", lambda: 1_000)
    pairing = make_pairing(session)
    pairing.start()

    assert pairing.poll() is None


@pytest.mark.parametrize("error", [requests.Timeout("slow"), requests.ConnectionError("dropped")])
def test_pairing_poll_keeps_waiting_when_the_connection_fails(
    monkeypatch: pytest.MonkeyPatch, error: requests.RequestException
) -> None:
    session = FakeSession([FakeResponse({"code": "abc12", "expiry": 2_000}), error])
    monkeypatch.setattr(pairing_module.time, "time", lambda: 1_000)
    pairing = make_pairing(session)
    pairing.start()

    assert pairing.poll() is None


@pytest.mark.parametrize("expiry", [1_000, 999])
def test_pairing_rejects_a_code_that_has_already_expired(monkeypatch: pytest.MonkeyPatch, expiry: int) -> None:
    session = FakeSession([FakeResponse({"code": "abc12", "expiry": expiry})])
    monkeypatch.setattr(pairing_module.time, "time", lambda: 1_000)
    pairing = make_pairing(session)

    with pytest.raises(ValueError, match="expired pairing code"):
        pairing.start()


@pytest.mark.parametrize(
    "error_type", [requests.exceptions.SSLError, requests.exceptions.ProxyError], ids=["tls", "proxy"]
)
def test_pairing_poll_fails_at_once_on_tls_and_proxy_errors(
    monkeypatch: pytest.MonkeyPatch, error_type: type[requests.RequestException]
) -> None:
    secret_url = "https://10.com.au/api/device/status?code=private-marker"
    session = FakeSession([FakeResponse({"code": "abc12", "expiry": 2_000}), error_type(f"failed for {secret_url}")])
    monkeypatch.setattr(pairing_module.time, "time", lambda: 1_000)
    pairing = make_pairing(session)
    pairing.start()

    with pytest.raises(ProviderTransportError, match="TEN pairing request failed") as raised:
        pairing.poll()

    assert "private-marker" not in str(raised.value)
    assert "10.com.au" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_pairing_rejects_unrepresentable_expiry() -> None:
    pairing = make_pairing(FakeSession([FakeResponse({"code": "abc12", "expiry": 10**30})]))
    with pytest.raises(ValueError, match="TEN returned invalid pairing expiry"):
        pairing.start()

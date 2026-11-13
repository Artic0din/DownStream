from __future__ import annotations

from collections import deque
from typing import Any

import pytest

import TEN.pairing as pairing_module
from TEN.pairing import DevicePairing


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

    pairing.start()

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

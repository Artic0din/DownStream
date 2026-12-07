from __future__ import annotations

from typing import Any

import pytest
import requests

from downstream.services.AMZN.pairing import DevicePairing
from downstream.services._common.provider_http import ProviderTransportError


class FakeResponse:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> object:
        return self._payload


class FakeSession:
    def __init__(self, *responses: FakeResponse | BaseException) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"url": url, **kwargs})
        outcome = self.responses.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


DEVICE = {
    "domain": "Device",
    "app_name": "AIV",
    "app_version": "3.19.5",
    "device_model": "Android TV",
    "os_version": "9",
    "device_serial": "device-serial",
    "device_type": "android-tv-type",
    "device_name": "DownStream test",
    "user_agent": "Android TV",
}


def test_start_requests_a_short_lived_tv_code() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "public_code": "ABCDE",
                "private_code": "private-code",
                "expires_in": 600,
                "polling_interval_in_seconds": 3,
            }
        )
    )
    pairing = DevicePairing(session, device=DEVICE)

    pairing.start()

    assert pairing.code == "ABCDE"
    assert pairing.approval_url == "https://www.amazon.com/code"
    assert pairing.expires_in == 600
    assert pairing.interval == 3
    assert session.calls[0]["url"] == "https://api.amazon.com/auth/create/codepair"
    assert session.calls[0]["headers"]["User-Agent"] == "Android TV"
    assert session.calls[0]["json"] == {
        "code_data": DEVICE,
        "code_properties": {"code_duration": "600", "code_length": "5"},
    }


def test_start_accepts_whole_numbers_sent_as_strings() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "public_code": "ABCDE",
                "private_code": "private-code",
                "expires_in": "600",
                "polling_interval_in_seconds": "3",
            }
        )
    )
    pairing = DevicePairing(session, device=DEVICE)

    pairing.start()

    assert (pairing.expires_in, pairing.interval) == (600, 3)


def test_poll_waits_while_the_code_is_unapproved() -> None:
    session = FakeSession(FakeResponse({"response": {"error": {"code": "Unauthorized"}}}, 400))
    pairing = DevicePairing(session, device=DEVICE)
    pairing.code = "ABCDE"
    pairing.private_code = "private-code"

    assert pairing.poll() is None


def test_poll_returns_bearer_and_website_cookies() -> None:
    success = {
        "tokens": {
            "bearer": {"access_token": "access", "refresh_token": "refresh", "expires_in": 3600},
            "website_cookies": [
                {
                    "Name": "at-main",
                    "Value": "cookie-value",
                    "Domain": ".amazon.com",
                    "Path": "/",
                    "Secure": "true",
                    "HttpOnly": "true",
                    "Expires": "13 Nov 2027 08:15:41 GMT",
                }
            ],
        },
        "extensions": {
            "device_info": {
                "device_name": "DownStream test",
                "device_serial_number": "device-serial",
                "device_type": "android-tv-type",
            }
        },
    }
    session = FakeSession(FakeResponse({"response": {"success": success}}))
    pairing = DevicePairing(session, device=DEVICE)
    pairing.code = "ABCDE"
    pairing.private_code = "private-code"

    assert pairing.poll() == success
    request = session.calls[0]["json"]
    assert request["auth_data"] == {
        "code_pair": {"public_code": "ABCDE", "private_code": "private-code"},
        "use_global_authentication": "true",
    }
    assert request["requested_token_type"] == ["bearer", "website_cookies"]
    assert request["cookies"] == {"domain": ".amazon.com", "website_cookies": []}
    assert session.calls[0]["headers"]["User-Agent"] == "Android TV"


def test_poll_retries_a_transient_provider_failure() -> None:
    session = FakeSession(FakeResponse({}, 503))
    pairing = DevicePairing(session, device=DEVICE)
    pairing.code = "ABCDE"
    pairing.private_code = "private-code"

    assert pairing.poll() is None


def test_poll_rejects_a_fatal_provider_error() -> None:
    session = FakeSession(FakeResponse({"response": {"error": {"code": "DuplicateDeviceName"}}}, 400))
    pairing = DevicePairing(session, device=DEVICE)
    pairing.code = "ABCDE"
    pairing.private_code = "private-code"

    with pytest.raises(ValueError, match="DuplicateDeviceName"):
        pairing.poll()


@pytest.mark.parametrize(
    ("error", "marker"),
    [
        (
            requests.exceptions.SSLError("cert verify failed for https://api.amazon.com/auth/register?code=secret"),
            "SSLError",
        ),
        (
            requests.exceptions.ProxyError("proxy refused https://api.amazon.com/auth/register?code=secret"),
            "ProxyError",
        ),
    ],
    ids=["ssl", "proxy"],
)
def test_poll_fails_fast_on_permanent_transport_errors_without_leaking_url(
    error: requests.RequestException, marker: str
) -> None:
    session = FakeSession(error)
    pairing = DevicePairing(session, device=DEVICE)
    pairing.code = "ABCDE"
    pairing.private_code = "private-code"

    with pytest.raises(ProviderTransportError, match=marker) as raised:
        pairing.poll()

    assert "api.amazon.com" not in str(raised.value)
    assert "secret" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None

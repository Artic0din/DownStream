from __future__ import annotations

from collections import deque

import pytest
import requests

from downstream.services.BINGE.pairing import DevicePairing
from downstream.services._common.provider_http import ProviderTransportError


START_URL = "https://second-screen.ar.indazn.com/v2/subscribe/qr"
STATUS_URL = "https://second-screen.ar.indazn.com/v1/subscribed/"
APPROVAL_URL = "https://binge.com.au/signin/device/{}"


class FakeResponse:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> object:
        return self._payload


class FakeSession:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = deque(responses)
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self.responses.popleft()

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("GET", url, kwargs))
        return self.responses.popleft()


def pairing(session: FakeSession, *, approval_url: str = APPROVAL_URL) -> DevicePairing:
    return DevicePairing(
        session,
        start_url=START_URL,
        status_url=STATUS_URL,
        approval_url=approval_url,
        device_id="device-id",
    )


def test_device_pairing_starts_and_polls_until_approved() -> None:
    session = FakeSession(
        FakeResponse({"secondScreenId": "session-id"}, status_code=201),
        FakeResponse({}, status_code=204),
        FakeResponse({"token": "approved-playback-token"}),
    )
    device_pairing = pairing(session)

    device_pairing.start()

    assert device_pairing.code == "session-id"
    assert device_pairing.approval_url == "https://binge.com.au/signin/device/session-id"
    assert device_pairing.expires_in == 600
    assert device_pairing.interval == 5
    assert device_pairing.poll() is None
    assert device_pairing.poll() == "approved-playback-token"
    assert session.calls == [
        (
            "POST",
            START_URL,
            {
                "json": {
                    "brand": "binge",
                    "signIn": True,
                    "country": "AU",
                    "language": "en",
                    "deviceId": "device-id",
                    "oemTrackingDetails": {
                        "platform": "androidtv",
                        "manufacturer": "NVIDIA",
                        "partnerID": "NVIDIA",
                        "isSignUpDisabled": True,
                        "productGroup": "BINGE",
                        "content": "BINGE",
                        "isFreemium": False,
                        "sourceRef": "landing-page",
                        "store": "GOOGLE_TV",
                    },
                },
                "timeout": 10,
            },
        ),
        ("GET", f"{STATUS_URL}session-id", {"timeout": 10}),
        ("GET", f"{STATUS_URL}session-id", {"timeout": 10}),
    ]


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"Token": "capitalized-token"}, "capitalized-token"),
        ({"AuthToken": {"Token": "nested-token"}}, "nested-token"),
    ],
)
def test_device_pairing_accepts_supported_playback_token_shapes(
    payload: object,
    expected: str,
) -> None:
    session = FakeSession(FakeResponse({"secondScreenId": "session-id"}), FakeResponse(payload))
    device_pairing = pairing(session)
    device_pairing.start()

    assert device_pairing.poll() == expected


def test_device_pairing_rejects_an_untrusted_approval_url() -> None:
    with pytest.raises(ValueError, match="invalid approval URL"):
        pairing(FakeSession(), approval_url="https://attacker.example/device/{}")


def test_device_pairing_reports_a_denied_code() -> None:
    session = FakeSession(
        FakeResponse({"secondScreenId": "session-id"}),
        FakeResponse({"error": "access_denied"}, status_code=403),
    )
    device_pairing = pairing(session)
    device_pairing.start()

    with pytest.raises(ValueError, match="denied or expired"):
        device_pairing.poll()


@pytest.mark.parametrize("error", [requests.Timeout(), requests.ConnectionError()])
def test_device_pairing_retries_transient_polling_failures(
    monkeypatch: pytest.MonkeyPatch,
    error: requests.RequestException,
) -> None:
    session = FakeSession(FakeResponse({"secondScreenId": "session-id"}))
    device_pairing = pairing(session)
    device_pairing.start()

    def fail(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(session, "get", fail)

    assert device_pairing.poll() is None


def test_device_pairing_sanitizes_fatal_polling_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    session = FakeSession(FakeResponse({"secondScreenId": "session-id"}))
    device_pairing = pairing(session)
    device_pairing.start()

    def fail(*_args: object, **_kwargs: object) -> None:
        raise requests.exceptions.SSLError("https://second-screen.ar.indazn.com/v1/subscribed/session-id")

    monkeypatch.setattr(session, "get", fail)

    with pytest.raises(ProviderTransportError, match="Binge device pairing polling failed") as caught:
        device_pairing.poll()

    assert caught.value.__cause__ is None
    assert "session-id" not in str(caught.value)


def test_device_pairing_rejects_a_missing_playback_token() -> None:
    session = FakeSession(
        FakeResponse({"secondScreenId": "session-id"}),
        FakeResponse({"Result": "approved"}),
    )
    device_pairing = pairing(session)
    device_pairing.start()

    with pytest.raises(ValueError, match="invalid paired playback token"):
        device_pairing.poll()


@pytest.mark.parametrize("bad_id", ["../admin", "id?extra=1", "id#frag", "a/b", "id@evil.example"])
def test_device_pairing_rejects_unsafe_second_screen_id(bad_id: str) -> None:
    session = FakeSession(FakeResponse({"secondScreenId": bad_id}, status_code=201))
    device_pairing = pairing(session)

    with pytest.raises(ValueError, match="pairing session"):
        device_pairing.start()

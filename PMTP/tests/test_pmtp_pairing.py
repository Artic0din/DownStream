from __future__ import annotations

from http.cookiejar import CookieJar
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from unshackle.core.session import RnetCookieAdapter

from PMTP import PMTP
from PMTP.pairing import DevicePairing


class FakeResponse:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> object:
        return self._payload


class FakeSession:
    def __init__(self, *responses: FakeResponse | requests.RequestException) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.cookies = requests.cookies.RequestsCookieJar()

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append((url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, requests.RequestException):
            raise response
        return response


def pairing(session: FakeSession) -> DevicePairing:
    return DevicePairing(
        session,
        base_url="https://www.intl.paramountplus.com",
        approval_url="https://www.paramountplus.com/activate/androidtv/",
        device_name="SHIELD Android TV",
        at_token=lambda: "signed-at-token",
        device_id="device-id",
    )


def test_authentication_metadata_requires_pairing_or_paramount_cookies() -> None:
    assert PMTP.AUTH_METHODS == ("cookies", "pairing")
    assert PMTP.ANONYMOUS_SEARCH is False


def test_start_requests_android_tv_pairing_code() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        )
    )

    device_pairing = pairing(session)
    device_pairing.start()

    assert device_pairing.code == "ABCDE"
    assert device_pairing.interval == 5
    assert device_pairing.expires_in == 1800
    url, kwargs = session.calls[0]
    assert url.endswith("/apps-api/v3.0/androidtv/ott/auth/code.json")
    assert kwargs["params"] == {
        "deviceId": "device-id",
        "partner": "androidtv",
        "deviceName": "SHIELD Android TV",
        "at": "signed-at-token",
    }


def test_poll_waits_until_paramount_approves_the_device() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        ),
        FakeResponse({"success": False, "message": "Pending"}),
    )
    device_pairing = pairing(session)
    device_pairing.start()

    assert device_pairing.poll() is None
    url, kwargs = session.calls[1]
    assert url.endswith("/apps-api/v3.0/androidtv/ott/devices/auth/status.json")
    assert kwargs["params"] == {
        "deviceId": "device-id",
        "partner": "androidtv",
        "deviceToken": "private-device-token",
        "activationCode": "ABCDE",
        "at": "signed-at-token",
    }


def test_poll_retries_a_transient_status_request_failure() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        ),
        requests.ConnectionError("temporary outage"),
    )
    device_pairing = pairing(session)
    device_pairing.start()

    assert device_pairing.poll() is None
    assert len(session.calls) == 2


def test_poll_surfaces_a_permanent_tls_failure() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        ),
        requests.exceptions.SSLError("certificate rejected at https://example.test/?at=private-marker"),
    )
    device_pairing = pairing(session)
    device_pairing.start()

    with pytest.raises(ValueError, match="request failed permanently") as exc_info:
        device_pairing.poll()
    assert "private-marker" not in str(exc_info.value)
    assert exc_info.value.__context__ is None


def test_poll_retries_a_truncated_status_response() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        ),
        requests.exceptions.ChunkedEncodingError("truncated response"),
    )
    device_pairing = pairing(session)
    device_pairing.start()

    assert device_pairing.poll() is None


def test_poll_returns_only_paramount_cookies_after_approval() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        ),
        FakeResponse({"success": True}),
    )
    session.cookies.set("CBS_COM", "paired-cookie", domain=".paramountplus.com", path="/")
    session.cookies.set("unrelated", "private", domain="example.com", path="/")
    device_pairing = pairing(session)
    device_pairing.start()

    paired = device_pairing.poll()

    assert paired is not None
    assert [cookie["name"] for cookie in paired.cookies] == ["CBS_COM"]
    assert paired.cookies[0]["domain"] == ".paramountplus.com"


def test_pairing_preserves_host_only_cookie_scope() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        ),
        FakeResponse({"success": True}),
    )
    cookie = requests.cookies.create_cookie(
        name="CBS_COM",
        value="paired-cookie",
        domain="www.intl.paramountplus.com",
        path="/",
    )
    cookie.domain_specified = False
    session.cookies.set_cookie(cookie)
    device_pairing = pairing(session)
    device_pairing.start()

    paired = device_pairing.poll()

    assert paired is not None
    assert paired.cookies[0]["domain_specified"] is False


def test_saved_session_restores_host_only_cookie_scope() -> None:
    service = object.__new__(PMTP)
    service.client = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service.session = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service._check_login_status = lambda: True

    assert service._install_cookie_state(
        [
            {
                "name": "CBS_COM",
                "value": "paired-cookie",
                "domain": "www.intl.paramountplus.com",
                "path": "/",
                "expires": None,
                "secure": True,
                "domain_specified": False,
            }
        ]
    )
    restored = next(iter(service.client.cookies))
    assert restored.domain_specified is False


def test_poll_rejects_approval_without_a_paramount_session_cookie() -> None:
    session = FakeSession(
        FakeResponse(
            {
                "success": True,
                "activationCode": "ABCDE",
                "deviceToken": "private-device-token",
                "retryInterval": 5000,
                "retryDuration": 1_800_000,
            }
        ),
        FakeResponse({"success": True}),
    )
    device_pairing = pairing(session)
    device_pairing.start()

    with pytest.raises(ValueError, match="session cookie"):
        device_pairing.poll()


def test_cookie_fallback_accepts_only_a_logged_in_paramount_session() -> None:
    service = object.__new__(PMTP)
    service.client = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service.session = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service._check_login_status = lambda: True
    source: CookieJar = requests.cookies.RequestsCookieJar()
    source.set_cookie(
        requests.cookies.create_cookie(
            name="CBS_COM",
            value="browser-cookie",
            domain=".paramountplus.com",
            path="/",
        )
    )

    assert service._install_cookie_fallback(source) is True
    assert service.client.cookies.get("CBS_COM") == "browser-cookie"


def test_cookie_fallback_rejects_a_logged_out_paramount_session() -> None:
    service = object.__new__(PMTP)
    service.client = FakeSession(FakeResponse({"isLoggedIn": False}))
    service.session = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service.endpoints = {"login_status": "https://www.paramountplus.com/status"}
    service._get_params = lambda extra: extra
    service.log = SimpleNamespace(debug=lambda *_: None, info=lambda *_: None)
    source = requests.cookies.RequestsCookieJar()
    source.set("CBS_COM", "browser-cookie", domain=".paramountplus.com", path="/")

    assert service._install_cookie_fallback(source) is False


def test_cookie_fallback_surfaces_a_login_status_outage() -> None:
    service = object.__new__(PMTP)
    service.client = FakeSession(FakeResponse({}, status_code=503))
    service.session = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service.endpoints = {"login_status": "https://www.paramountplus.com/status"}
    service._get_params = lambda extra: extra
    service.log = SimpleNamespace(debug=lambda *_: None, info=lambda *_: None)
    source = requests.cookies.RequestsCookieJar()
    source.set("CBS_COM", "browser-cookie", domain=".paramountplus.com", path="/")

    with pytest.raises(ValueError, match="HTTP 503"):
        service._install_cookie_fallback(source)


@pytest.mark.parametrize("status_code", [401, 403])
def test_cookie_fallback_rejects_an_expired_session(status_code: int) -> None:
    service = object.__new__(PMTP)
    service.client = FakeSession(FakeResponse({}, status_code=status_code))
    service.session = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service.endpoints = {"login_status": "https://www.paramountplus.com/status"}
    service._get_params = lambda extra: extra
    service.log = SimpleNamespace(debug=lambda *_: None, info=lambda *_: None)
    source = requests.cookies.RequestsCookieJar()
    source.set("CBS_COM", "expired", domain=".paramountplus.com", path="/")

    assert service._install_cookie_fallback(source) is False


def test_cookie_fallback_replaces_only_existing_paramount_cookies() -> None:
    service = object.__new__(PMTP)
    service.client = SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())
    service.session = SimpleNamespace(cookies=RnetCookieAdapter(None))
    service._check_login_status = lambda: True
    existing = requests.cookies.RequestsCookieJar()
    existing.set("CBS_COM", "stale", domain="www.paramountplus.com", path="/")
    existing.set("other", "keep", domain="example.com", path="/")
    service.session.cookies.update(existing)
    source = requests.cookies.RequestsCookieJar()
    source.set("CBS_COM", "current", domain=".paramountplus.com", path="/")

    assert service._install_cookie_fallback(source) is True
    paramount = [cookie.value for cookie in service.session.cookies.jar if "paramountplus.com" in cookie.domain]
    assert paramount == ["current"]
    assert service.session.cookies.get("other", domain="example.com") == "keep"


def test_saved_session_round_trips_in_an_owner_only_file(tmp_path: Path) -> None:
    path = tmp_path / "pmtp-session.json"
    state = {
        "cookies": [
            {
                "name": "CBS_COM",
                "value": "paired-cookie",
                "domain": ".paramountplus.com",
                "path": "/",
                "expires": None,
                "secure": True,
                "domain_specified": True,
            }
        ]
    }

    PMTP._write_session_state(path, state)

    assert PMTP._read_session_state(path) == state
    assert path.stat().st_mode & 0o777 == 0o600


def test_saved_session_rejects_non_paramount_cookie_domains() -> None:
    service = object.__new__(PMTP)
    with pytest.raises(ValueError, match="saved cookie"):
        service._install_cookie_state(
            [
                {
                    "name": "CBS_COM",
                    "value": "private",
                    "domain": "paramountplus.com.example.test",
                    "path": "/",
                    "expires": None,
                    "secure": True,
                    "domain_specified": True,
                }
            ]
        )


def test_saved_session_rejects_group_readable_files(tmp_path: Path) -> None:
    path = tmp_path / "pmtp-session.json"
    path.write_text('{"cookies": []}\n')
    path.chmod(0o640)

    with pytest.raises(ValueError, match="0600"):
        PMTP._read_session_state(path)


def test_saved_session_rejects_a_file_owned_by_another_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "pmtp-session.json"
    path.write_text('{"cookies": []}\n')
    path.chmod(0o600)
    monkeypatch.setattr("session_files.os.geteuid", lambda: path.stat().st_uid + 1)

    with pytest.raises(ValueError, match="private 0600 file"):
        PMTP._read_session_state(path)


def test_session_file_must_be_outside_the_service_repository() -> None:
    service = object.__new__(PMTP)
    service.config = {"session_file": str(Path(__file__).parents[2] / "private-session.json")}

    with pytest.raises(ValueError, match="outside the service repository"):
        service._session_path()

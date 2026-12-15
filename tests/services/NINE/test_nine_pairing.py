import json
import os
import stat
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from downstream.downloader.core.api.errors import APIErrorCode, categorize_exception
from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge

from downstream.services.NINE import NINE
from downstream.services.NINE.pairing import DevicePairing, PairedSession, RefreshDeniedError
from downstream.services._common.provider_http import (
    ProviderRequestError,
    ProviderTransportError,
    ProviderUnavailableError,
)


class FakeResponse:
    def __init__(self, status_code: int, payload: object) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> object:
        return self._payload


class FakeSession:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}
        self.trust_env = False
        self.closed = False

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self.responses.pop(0)

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("GET", url, kwargs))
        return self.responses.pop(0)

    def close(self) -> None:
        self.closed = True


def paired_payload() -> dict[str, object]:
    return {
        "access_token": "access-value",
        "refresh_token": "refresh-value",
        "expires_in": 3600,
        "idToken": "identity-value",
    }


def pairing(session: FakeSession) -> DevicePairing:
    return DevicePairing(
        session,
        login_url="https://login.nine.com.au",
        client_id="9nowdevice",
        approval_url="https://www.9now.com.au/activate",
    )


def service_with(session_file: Path, session: FakeSession) -> NINE:
    service = object.__new__(NINE)
    service.config = {
        "login_url": "https://login.nine.com.au",
        "client_id": "9nowdevice",
        "approval_url": "https://www.9now.com.au/activate",
        "session_file": str(session_file),
    }
    service.session = session
    service.ctx = SimpleNamespace()
    return service


@pytest.mark.parametrize("pairing_clock", ["downstream.services.NINE.pairing"], indirect=True)
@pytest.mark.parametrize("duration", [600, 10**30], ids=["valid", "overflow"])
def test_device_pairing_starts_the_official_tv_flow(pairing_clock: datetime, duration: int) -> None:
    session = FakeSession(
        FakeResponse(
            200,
            {
                "auth_code": "123456",
                "device_code": "device-value",
                "expires_in": duration,
                "interval": 5,
                "qr_code_url": "https://login.nine.com.au/device/qr-code?auth_code=123456",
            },
        )
    )
    device_pairing = pairing(session)

    service = object.__new__(NINE)
    notice = Mock()
    service.wait_for_approval = notice
    if duration != 600:
        with pytest.raises(ValueError, match=r"9Now returned invalid pairing expiry"):
            service._pair_interactively(device_pairing)
        return
    service._pair_interactively(device_pairing)
    prompt = notice.call_args
    assert prompt.kwargs.get("url") == "https://www.9now.com.au/activate"
    assert prompt.kwargs.get("code") == "123456"
    assert prompt.kwargs.get("expires_at") == pairing_clock + timedelta(seconds=duration)
    assert "device-value" not in prompt.args[0]

    assert device_pairing.code == "123456"
    assert device_pairing.approval_url == "https://www.9now.com.au/activate"
    assert device_pairing.expires_in == 600
    assert device_pairing.interval == 5
    assert session.calls == [
        (
            "POST",
            "https://login.nine.com.au/api/device/code",
            {"params": {"client_id": "9nowdevice"}, "timeout": 10},
        )
    ]


def test_device_pairing_polls_until_authorised() -> None:
    session = FakeSession(
        FakeResponse(200, {"error": "Authorization pending"}),
        FakeResponse(200, paired_payload()),
    )
    device_pairing = pairing(session)
    device_pairing.code = "123456"
    device_pairing.device_code = "device-value"

    assert device_pairing.poll() is None
    assert device_pairing.poll() == PairedSession(
        access_token="access-value",
        refresh_token="refresh-value",
        expires_in=3600,
    )
    assert session.calls[0] == (
        "GET",
        "https://login.nine.com.au/api/device/token",
        {
            "params": {
                "auth_code": "123456",
                "device_code": "device-value",
                "client_id": "9nowdevice",
                "response_types": "id_token",
            },
            "timeout": 10,
        },
    )


@pytest.mark.parametrize("status_code", [408, 425, 429, 500, 502, 503])
def test_device_pairing_keeps_waiting_through_a_transient_poll_status(status_code: int) -> None:
    session = FakeSession(FakeResponse(status_code, {}), FakeResponse(200, paired_payload()))
    device_pairing = pairing(session)
    device_pairing.code = "123456"
    device_pairing.device_code = "device-value"

    assert device_pairing.poll() is None
    assert device_pairing.poll() is not None


def test_device_pairing_keeps_waiting_through_a_dropped_poll() -> None:
    class DroppedSession(FakeSession):
        def get(self, url: str, **kwargs: object) -> FakeResponse:
            if not self.calls:
                self.calls.append(("GET", url, kwargs))
                raise requests.ConnectionError("dropped")
            return super().get(url, **kwargs)

    device_pairing = pairing(DroppedSession(FakeResponse(200, paired_payload())))
    device_pairing.code = "123456"
    device_pairing.device_code = "device-value"

    assert device_pairing.poll() is None
    assert device_pairing.poll() is not None


@pytest.mark.parametrize("status_code", [400, 401, 403, 422])
def test_device_pairing_poll_reports_a_denied_or_expired_code(status_code: int) -> None:
    device_pairing = pairing(FakeSession(FakeResponse(status_code, {})))
    device_pairing.code = "123456"
    device_pairing.device_code = "device-value"

    with pytest.raises(ValueError, match="denied or expired"):
        device_pairing.poll()


def test_device_pairing_poll_still_fails_on_an_unexpected_status() -> None:
    device_pairing = pairing(FakeSession(FakeResponse(404, {})))
    device_pairing.code = "123456"
    device_pairing.device_code = "device-value"

    with pytest.raises(ValueError, match="HTTP 404"):
        device_pairing.poll()


def test_device_pairing_refreshes_or_reports_revocation() -> None:
    session = FakeSession(FakeResponse(200, paired_payload()), FakeResponse(401, object()))
    device_pairing = pairing(session)

    assert device_pairing.refresh("saved-refresh") == PairedSession(
        access_token="access-value",
        refresh_token="refresh-value",
        expires_in=3600,
    )
    with pytest.raises(RefreshDeniedError):
        device_pairing.refresh("revoked-refresh")
    assert session.calls[0] == (
        "POST",
        "https://login.nine.com.au/api/device/refresh-token",
        {
            "params": {
                "refresh_token": "saved-refresh",
                "client_id": "9nowdevice",
                "response_types": "id_token",
            },
            "timeout": 10,
        },
    )


@pytest.mark.parametrize(
    ("login_url", "approval_url"),
    [
        ("https://login.example.test", "https://www.9now.com.au/activate"),
        ("http://login.nine.com.au", "https://www.9now.com.au/activate"),
        ("https://user@login.nine.com.au", "https://www.9now.com.au/activate"),
        ("https://login.nine.com.au/extra", "https://www.9now.com.au/activate"),
        ("https://login.nine.com.au", "https://www.example.test/activate"),
        ("https://login.nine.com.au", "http://www.9now.com.au/activate"),
        ("https://login.nine.com.au", "https://www.9now.com.au/other"),
    ],
)
def test_device_pairing_rejects_foreign_login_and_approval_urls(login_url: str, approval_url: str) -> None:
    with pytest.raises(ValueError, match="is invalid"):
        DevicePairing(FakeSession(), login_url=login_url, client_id="9nowdevice", approval_url=approval_url)


def test_device_pairing_refresh_keeps_the_saved_token_when_none_is_returned() -> None:
    payload = paired_payload()
    del payload["refresh_token"]
    device_pairing = pairing(FakeSession(FakeResponse(200, payload)))

    assert device_pairing.refresh("saved-refresh").refresh_token == "saved-refresh"


def test_device_pairing_poll_needs_a_refresh_token_when_there_is_no_fallback() -> None:
    payload = paired_payload()
    del payload["refresh_token"]
    device_pairing = pairing(FakeSession(FakeResponse(200, payload)))
    device_pairing.code = "123456"
    device_pairing.device_code = "device-value"

    with pytest.raises(ValueError, match="invalid refresh token"):
        device_pairing.poll()


@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        (requests.ConnectionError, None),
        (requests.exceptions.RetryError, None),
        (requests.exceptions.ProxyError, APIErrorCode.INVALID_PROXY),
    ],
    ids=["connection", "retries-exhausted", "proxy"],
)
def test_device_pairing_transport_errors_keep_their_cause_without_refresh_credentials(
    failure: type[requests.RequestException],
    expected_code: APIErrorCode | None,
    assert_retryable_outage: Callable[..., None],
) -> None:
    class FailingSession(FakeSession):
        def post(self, url: str, **kwargs: object) -> FakeResponse:
            refresh_value = str(kwargs["params"])
            raise failure(f"failed request {url}?{refresh_value}")

    device_pairing = pairing(FailingSession())

    with pytest.raises(ProviderRequestError, match="pairing renewal") as error:
        device_pairing.refresh("private-refresh-value")

    assert "private-refresh-value" not in str(error.value)
    assert "api/device/refresh-token" not in str(error.value)
    assert str(error.value).endswith(f"({failure.__name__})")
    # #472: a fixed "request failed" text read as invalid input, so an outage was never retried.
    if expected_code is None:
        assert_retryable_outage(error.value)
    else:
        assert categorize_exception(error.value).error_code == expected_code


def test_device_pairing_refresh_server_error_is_a_retryable_outage(
    assert_retryable_outage: Callable[..., None],
) -> None:
    device_pairing = pairing(FakeSession(FakeResponse(520, {})))

    with pytest.raises(ProviderUnavailableError, match="HTTP 520") as error:
        device_pairing.refresh("saved-refresh")

    assert_retryable_outage(error.value)


def test_nine_declares_pairing_authentication() -> None:
    assert NINE.AUTH_METHODS == ("pairing",)


def test_authenticate_reuses_a_valid_private_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session_file = tmp_path / "nine-session.json"
    session_file.write_text(
        json.dumps({"access_token": "saved-access", "refresh_token": "saved-refresh", "expires_at": 4102444800})
    )
    session_file.chmod(0o600)
    session = FakeSession()
    service = service_with(session_file, session)
    monkeypatch.setattr("downstream.services.NINE.time.time", lambda: 1_800_000_000)

    service.authenticate()

    assert service._access_token == "saved-access"
    assert session.headers == {}
    assert session.calls == []


def test_authenticate_refreshes_an_expired_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "nine-session.json"
    session_file.write_text(
        json.dumps({"access_token": "old-access", "refresh_token": "saved-refresh", "expires_at": 1})
    )
    session_file.chmod(0o600)
    session = FakeSession(FakeResponse(200, paired_payload()))
    service = service_with(session_file, session)
    service.observe_authentication = authentication_observations.append
    monkeypatch.setattr("downstream.services.NINE.requests.Session", lambda: session)
    monkeypatch.setattr("downstream.services.NINE.time.time", lambda: 1_800_000_000)

    service.authenticate()

    assert service._access_token == "access-value"
    assert session.headers == {}
    assert session.closed
    assert json.loads(session_file.read_text()) == {
        "access_token": "access-value",
        "expires_at": 1_800_003_600,
        "refresh_token": "refresh-value",
    }
    assert session_file.stat().st_mode & 0o777 == 0o600
    assert authentication_observations[0].available_methods == service.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_expired",
        "renewing",
        "authenticated",
    ]


def test_authenticate_pairs_when_a_saved_refresh_is_revoked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "nine-session.json"
    session_file.write_text(
        json.dumps({"access_token": "old-access", "refresh_token": "revoked-refresh", "expires_at": 1})
    )
    session_file.chmod(0o600)
    service = service_with(session_file, FakeSession(FakeResponse(401, {"error": "invalid"})))
    monkeypatch.setattr("downstream.services.NINE.requests.Session", lambda: service.session)
    monkeypatch.setattr("downstream.services.NINE.time.time", lambda: 1_800_000_000)
    monkeypatch.setattr(
        service,
        "_pair_interactively",
        lambda _pairing: PairedSession("paired-access", "paired-refresh", 7200),
    )

    service.authenticate()

    assert service._access_token == "paired-access"
    assert service.session.headers == {}
    assert service.session.closed


def test_authentication_is_scoped_to_nine_owned_hosts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session_file = tmp_path / "nine-session.json"
    session_file.write_text(
        json.dumps({"access_token": "saved-access", "refresh_token": "saved-refresh", "expires_at": 4102444800})
    )
    session_file.chmod(0o600)
    session = FakeSession(FakeResponse(200, {}))
    service = service_with(session_file, session)
    monkeypatch.setattr("downstream.services.NINE.time.time", lambda: 1_800_000_000)
    service.authenticate()

    service._provider_get("https://tv-api.9now.com.au/example")

    assert session.calls == [
        ("GET", "https://tv-api.9now.com.au/example", {"headers": {"Authorization": "Bearer saved-access"}})
    ]
    with pytest.raises(ValueError, match="untrusted host"):
        service._provider_get("https://edge.api.brightcove.com/example")


def test_provider_request_refreshes_once_when_saved_access_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "nine-session.json"
    session_file.write_text(
        json.dumps({"access_token": "saved-access", "refresh_token": "saved-refresh", "expires_at": 4102444800})
    )
    session_file.chmod(0o600)
    provider_session = FakeSession(FakeResponse(401, {}), FakeResponse(200, {}))
    pairing_session = FakeSession(FakeResponse(200, paired_payload()))
    service = service_with(session_file, provider_session)
    service.observe_authentication = authentication_observations.append
    monkeypatch.setattr("downstream.services.NINE.requests.Session", lambda: pairing_session)
    monkeypatch.setattr("downstream.services.NINE.time.time", lambda: 1_800_000_000)
    service.authenticate()
    authentication_observations.clear()

    response = service._provider_get("https://tv-api.9now.com.au/example")

    assert response.status_code == 200
    assert provider_session.calls[0][2]["headers"] == {"Authorization": "Bearer saved-access"}
    assert provider_session.calls[1][2]["headers"] == {"Authorization": "Bearer access-value"}
    assert len(pairing_session.calls) == 1
    assert [item.state.value for item in authentication_observations] == ["renewing", "authenticated"]
    assert authentication_observations[-1].method == "pairing"


def test_provider_request_keeps_recovery_pending_until_a_later_request_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "nine-session.json"
    session_file.write_text(
        json.dumps({"access_token": "saved-access", "refresh_token": "saved-refresh", "expires_at": 4102444800})
    )
    session_file.chmod(0o600)
    provider_session = FakeSession(FakeResponse(401, {}), FakeResponse(500, {}), FakeResponse(200, {}))
    pairing_session = FakeSession(FakeResponse(200, paired_payload()))
    service = service_with(session_file, provider_session)
    service.observe_authentication = authentication_observations.append
    monkeypatch.setattr("downstream.services.NINE.requests.Session", lambda: pairing_session)
    monkeypatch.setattr("downstream.services.NINE.time.time", lambda: 1_800_000_000)
    service.authenticate()
    authentication_observations.clear()

    assert service._provider_get("https://tv-api.9now.com.au/example").status_code == 500
    assert [item.state.value for item in authentication_observations] == ["renewing"]

    assert service._provider_get("https://tv-api.9now.com.au/example").status_code == 200
    assert [item.state.value for item in authentication_observations] == ["renewing", "authenticated"]
    assert authentication_observations[-1].method == "pairing"


def test_anonymous_search_does_not_complete_pending_pairing_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "nine-session.json"
    session_file.write_text(
        json.dumps({"access_token": "saved-access", "refresh_token": "saved-refresh", "expires_at": 4102444800})
    )
    session_file.chmod(0o600)
    provider_session = FakeSession(
        FakeResponse(401, {}),
        FakeResponse(500, {}),
        FakeResponse(200, {}),
        FakeResponse(200, {}),
    )
    pairing_session = FakeSession(FakeResponse(200, paired_payload()))
    service = service_with(session_file, provider_session)
    service.observe_authentication = authentication_observations.append
    monkeypatch.setattr("downstream.services.NINE.requests.Session", lambda: pairing_session)
    monkeypatch.setattr("downstream.services.NINE.time.time", lambda: 1_800_000_000)
    service.authenticate()
    authentication_observations.clear()

    assert service._provider_get("https://tv-api.9now.com.au/example").status_code == 500
    assert service._provider_get("https://tv-api.9now.com.au/v2/pages/search?device=web").status_code == 200
    assert [item.state.value for item in authentication_observations] == ["renewing"]

    assert service._provider_get("https://tv-api.9now.com.au/example").status_code == 200
    assert [item.state.value for item in authentication_observations] == ["renewing", "authenticated"]
    assert authentication_observations[-1].method == "pairing"


def test_pairing_session_inherits_the_proxy_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    provider_session = FakeSession()
    provider_session.proxies = {"https": "http://proxy.invalid:8080"}
    provider_session.trust_env = True
    service = service_with(tmp_path / "nine-session.json", provider_session)
    captured: list[requests.Session] = []

    def fake_pair_interactively(pairing: DevicePairing) -> PairedSession:
        captured.append(pairing._session)
        return PairedSession(access_token="paired-token", refresh_token="refresh-token", expires_in=3600)

    monkeypatch.setattr(service, "_pair_interactively", fake_pair_interactively)
    service._pair_session(None)
    service._renew_session(None)

    def fake_refresh(pairing_self: DevicePairing, refresh_token: str) -> PairedSession:
        captured.append(pairing_self._session)
        return PairedSession(access_token="refreshed-token", refresh_token=refresh_token, expires_in=3600)

    monkeypatch.setattr(DevicePairing, "refresh", fake_refresh)
    service._refresh_saved_session({"refresh_token": "saved-refresh"})

    assert len(captured) == 3
    assert all(session.proxies == {"https": "http://proxy.invalid:8080"} for session in captured)
    assert all(session.trust_env is True for session in captured)


def test_saved_session_is_renewed_once_it_is_within_sixty_seconds_of_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_with(Path("unused"), FakeSession())
    monkeypatch.setattr("downstream.services.NINE.time.time", lambda: 1_800_000_000)

    assert not service._install_saved_session({"access_token": "saved-access", "expires_at": 1_800_000_060})
    assert service._install_saved_session({"access_token": "saved-access", "expires_at": 1_800_000_061})
    assert service._access_token == "saved-access"


def test_provider_request_adopts_a_token_another_run_already_refreshed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "nine-session.json"
    session_file.write_text(
        json.dumps({"access_token": "saved-access", "refresh_token": "saved-refresh", "expires_at": 4102444800})
    )
    session_file.chmod(0o600)
    provider_session = FakeSession(FakeResponse(401, {}), FakeResponse(200, {}))
    service = service_with(session_file, provider_session)
    monkeypatch.setattr("downstream.services.NINE.time.time", lambda: 1_800_000_000)
    service.authenticate()
    session_file.write_text(
        json.dumps({"access_token": "other-run-access", "refresh_token": "other-refresh", "expires_at": 4102444800})
    )
    session_file.chmod(0o600)

    def no_pairing_session() -> FakeSession:
        raise AssertionError("the token was already refreshed, so nothing should be renewed")

    monkeypatch.setattr("downstream.services.NINE.requests.Session", no_pairing_session)

    assert service._provider_get("https://tv-api.9now.com.au/example").status_code == 200
    assert provider_session.calls[1][2]["headers"] == {"Authorization": "Bearer other-run-access"}


def test_authenticate_rejects_an_insecure_session_file(tmp_path: Path) -> None:
    session_file = tmp_path / "nine-session.json"
    session_file.write_text(
        json.dumps({"access_token": "saved-access", "refresh_token": "saved-refresh", "expires_at": 4102444800})
    )
    session_file.chmod(0o644)
    service = service_with(session_file, FakeSession())

    with pytest.raises(ValueError, match="regular owner-only file"):
        service.authenticate()


def test_pairing_without_a_user_makes_no_provider_request(tmp_path: Path, provider_requests: list[str]) -> None:
    service = service_with(tmp_path / "nine.json", FakeSession())
    service.session = requests.Session()
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._pair_interactively(pairing(requests.Session()))

    assert provider_requests == []


@pytest.mark.parametrize("error_type", [requests.exceptions.SSLError, requests.exceptions.ProxyError])
def test_device_pairing_poll_stops_on_a_tls_or_proxy_failure_without_the_url(error_type: type[Exception]) -> None:
    class BrokenTransportSession(FakeSession):
        def get(self, url: str, **kwargs: object) -> FakeResponse:
            raise error_type("failed for /api/device/token?device_code=fake-device-code")

    device_pairing = pairing(BrokenTransportSession(FakeResponse(200, paired_payload())))
    device_pairing.code = "123456"
    device_pairing.device_code = "fake-device-code"

    with pytest.raises(ProviderTransportError, match="9Now pairing status failed") as raised:
        device_pairing.poll()

    assert "fake-device-code" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_a_failed_session_store_warns_and_the_refreshed_run_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #369: the refreshed token is already in memory; a disk error must not kill the run.
    session_file = tmp_path / "nine-session.json"
    saved = {"access_token": "old-access", "refresh_token": "saved-refresh", "expires_at": 1}
    session_file.write_text(json.dumps(saved))
    session_file.chmod(0o600)
    session = FakeSession(FakeResponse(200, paired_payload()))
    service = service_with(session_file, session)
    monkeypatch.setattr("downstream.services.NINE.requests.Session", lambda: session)
    monkeypatch.setattr("downstream.services.NINE.time.time", lambda: 1_800_000_000)

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)
    caplog.set_level("WARNING", logger="NINE")

    service.authenticate()

    assert service._access_token == "access-value"
    warnings = [record.getMessage() for record in caplog.records if record.name == "NINE"]
    assert warnings == [
        "NINE session could not be stored; this run continues, and the next run renews the saved session "
        "or re-pairs: disk full"
    ]
    assert json.loads(session_file.read_text()) == saved


def test_a_second_rejection_after_a_failed_recovery_save_renews_from_the_run_tokens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #369: the file still holds the rejected token with a future expiry; it must not be reinstalled.
    session_file = tmp_path / "nine-session.json"
    session_file.write_text(
        json.dumps({"access_token": "saved-access", "refresh_token": "saved-refresh", "expires_at": 4102444800})
    )
    session_file.chmod(0o600)
    provider_session = FakeSession(
        FakeResponse(401, {}), FakeResponse(401, {}), FakeResponse(401, {}), FakeResponse(200, {})
    )
    second_payload = {"access_token": "second-access", "refresh_token": "second-refresh", "expires_in": 3600}
    pairing_session = FakeSession(FakeResponse(200, paired_payload()), FakeResponse(200, second_payload))
    service = service_with(session_file, provider_session)
    monkeypatch.setattr("downstream.services.NINE.requests.Session", lambda: pairing_session)
    monkeypatch.setattr("downstream.services.NINE.time.time", lambda: 1_800_000_000)
    service.authenticate()

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)
    assert service._provider_get("https://tv-api.9now.com.au/example").status_code == 401

    response = service._provider_get("https://tv-api.9now.com.au/example")

    assert response.status_code == 200
    assert provider_session.calls[-1][2]["headers"] == {"Authorization": "Bearer second-access"}
    assert pairing_session.calls[-1][2]["params"]["refresh_token"] == "refresh-value"


def test_provider_request_adopts_another_runs_save_after_a_directory_sync_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The refresh reached the file before the sync failed, so a later run's save must win.
    session_file = tmp_path / "nine-session.json"
    session_file.write_text(
        json.dumps({"access_token": "old-access", "refresh_token": "saved-refresh", "expires_at": 1})
    )
    session_file.chmod(0o600)
    provider_session = FakeSession(FakeResponse(401, {}), FakeResponse(200, {}))
    pairing_session = FakeSession(FakeResponse(200, paired_payload()))
    service = service_with(session_file, provider_session)
    monkeypatch.setattr("downstream.services.NINE.requests.Session", lambda: pairing_session)
    monkeypatch.setattr("downstream.services.NINE.time.time", lambda: 1_800_000_000)
    real_fsync = os.fsync

    def fsync_failing_on_directories(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("directory sync failed")
        real_fsync(descriptor)

    monkeypatch.setattr("downstream.services._common.session_files.os.fsync", fsync_failing_on_directories)
    service.authenticate()
    session_file.write_text(
        json.dumps({"access_token": "other-run-access", "refresh_token": "other-refresh", "expires_at": 4102444800})
    )
    session_file.chmod(0o600)

    assert service._provider_get("https://tv-api.9now.com.au/example").status_code == 200
    assert provider_session.calls[1][2]["headers"] == {"Authorization": "Bearer other-run-access"}
    assert len(pairing_session.calls) == 1

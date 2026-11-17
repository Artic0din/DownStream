import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from unshackle.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge
import requests

from NINE import NINE
from NINE.pairing import DevicePairing, PairedSession, RefreshDeniedError, _redact_private_query_logs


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


def test_device_pairing_starts_the_official_tv_flow() -> None:
    session = FakeSession(
        FakeResponse(
            200,
            {
                "auth_code": "123456",
                "device_code": "device-value",
                "expires_in": 600,
                "interval": 5,
                "qr_code_url": "https://login.nine.com.au/device/qr-code?auth_code=123456",
            },
        )
    )
    device_pairing = pairing(session)

    device_pairing.start()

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


def test_device_pairing_transport_errors_do_not_expose_refresh_credentials() -> None:
    class FailingSession(FakeSession):
        def post(self, url: str, **kwargs: object) -> FakeResponse:
            refresh_value = str(kwargs["params"])
            raise requests.ConnectionError(f"failed request {url}?{refresh_value}")

    device_pairing = pairing(FailingSession())

    with pytest.raises(ValueError, match="refresh request failed") as error:
        device_pairing.refresh("private-refresh-value")

    assert "private-refresh-value" not in str(error.value)


def test_device_pairing_redacts_private_query_values_from_http_logs(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("urllib3.connectionpool")
    with caplog.at_level(logging.DEBUG, logger=logger.name), _redact_private_query_logs():
        logger.debug(
            "POST /refresh?refresh_token=%s&device_code=%s&auth_code=%s&client_id=9nowdevice",
            "private-refresh",
            "private-device",
            "123456",
        )

    assert "private-refresh" not in caplog.text
    assert "private-device" not in caplog.text
    assert "123456" not in caplog.text
    assert caplog.text.count("[redacted]") == 3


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
    monkeypatch.setattr("NINE.time.time", lambda: 1_800_000_000)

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
    monkeypatch.setattr("NINE.requests.Session", lambda: session)
    monkeypatch.setattr("NINE.time.time", lambda: 1_800_000_000)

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
    monkeypatch.setattr("NINE.requests.Session", lambda: service.session)
    monkeypatch.setattr("NINE.time.time", lambda: 1_800_000_000)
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
    monkeypatch.setattr("NINE.time.time", lambda: 1_800_000_000)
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
    monkeypatch.setattr("NINE.requests.Session", lambda: pairing_session)
    monkeypatch.setattr("NINE.time.time", lambda: 1_800_000_000)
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
    monkeypatch.setattr("NINE.requests.Session", lambda: pairing_session)
    monkeypatch.setattr("NINE.time.time", lambda: 1_800_000_000)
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
    monkeypatch.setattr("NINE.requests.Session", lambda: pairing_session)
    monkeypatch.setattr("NINE.time.time", lambda: 1_800_000_000)
    service.authenticate()
    authentication_observations.clear()

    assert service._provider_get("https://tv-api.9now.com.au/example").status_code == 500
    assert service._provider_get("https://tv-api.9now.com.au/v2/pages/search?device=web").status_code == 200
    assert [item.state.value for item in authentication_observations] == ["renewing"]

    assert service._provider_get("https://tv-api.9now.com.au/example").status_code == 200
    assert [item.state.value for item in authentication_observations] == ["renewing", "authenticated"]
    assert authentication_observations[-1].method == "pairing"


def test_authenticate_rejects_an_insecure_session_file(tmp_path: Path) -> None:
    session_file = tmp_path / "nine-session.json"
    session_file.write_text(
        json.dumps({"access_token": "saved-access", "refresh_token": "saved-refresh", "expires_at": 4102444800})
    )
    session_file.chmod(0o644)
    service = service_with(session_file, FakeSession())

    with pytest.raises(ValueError, match="private 0600 file"):
        service.authenticate()


def test_authenticate_rejects_a_session_owned_by_another_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "nine-session.json"
    session_file.write_text(
        json.dumps({"access_token": "saved-access", "refresh_token": "saved-refresh", "expires_at": 4102444800})
    )
    session_file.chmod(0o600)
    monkeypatch.setattr("session_files.os.geteuid", lambda: session_file.stat().st_uid + 1)

    with pytest.raises(ValueError, match="private 0600 file"):
        NINE._read_session_state(session_file)


def test_session_file_inside_the_repository_is_rejected() -> None:
    service = object.__new__(NINE)
    service.config = {"session_file": str(Path(__file__).resolve().parents[2] / "session.json")}

    with pytest.raises(ValueError, match="outside this repository"):
        service._session_path()


def test_pairing_without_a_user_makes_no_provider_request(tmp_path: Path, provider_requests: list[str]) -> None:
    service = service_with(tmp_path / "nine.json", FakeSession())
    service.session = requests.Session()
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._pair_interactively(pairing(requests.Session()))

    assert provider_requests == []

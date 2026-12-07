from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from downstream.downloader.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge
import requests

from downstream.services.AUBC import AUBC
from downstream.services.AUBC.pairing import DevicePairing, LinkStatusUnavailableError, LinkedAccount
from service_helpers import StubHTTPAdapter
from downstream.services._common.provider_http import ProviderTransportError


class FakeResponse:
    def __init__(self, status_code: int, payload: object) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> object:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeSession:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self.responses.pop(0)

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("GET", url, kwargs))
        return self.responses.pop(0)


def linked_payload() -> dict[str, object]:
    return {
        "UID": "account-id",
        "accountType": "ABC",
        "displayName": "Viewer",
        "requestId": "request-id",
        "time": "2026-11-12T14:00:00.000Z",
        "deviceName": "DownStream",
        "email": "viewer@example.test",
        "statusCode": 200,
    }


def test_device_pairing_starts_the_official_tv_link_flow() -> None:
    session = FakeSession(
        FakeResponse(
            200,
            {
                "code": "ABCD",
                "requestId": "request-id",
                "expiryAt": "2026-11-12T14:30:00.000Z",
                "time": "2026-11-12T14:00:00.000Z",
                "url": "abc.net.au/linktv",
                "statusCode": 200,
            },
        )
    )
    pairing = DevicePairing(
        session,
        profile_url="https://mylogin-api.abc.net.au/latest/",
        api_key="private-runtime-key",
        device_id="device-id",
    )

    pairing.start()

    assert pairing.code == "ABCD"
    assert pairing.approval_url == "https://abc.net.au/linktv"
    assert pairing.expires_at == datetime(2026, 11, 12, 14, 30, tzinfo=UTC)
    assert pairing.expires_in == 1800
    assert session.calls == [
        (
            "POST",
            "https://mylogin-api.abc.net.au/latest/ctv/link",
            {
                "headers": {"x-api-key": "private-runtime-key"},
                "json": {
                    "productId": "iview",
                    "deviceId": "device-id",
                    "deviceName": "DownStream",
                },
                "timeout": 10,
            },
        )
    ]


def test_device_pairing_treats_not_found_as_pending_or_unlinked() -> None:
    pairing = DevicePairing(
        FakeSession(FakeResponse(404, {"statusCode": 404, "error": "Not linked"})),
        profile_url="https://mylogin-api.abc.net.au/latest/",
        api_key="private-runtime-key",
        device_id="device-id",
    )

    assert pairing.poll() is None


def test_device_pairing_returns_the_linked_account() -> None:
    pairing = DevicePairing(
        FakeSession(FakeResponse(200, linked_payload())),
        profile_url="https://mylogin-api.abc.net.au/latest/",
        api_key="private-runtime-key",
        device_id="device-id",
    )

    assert pairing.poll() == LinkedAccount(uid="account-id")


def test_device_pairing_keeps_waiting_through_a_network_error() -> None:
    class DroppedSession:
        def get(self, url: str, **kwargs: object) -> FakeResponse:
            raise requests.ConnectionError("dropped")

    pairing = DevicePairing(
        DroppedSession(),
        profile_url="https://mylogin-api.abc.net.au/latest/",
        api_key="private-runtime-key",
        device_id="device-id",
    )

    assert pairing.poll() is None


@pytest.mark.parametrize("status_code", [408, 425, 429, 500, 502, 503])
def test_device_pairing_keeps_waiting_through_a_transient_status(status_code: int) -> None:
    pairing = DevicePairing(
        FakeSession(FakeResponse(status_code, ValueError("not JSON"))),
        profile_url="https://mylogin-api.abc.net.au/latest/",
        api_key="private-runtime-key",
        device_id="device-id",
    )

    assert pairing.poll() is None


def test_device_pairing_still_rejects_a_permanent_failure() -> None:
    pairing = DevicePairing(
        FakeSession(FakeResponse(401, {"statusCode": 401})),
        profile_url="https://mylogin-api.abc.net.au/latest/",
        api_key="private-runtime-key",
        device_id="device-id",
    )

    with pytest.raises(ValueError, match="HTTP 401"):
        pairing.poll()


def test_device_pairing_does_not_need_a_link_request_id() -> None:
    payload = linked_payload()
    del payload["requestId"]
    pairing = DevicePairing(
        FakeSession(FakeResponse(200, payload)),
        profile_url="https://mylogin-api.abc.net.au/latest/",
        api_key="private-runtime-key",
        device_id="device-id",
    )

    assert pairing.poll() == LinkedAccount(uid="account-id")


@pytest.mark.parametrize(
    "profile_url",
    [
        "https://evil.example.test/latest/",
        "http://mylogin-api.abc.net.au/latest/",
        "https://user:pass@mylogin-api.abc.net.au/latest/",
        "https://mylogin-api.abc.net.au/latest",
    ],
)
def test_device_pairing_rejects_a_foreign_profile_url(profile_url: str) -> None:
    with pytest.raises(ValueError, match="profile URL is invalid"):
        DevicePairing(FakeSession(), profile_url=profile_url, api_key="private-runtime-key", device_id="device-id")


@pytest.mark.parametrize(
    "approval_url",
    ["https://evil.example.test/linktv", "http://abc.net.au/linktv", "evil.example.test/linktv"],
)
def test_device_pairing_rejects_a_foreign_approval_url(approval_url: str) -> None:
    session = FakeSession(
        FakeResponse(
            200,
            {
                "code": "ABCD",
                "expiryAt": "2026-11-12T14:30:00.000Z",
                "time": "2026-11-12T14:00:00.000Z",
                "url": approval_url,
            },
        )
    )
    pairing = DevicePairing(
        session,
        profile_url="https://mylogin-api.abc.net.au/latest/",
        api_key="private-runtime-key",
        device_id="device-id",
    )

    with pytest.raises(ValueError, match="approval URL is invalid"):
        pairing.start()


def test_interactive_pairing_waits_for_the_pairing_timeout_and_interval() -> None:
    waits: list[tuple[str, object, float, float]] = []

    def record_wait(
        message: str,
        check: object,
        *,
        timeout: float,
        interval: float,
        url: str | None = None,
        code: str | None = None,
        expires_at: object = None,
    ) -> LinkedAccount:
        assert (url, code, expires_at) == (StartedPairing.approval_url, StartedPairing.code, StartedPairing.expires_at)
        waits.append((message, check, timeout, interval))
        return LinkedAccount(uid="account-id")

    class StartedPairing:
        approval_url = "https://abc.net.au/linktv"
        code = "ABCD"
        expires_at = datetime(2026, 11, 12, 14, 30, tzinfo=UTC)
        expires_in = 1800

        def start(self) -> None:
            return None

        def poll(self) -> LinkedAccount | None:
            return None

    service = object.__new__(AUBC)
    service.wait_for_approval = record_wait
    pairing = StartedPairing()

    assert service._pair_interactively(cast(DevicePairing, pairing)) == LinkedAccount(uid="account-id")
    assert waits == [
        ("Open https://abc.net.au/linktv, sign in, and enter ABC iview code ABCD", pairing.poll, 1800, 5),
    ]


def test_aubc_declares_pairing_authentication() -> None:
    assert AUBC.AUTH_METHODS == ("pairing",)


def test_authenticate_reuses_a_still_linked_private_session(tmp_path: Path) -> None:
    session_file = tmp_path / "aubc-session.json"
    session_file.write_text('{"device_id":"device-id","uid":"account-id"}\n')
    session_file.chmod(0o600)
    service = object.__new__(AUBC)
    service.config = {
        "profile_url": "https://mylogin-api.abc.net.au/latest/",
        "profile_api_key": "private-runtime-key",
        "session_file": str(session_file),
    }
    service.session = FakeSession(FakeResponse(200, linked_payload()))
    service.ctx = SimpleNamespace()

    service.authenticate()

    assert session_file.read_text() == '{"device_id":"device-id","uid":"account-id"}\n'


def test_authenticate_rejects_an_insecure_session_file(tmp_path: Path) -> None:
    session_file = tmp_path / "aubc-session.json"
    session_file.write_text('{"device_id":"device-id","uid":"account-id"}\n')
    session_file.chmod(0o644)
    service = object.__new__(AUBC)
    service.config = {
        "profile_url": "https://mylogin-api.abc.net.au/latest/",
        "profile_api_key": "private-runtime-key",
        "session_file": str(session_file),
    }
    service.session = FakeSession()
    service.ctx = SimpleNamespace()

    with pytest.raises(ValueError, match="regular owner-only file"):
        service.authenticate()


def test_authenticate_repairs_a_remotely_unlinked_device(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "aubc-session.json"
    session_file.write_text('{"device_id":"device-id","uid":"old-account"}\n')
    session_file.chmod(0o600)
    service = object.__new__(AUBC)
    service.config = {
        "profile_url": "https://mylogin-api.abc.net.au/latest/",
        "profile_api_key": "private-runtime-key",
        "session_file": str(session_file),
    }
    service.session = FakeSession(FakeResponse(404, {"statusCode": 404, "error": "Not linked"}))
    service.ctx = SimpleNamespace()
    service.observe_authentication = authentication_observations.append
    monkeypatch.setattr(
        service,
        "_pair_interactively",
        lambda pairing: LinkedAccount(uid="new-account"),
    )

    service.authenticate()

    assert session_file.read_text() == '{"device_id":"device-id","uid":"new-account"}\n'
    assert session_file.stat().st_mode & 0o777 == 0o600
    assert authentication_observations[0].available_methods == service.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_rejected",
        "repairing",
        "authenticated",
    ]


def test_pairing_without_a_user_makes_no_provider_request(tmp_path: Path, provider_requests: list[str]) -> None:
    service = object.__new__(AUBC)
    service.config = {
        "profile_url": "https://mylogin-api.abc.net.au/latest/",
        "profile_api_key": "private-runtime-key",
        "session_file": str(tmp_path / "aubc.json"),
    }
    service.session = requests.Session()
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._pair_interactively(service._device_pairing("device-id"))

    assert provider_requests == []


@pytest.mark.parametrize("error_type", [requests.exceptions.SSLError, requests.exceptions.ProxyError])
def test_device_pairing_poll_stops_on_a_tls_or_proxy_failure_without_the_url(error_type: type[Exception]) -> None:
    class BrokenTransportSession:
        def get(self, url: str, **kwargs: object) -> FakeResponse:
            raise error_type("failed for /ctv/status?deviceId=fake-device-id")

    pairing = DevicePairing(
        BrokenTransportSession(),
        profile_url="https://mylogin-api.abc.net.au/latest/",
        api_key="private-runtime-key",
        device_id="fake-device-id",
    )

    with pytest.raises(ProviderTransportError, match="ABC iview link status failed") as raised:
        pairing.poll()

    assert "fake-device-id" not in str(raised.value)
    assert raised.value.__cause__ is None


class DroppedSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str]] = []

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("GET",))
        raise requests.ConnectionError("dropped for /ctv/status?deviceId=fake-device-id")

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("POST",))
        raise AssertionError("must not start a pairing")


@pytest.mark.parametrize("transient", ["dropped connection", "http 503"])
def test_authenticate_keeps_a_saved_session_when_link_status_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
    transient: str,
) -> None:
    session_file = tmp_path / "aubc-session.json"
    session_file.write_text('{"device_id":"fake-device-id","uid":"account-id"}\n')
    session_file.chmod(0o600)
    session = DroppedSession() if transient == "dropped connection" else FakeSession(FakeResponse(503, ValueError()))
    service = object.__new__(AUBC)
    service.config = {
        "profile_url": "https://mylogin-api.abc.net.au/latest/",
        "profile_api_key": "private-runtime-key",
        "session_file": str(session_file),
    }
    service.session = session
    service.ctx = SimpleNamespace()
    service.observe_authentication = authentication_observations.append
    monkeypatch.setattr(service, "_pair_interactively", lambda pairing: pytest.fail("must not start a pairing"))

    with pytest.raises(LinkStatusUnavailableError, match="temporarily unavailable") as raised:
        service.authenticate()

    assert "fake-device-id" not in str(raised.value)
    assert session_file.read_text() == '{"device_id":"fake-device-id","uid":"account-id"}\n'
    assert [call[0] for call in session.calls] == ["GET"]
    assert [item.state.value for item in authentication_observations] == ["ready", "session_present"]


def test_a_failed_session_store_warns_and_the_pairing_run_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # #369: the device is already linked; a disk error must not kill the run.
    session_file = tmp_path / "aubc-session.json"
    saved = '{"device_id":"device-id","uid":"old-account"}\n'
    session_file.write_text(saved)
    session_file.chmod(0o600)
    service = object.__new__(AUBC)
    service.config = {
        "profile_url": "https://mylogin-api.abc.net.au/latest/",
        "profile_api_key": "private-runtime-key",
        "session_file": str(session_file),
    }
    service.session = FakeSession(FakeResponse(404, {"statusCode": 404, "error": "Not linked"}))
    service.ctx = SimpleNamespace()
    monkeypatch.setattr(service, "_pair_interactively", lambda pairing: LinkedAccount(uid="new-account"))

    def failing_mkstemp(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("downstream.services._common.session_files.tempfile.mkstemp", failing_mkstemp)
    caplog.set_level("WARNING", logger="AUBC")

    service.authenticate()

    warnings = [record.getMessage() for record in caplog.records if record.name == "AUBC"]
    assert warnings == [
        "AUBC session could not be stored; this run continues, and the next run renews the saved session "
        "or re-pairs: disk full"
    ]
    assert session_file.read_text() == saved


@pytest.mark.parametrize("field", ["time", "expiryAt"])
def test_pairing_rejects_a_timestamp_without_a_timezone(field: str) -> None:
    payload = {
        "code": "ABCD",
        "url": "abc.net.au/linktv",
        "time": "2030-01-01T10:00:00+11:00",
        "expiryAt": "2030-01-01T10:30:00+11:00",
    }
    payload[field] = payload[field].removesuffix("+11:00")
    adapter = StubHTTPAdapter({("POST", "https://mylogin-api.abc.net.au/latest/ctv/link"): payload})
    pairing = DevicePairing(
        adapter.session(),
        profile_url="https://mylogin-api.abc.net.au/latest/",
        api_key="test",
        device_id="private-device",
    )
    with pytest.raises(ValueError, match="(?i)time|expiry|timezone"):
        pairing.start()


def test_pairing_rejects_expiry_outside_utc_range() -> None:
    with pytest.raises(ValueError, match="ABC iview returned invalid pairing expiry"):
        DevicePairing._timestamp("0001-01-01T00:00:00+01:00", "pairing expiry")

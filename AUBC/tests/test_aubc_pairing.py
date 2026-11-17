from pathlib import Path
from types import SimpleNamespace

import pytest
from unshackle.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge
import requests

from AUBC import AUBC
from AUBC.pairing import DevicePairing, LinkedAccount
from session_files import SessionFileBusyError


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
        "deviceName": "Unshackle",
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
                    "deviceName": "Unshackle",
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

    assert pairing.poll() == LinkedAccount(uid="account-id", request_id="request-id")


def test_aubc_declares_pairing_authentication() -> None:
    assert AUBC.AUTH_METHODS == ("pairing",)


def test_session_lock_times_out_instead_of_waiting_forever(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class BusyLock:
        def __enter__(self) -> None:
            raise SessionFileBusyError("busy")

        def __exit__(self, *_exc_info: object) -> None:
            return None

    monkeypatch.setitem(
        AUBC._session_file_lock.__wrapped__.__globals__,
        "exclusive_session_lock",
        lambda *_args, **_kwargs: BusyLock(),
    )
    service = object.__new__(AUBC)

    with pytest.raises(ValueError, match="Timed out waiting for the ABC iview session lock"):
        with service._session_file_lock(tmp_path / "session.json"):
            pass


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

    with pytest.raises(ValueError, match="private 0600 file"):
        service.authenticate()


def test_authenticate_rejects_a_session_owned_by_another_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "aubc-session.json"
    session_file.write_text('{"device_id":"device-id","uid":"account-id"}\n')
    session_file.chmod(0o600)
    monkeypatch.setattr("session_files.os.geteuid", lambda: session_file.stat().st_uid + 1)

    with pytest.raises(ValueError, match="private 0600 file"):
        AUBC._read_session_state(session_file)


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
        lambda pairing: LinkedAccount(uid="new-account", request_id="request-id"),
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


def test_session_file_inside_the_repository_is_rejected() -> None:
    service = object.__new__(AUBC)
    service.config = {"session_file": str(Path(__file__).resolve().parents[2] / "session.json")}

    with pytest.raises(ValueError, match="outside this repository"):
        service._session_path()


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

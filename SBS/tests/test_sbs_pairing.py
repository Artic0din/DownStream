import json
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from unshackle.core.api.input_bridge import NO_USER_MESSAGE, NoUserBridge
import requests
from requests.cookies import RequestsCookieJar

from SBS import SBS
from SBS.pairing import DevicePairing, PairedSession
from session_files import exclusive_session_lock


class FakeResponse:
    def __init__(
        self,
        status_code: int,
        payload: object,
        *,
        refresh_cookie: str | None = None,
        refresh_cookie_domain: str = ".sbs.com.au",
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.refresh_cookie = refresh_cookie
        self.refresh_cookie_domain = refresh_cookie_domain

    def json(self) -> object:
        return self._payload


class FakeSession:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.cookies = RequestsCookieJar()
        self.proxies: dict[str, str] = {}
        self.trust_env = False

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        response = self.responses.pop(0)
        if response.refresh_cookie is not None:
            self.cookies.set(
                "auth.refresh-token",
                response.refresh_cookie,
                domain=response.refresh_cookie_domain,
                path="/",
                secure=True,
            )
        return response


def paired_payload() -> dict[str, object]:
    return {
        "accessToken": "paired-access",
        "expiresIn": 3600,
        "idToken": "paired-id",
    }


def service_with_session(session_file: Path, *responses: FakeResponse) -> SBS:
    service = object.__new__(SBS)
    service.config = {
        "auth_api_key": "tv-api-key",
        "endpoints": {"auth": "https://auth.sbs.com.au/"},
        "session_file": str(session_file),
    }
    service.session = FakeSession(*responses)
    service.ctx = SimpleNamespace()
    service._access_token_expires_at = 0
    service.access_token = None
    return service


def write_session(
    path: Path,
    *,
    expires_at: int,
    access_token: str = "saved-access",
    refresh_cookie_domain: str = ".sbs.com.au",
) -> None:
    path.write_text(
        json.dumps(
            {
                "access_token": access_token,
                "cookies": [
                    {
                        "domain": refresh_cookie_domain,
                        "domain_specified": True,
                        "expires": None,
                        "name": "auth.refresh-token",
                        "path": "/",
                        "secure": True,
                        "value": "saved-refresh",
                    }
                ],
                "expires_at": expires_at,
                "id_token": "saved-id",
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    )
    path.chmod(0o600)


def test_device_pairing_starts_the_current_tv_link_flow() -> None:
    session = FakeSession(
        FakeResponse(
            200,
            {
                "deviceCode": "device-code",
                "expiresIn": 1800,
                "interval": 5,
                "qrCodeURI": "https://myaccount.sbs.com.au/connect?code=ABCDE",
                "userCode": "ABCDE",
                "verifyURI": "sbs.com.au/connect",
            },
        )
    )
    pairing = DevicePairing(
        session,
        base_url="https://auth.sbs.com.au/",
        api_key="tv-api-key",
        device_name="Unshackle",
    )

    pairing.start()

    assert pairing.code == "ABCDE"
    assert pairing.approval_url == "https://sbs.com.au/connect"
    assert pairing.interval == 5
    assert pairing.expires_in == 1800
    assert session.calls == [
        (
            "POST",
            "https://auth.sbs.com.au/device/link",
            {
                "headers": {
                    "accept-language": "en",
                    "Content-Type": "application/json",
                    "x-api-key": "tv-api-key",
                },
                "json": {"deviceName": "Unshackle"},
                "timeout": 10,
            },
        )
    ]


def test_device_pairing_treats_an_unapproved_code_as_pending() -> None:
    pairing = DevicePairing(
        FakeSession(FakeResponse(400, {"message": "Authorization pending"})),
        base_url="https://auth.sbs.com.au/",
        api_key="tv-api-key",
        device_name="Unshackle",
    )
    pairing.device_code = "device-code"

    assert pairing.poll() is None


@pytest.mark.parametrize("refresh_cookie_domain", ["auth.sbs.com.au", ".sbs.com.au"])
def test_device_pairing_adopts_tokens_and_the_domain_refresh_cookie(refresh_cookie_domain: str) -> None:
    session = FakeSession(
        FakeResponse(
            200,
            paired_payload(),
            refresh_cookie="paired-refresh",
            refresh_cookie_domain=refresh_cookie_domain,
        )
    )
    pairing = DevicePairing(
        session,
        base_url="https://auth.sbs.com.au/",
        api_key="tv-api-key",
        device_name="Unshackle",
    )
    pairing.device_code = "device-code"

    paired = pairing.poll()

    assert paired == PairedSession(
        access_token="paired-access",
        id_token="paired-id",
        expires_in=3600,
        cookies=[
            {
                "domain": refresh_cookie_domain,
                "domain_specified": True,
                "expires": None,
                "name": "auth.refresh-token",
                "path": "/",
                "secure": True,
                "value": "paired-refresh",
            }
        ],
    )


def test_sbs_declares_pairing_and_requires_authentication() -> None:
    assert SBS.AUTH_METHODS == ("pairing",)
    assert SBS.ANONYMOUS_SEARCH is False


@pytest.mark.parametrize("refresh_cookie_domain", ["auth.sbs.com.au", ".sbs.com.au"])
def test_authenticate_reuses_an_unexpired_private_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refresh_cookie_domain: str,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(
        session_file,
        expires_at=2_000_000_000,
        refresh_cookie_domain=refresh_cookie_domain,
    )
    service = service_with_session(session_file)
    monkeypatch.setattr("SBS.time.time", lambda: 1_900_000_000)

    service.authenticate()

    assert service.access_token == "saved-access"
    assert service.session.calls == []


def test_session_lock_waits_for_the_active_pairing_owner(tmp_path: Path) -> None:
    session_file = tmp_path / "sbs-session.json"
    started = Event()
    acquired = Event()
    errors: list[BaseException] = []

    def wait_for_lock() -> None:
        started.set()
        try:
            with exclusive_session_lock(session_file):
                acquired.set()
        except BaseException as error:
            errors.append(error)

    with exclusive_session_lock(session_file):
        waiter = Thread(target=wait_for_lock)
        waiter.start()
        assert started.wait(timeout=1)
        assert not acquired.wait(timeout=0.1)
        assert waiter.is_alive()

    waiter.join(timeout=1)
    assert acquired.is_set()
    assert errors == []


def test_authenticate_refreshes_and_persists_an_expired_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1)
    service = service_with_session(
        session_file,
        FakeResponse(
            200,
            paired_payload(),
            refresh_cookie="rotated-refresh",
            refresh_cookie_domain="auth.sbs.com.au",
        ),
    )
    monkeypatch.setattr("SBS.time.time", lambda: 1_900_000_000)

    service.authenticate()

    state = json.loads(session_file.read_text())
    assert service.access_token == "paired-access"
    assert state["access_token"] == "paired-access"
    assert state["expires_at"] == 1_900_003_600
    assert state["cookies"][0]["value"] == "rotated-refresh"
    assert [(cookie.domain, cookie.value) for cookie in service.session.cookies] == [
        ("auth.sbs.com.au", "rotated-refresh")
    ]
    assert service.session.calls[0][1] == "https://auth.sbs.com.au/refresh"
    assert service.session.calls[0][2]["json"] == {
        "deviceName": "Unshackle",
        "refreshTokenInBody": False,
    }


def test_long_job_refreshes_a_saved_token_before_the_next_playback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1_061)
    service = service_with_session(
        session_file,
        FakeResponse(200, paired_payload(), refresh_cookie="rotated-refresh"),
    )
    now = [1_000]
    monkeypatch.setattr("SBS.time.time", lambda: now[0])
    service.authenticate()
    now[0] = 1_002

    assert service._ensure_fresh_access_token() is True

    assert service.access_token == "paired-access"
    assert json.loads(session_file.read_text())["expires_at"] == 4_602


def test_forced_repair_adopts_a_fresh_token_saved_by_another_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=5_000, access_token="other-job-access")
    service = service_with_session(session_file)
    service.access_token = "rejected-access"
    service._access_token_expires_at = 5_000
    monkeypatch.setattr("SBS.time.time", lambda: 1_000)

    service._ensure_fresh_access_token(force=True)

    assert service.access_token == "other-job-access"
    assert service.session.calls == []


def test_refresh_rejects_a_non_positive_expiry(tmp_path: Path) -> None:
    payload = paired_payload()
    payload["expiresIn"] = 0
    service = service_with_session(
        tmp_path / "sbs-session.json",
        FakeResponse(200, payload, refresh_cookie="rotated-refresh"),
    )
    service.session.cookies.set(
        "auth.refresh-token",
        "saved-refresh",
        domain=".sbs.com.au",
        path="/",
        secure=True,
    )

    with pytest.raises(ValueError, match="invalid access token expiry"):
        service._refresh_paired_session()


def test_authenticate_repairs_a_revoked_session_with_pairing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication_observations: list[object],
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1)
    service = service_with_session(
        session_file,
        FakeResponse(400, {"message": "Invalid refresh token"}),
        FakeResponse(
            200,
            {
                "deviceCode": "device-code",
                "expiresIn": 1800,
                "interval": 5,
                "qrCodeURI": "https://myaccount.sbs.com.au/connect?code=ABCDE",
                "userCode": "ABCDE",
                "verifyURI": "sbs.com.au/connect",
            },
        ),
        FakeResponse(
            200,
            paired_payload(),
            refresh_cookie="replacement-refresh",
            refresh_cookie_domain="auth.sbs.com.au",
        ),
    )
    monkeypatch.setattr("SBS.time.time", lambda: 1_900_000_000)
    service.observe_authentication = authentication_observations.append
    monkeypatch.setattr(
        service,
        "wait_for_approval",
        lambda message, check, timeout, interval: check(),
    )

    service.authenticate()
    assert authentication_observations[0].available_methods == service.AUTH_METHODS
    assert [item.state.value for item in authentication_observations] == [
        "ready",
        "session_present",
        "session_expired",
        "renewing",
        "session_rejected",
        "repairing",
        "authenticated",
    ]

    state = json.loads(session_file.read_text())
    assert service.access_token == "paired-access"
    assert state["cookies"][0]["value"] == "replacement-refresh"


def test_authenticate_keeps_a_still_valid_token_during_a_refresh_outage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1_900_000_030)
    service = service_with_session(session_file, FakeResponse(503, {"message": "Unavailable"}))
    monkeypatch.setattr("SBS.time.time", lambda: 1_900_000_000)
    monkeypatch.setattr(service, "_pair_interactively", lambda: pytest.fail("pairing should not start"))

    service.authenticate()

    assert service.access_token == "saved-access"


def test_authenticate_does_not_pair_during_an_outage_after_the_token_expires(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=1)
    service = service_with_session(session_file, FakeResponse(503, {"message": "Unavailable"}))
    monkeypatch.setattr("SBS.time.time", lambda: 1_900_000_000)
    monkeypatch.setattr(service, "_pair_interactively", lambda: pytest.fail("pairing should not start"))

    with pytest.raises(ValueError, match="temporarily failed with HTTP 503"):
        service.authenticate()


def test_authenticate_rejects_an_insecure_session_file(tmp_path: Path) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=2_000_000_000)
    session_file.chmod(0o644)
    service = service_with_session(session_file)

    with pytest.raises(ValueError, match="private 0600 file"):
        service.authenticate()


def test_authenticate_rejects_a_session_owned_by_another_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_file = tmp_path / "sbs-session.json"
    write_session(session_file, expires_at=2_000_000_000)
    monkeypatch.setattr("session_files.os.geteuid", lambda: session_file.stat().st_uid + 1)

    with pytest.raises(ValueError, match="private 0600 file"):
        SBS._read_session_state(session_file)


def test_session_file_inside_the_repository_is_rejected() -> None:
    service = object.__new__(SBS)
    service.config = {"session_file": str(Path(__file__).resolve().parents[2] / "session.json")}

    with pytest.raises(ValueError, match="outside this repository"):
        service._session_path()


def test_pairing_without_a_user_makes_no_provider_request(tmp_path: Path, provider_requests: list[str]) -> None:
    service = service_with_session(tmp_path / "sbs.json")
    service.session = requests.Session()
    service._input_bridge = NoUserBridge()

    with pytest.raises(RuntimeError, match=NO_USER_MESSAGE):
        service._pair_interactively()

    assert provider_requests == []
